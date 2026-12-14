"""
📱 OUVERTURES DE L'APPLICATION DES PARENTS, PAR JOUR
====================================================
Compte combien de fois, chaque jour, les parents ouvrent l'application.
L'application des parents n'est PAS modifiée : on se sert des appels
qu'elle fait déjà.
  • au lancement : GET /parent/get_payment_history (un par enfant suivi) ;
  • tant qu'elle est ouverte : POST /parent/conversations_summary toutes
    les 15 s (et au retour dans l'application).

Une « ouverture » = une période d'utilisation. Si le parent n'a donné aucun
signe pendant plus de 30 minutes, son prochain passage compte une nouvelle
ouverture. Le parent est reconnu par l'enfant qu'il suit (code école + ID
élève) : deux téléphones qui suivent le même enfant comptent ensemble.

Stockage : parent_opens.json (fichier système), de la forme
  {"days": {"2026-12-14": {"complexe3": {"KA26E1": 3}}},
   "last_seen": {"complexe3|KA26E1": 1765700000}}
On garde 120 jours.

Pour ne pas écrire le fichier toutes les 15 s, chaque processus garde en
mémoire le dernier passage : le fichier n'est relu/écrit qu'au plus une fois
toutes les 5 minutes par enfant (et à chaque nouvelle ouverture).

« En ce moment » : parents vus dans les 2 dernières minutes (l'application
ouverte interroge le serveur toutes les 15 s). Petit fichier à part,
parent_online.json {"code|ID": horodatage}, écrit au plus une fois par
minute et par enfant (fonctionne même avec plusieurs processus serveur).

Route :
  POST /admin/parent_opens {admin_password, day?: "AAAA-MM-JJ",
                            school_code?: "XXX", days?: 7}
"""

import datetime
import logging
import os
import re
import time

logger = logging.getLogger("edupay")

PARENT_OPENS_FILE_NAME = "parent_opens.json"
PARENT_ONLINE_FILE_NAME = "parent_online.json"
ONLINE_WINDOW_SECONDS = 2 * 60     # « en ce moment » = vu depuis 2 min
ONLINE_WRITE_SECONDS = 60          # au plus une écriture / min / enfant

SESSION_GAP_SECONDS = 30 * 60   # silence au-delà duquel on compte une ouverture
MEMORY_REFRESH_SECONDS = 5 * 60  # au plus une écriture par enfant / 5 min
KEEP_DAYS = 120
MAX_STUDENTS_PER_SCHOOL_DAY = 20000

# Jour compté à l'heure de la RDC (Lubumbashi / Kolwezi : UTC+2). Réglable.
UTC_OFFSET_HOURS = float(os.environ.get("PARENT_OPENS_UTC_OFFSET", "2"))

_ID_RE = re.compile(r"^[A-Z0-9_\-]{1,40}$")
_SC_RE = re.compile(r"^[a-z0-9_\-]{1,60}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def local_day(ts=None):
    ts = time.time() if ts is None else ts
    d = datetime.datetime.fromtimestamp(
        ts, datetime.timezone.utc) + datetime.timedelta(
        hours=UTC_OFFSET_HOURS)
    return d.strftime("%Y-%m-%d")


def record_hit(store, school_code, student_id, now):
    """Applique un passage au contenu du fichier. Retourne True si c'est une
    nouvelle ouverture. Fonction pure (testée seule)."""
    days = store.setdefault("days", {})
    last = store.setdefault("last_seen", {})
    key = f"{school_code}|{student_id}"
    prev = last.get(key)
    nouvelle = not isinstance(prev, (int, float)) or now - prev > SESSION_GAP_SECONDS
    last[key] = int(now)
    if nouvelle:
        jour = days.setdefault(local_day(now), {})
        ecole = jour.setdefault(school_code, {})
        if student_id in ecole or len(ecole) < MAX_STUDENTS_PER_SCHOOL_DAY:
            ecole[student_id] = int(ecole.get(student_id, 0)) + 1
    return nouvelle


def purge(store, now):
    limite = local_day(now - KEEP_DAYS * 86400)
    days = store.get("days", {})
    for d in [d for d in days if d < limite]:
        days.pop(d, None)
    last = store.get("last_seen", {})
    for k in [k for k, v in last.items()
              if not isinstance(v, (int, float)) or now - v > KEEP_DAYS * 86400]:
        last.pop(k, None)


def online_now(online, now, school_code=None):
    """{code école: [ID élèves]} des parents vus depuis 2 min. Pure."""
    res = {}
    for key, ts in (online or {}).items():
        if not isinstance(ts, (int, float)) or now - ts > ONLINE_WINDOW_SECONDS:
            continue
        sc, _, sid = key.partition("|")
        if school_code and sc != school_code:
            continue
        res.setdefault(sc, []).append(sid)
    return res


def register_parent_opens(app, deps):
    from flask import request, jsonify

    data_dir = deps["data_dir"]
    lock = deps["lock_cls"](os.path.join(data_dir, "parent_opens.lock"))
    load_json = deps["load_json"]
    save_json = deps["save_json_atomic"]
    school_exists = deps["school_exists"]
    school_info = deps["school_info"]      # code -> (nom école, {ID: (nom, classe)})
    list_schools = deps["list_schools"]    # -> [(code, nom)]
    admin_ok = deps["admin_ok"]

    path = os.path.join(data_dir, PARENT_OPENS_FILE_NAME)
    online_path = os.path.join(data_dir, PARENT_ONLINE_FILE_NAME)
    online_lock = deps["lock_cls"](os.path.join(data_dir, "parent_online.lock"))
    _memo = {}  # "code|ID" -> dernier passage connu de CE processus
    _memo_online = {}  # "code|ID" -> dernière écriture de présence

    def _load_online():
        try:
            d = load_json(online_path, {})
        except Exception:
            d = {}
        return d if isinstance(d, dict) else {}

    def _note_online(key, now):
        prev = _memo_online.get(key)
        if prev is not None and now - prev < ONLINE_WRITE_SECONDS:
            return
        with online_lock:
            d = _load_online()
            d[key] = int(now)
            for k in [k for k, v in d.items() if not isinstance(v, (int, float))
                      or now - v > 10 * 60]:
                d.pop(k, None)
            save_json(online_path, d)
        _memo_online[key] = now
        if len(_memo_online) > 50000:
            _memo_online.clear()

    def _load():
        try:
            data = load_json(path, {})
        except Exception:
            logger.exception("parent_opens : fichier illisible, repart à zéro")
            data = {}
        if not isinstance(data, dict):
            data = {}
        if not isinstance(data.get("days"), dict):
            data["days"] = {}
        if not isinstance(data.get("last_seen"), dict):
            data["last_seen"] = {}
        return data

    def note(school_code, student_id):
        """Appelé par les routes des parents. Ne lève jamais d'erreur."""
        try:
            sc = (school_code or "").strip().lower()
            sid = (student_id or "").strip().upper()
            if not _SC_RE.match(sc) or not _ID_RE.match(sid):
                return
            now = time.time()
            key = f"{sc}|{sid}"
            prev = _memo.get(key)
            if prev is not None and now - prev < MEMORY_REFRESH_SECONDS:
                _memo[key] = now  # même ouverture, rien à écrire
                _note_online(key, now)
                return
            if not school_exists(sc):
                return
            _note_online(key, now)
            with lock:
                store = _load()
                record_hit(store, sc, sid, now)
                purge(store, now)
                save_json(path, store)
            _memo[key] = now
            if len(_memo) > 50000:
                _memo.clear()
        except Exception:
            logger.exception("parent_opens : note")

    @app.route('/admin/parent_opens', methods=['POST'])
    def admin_parent_opens():
        data = request.get_json(silent=True) or {}
        if not admin_ok(data.get('admin_password', '')):
            return jsonify({"error": "Mot de passe administrateur incorrect"}), 401
        day = (data.get('day') or '').strip() or local_day()
        if not _DAY_RE.match(day):
            return jsonify({"error": "Date invalide (AAAA-MM-JJ)"}), 400
        only = (data.get('school_code') or '').strip().lower()
        try:
            nb_days = max(1, min(60, int(data.get('days') or 7)))
        except (TypeError, ValueError):
            nb_days = 7

        with lock:
            store = _load()
        days = store["days"]
        with online_lock:
            en_ligne = online_now(_load_online(), time.time(), only or None)

        noms = dict(list_schools())
        codes = sorted(set(noms) | set(days.get(day, {}).keys())
                       | set(en_ligne))
        if only:
            codes = [c for c in codes if c.lower() == only]

        # Jours de la période (du plus ancien au plus récent, finit à `day`).
        d0 = datetime.datetime.strptime(day, "%Y-%m-%d")
        periode = [(d0 - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
                   for i in range(nb_days - 1, -1, -1)]

        ecoles = []
        for sc in codes:
            du_jour = days.get(day, {}).get(sc, {})
            ids_en_ligne = sorted(en_ligne.get(sc, []))
            nom_ecole, eleves = (noms.get(sc, sc), {})
            if du_jour or ids_en_ligne:
                try:
                    nom_ecole, eleves = school_info(sc)
                except Exception:
                    logger.exception("parent_opens : lecture école %s", sc)
            parents = []
            for sid, n in du_jour.items():
                nom, classe = eleves.get(sid.upper(), ('', ''))
                parents.append({"student_id": sid, "nom": nom,
                                "classe": classe, "ouvertures": n})
            parents.sort(key=lambda p: (-p["ouvertures"], p["nom"]))
            maintenant = []
            for sid in ids_en_ligne:
                nom, classe = eleves.get(sid.upper(), ('', ''))
                maintenant.append({"student_id": sid, "nom": nom,
                                   "classe": classe})
            ecoles.append({
                "school_code": sc.upper(),
                "school_name": nom_ecole or noms.get(sc, sc),
                "parents": len(parents),
                "ouvertures": sum(p["ouvertures"] for p in parents),
                "en_ligne": len(maintenant),
                "en_ligne_detail": maintenant,
                "detail": parents,
                "par_jour": [{
                    "day": j,
                    "parents": len(days.get(j, {}).get(sc, {})),
                    "ouvertures": sum(days.get(j, {}).get(sc, {}).values()),
                } for j in periode],
            })
        ecoles.sort(key=lambda e: (-e["en_ligne"], -e["ouvertures"],
                                   e["school_code"]))
        return jsonify({
            "day": day,
            "today": local_day(),
            "first_day": min(days) if days else None,
            "session_gap_minutes": SESSION_GAP_SECONDS // 60,
            "schools": ecoles,
            "total_parents": sum(e["parents"] for e in ecoles),
            "total_ouvertures": sum(e["ouvertures"] for e in ecoles),
            "total_en_ligne": sum(e["en_ligne"] for e in ecoles),
            "en_ligne_minutes": ONLINE_WINDOW_SECONDS // 60,
        }), 200

    return {"note": note}
