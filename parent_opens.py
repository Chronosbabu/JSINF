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

📞 TÉLÉPHONES (compteur à part) : un téléphone qui suit 4 enfants compte
pour 4 « parents » ci-dessus, mais pour 1 seul téléphone ici. Le téléphone
est reconnu, dans POST /parent/conversations_summary :
  • par le numéro anonyme « phone_id » que la nouvelle version de l'app
    envoie (exact) ;
  • sinon (anciennes versions) par la liste des enfants qu'il suit : deux
    téléphones qui suivent exactement les mêmes enfants comptent pour un.
On ne garde qu'une empreinte (sha256) de ce numéro, jamais le numéro.

  🔗 Fusion (anciennes versions) : un parent qui AJOUTE ses enfants un par
  un (ou en retire un) change sa liste, donc son empreinte. Pour ne pas le
  compter plusieurs fois, chaque entrée du jour garde "r" = empreintes de
  toutes les sous-listes de ses enfants (jusqu'à 6 enfants). Une entrée
  « liste » qui n'est plus vue depuis 10 min, dont la liste est contenue
  dans l'autre (ou la contient), et qui a cessé d'être vue au plus 1 h
  avant que l'autre apparaisse, est fusionnée dans l'autre : c'est le même
  téléphone. Le passage à la nouvelle version (phone_id) est fusionné de la
  même façon. Deux téléphones avec phone_id ne sont jamais fusionnés.
Stockage : clés "phones" / "phone_last_seen" de parent_opens.json et
phone_online.json {empreinte: {"t": horodatage, "s": [codes écoles]}}.

Route :
  POST /admin/parent_opens {admin_password, day?: "AAAA-MM-JJ",
                            school_code?: "XXX", days?: 7}
"""

import datetime
import hashlib
import logging
import os
import re
import time

logger = logging.getLogger("edupay")

PARENT_OPENS_FILE_NAME = "parent_opens.json"
PARENT_ONLINE_FILE_NAME = "parent_online.json"
PHONE_ONLINE_FILE_NAME = "phone_online.json"
MAX_PHONES_PER_DAY = 50000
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
_PHONE_ID_RE = re.compile(r"^[A-Za-z0-9\-]{8,64}$")

MERGE_DEAD_SECONDS = 10 * 60   # l'ancienne empreinte n'est plus vue depuis 10 min
MERGE_WINDOW_SECONDS = 60 * 60 # … et a cessé au plus 1 h avant la nouvelle
MERGE_MAX_CHILDREN = 6         # au-delà : pas de sous-listes (2^6 - 1 = 63)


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


def _set_hash(cles):
    brut = "set:" + ",".join(sorted(cles))
    return hashlib.sha256(brut.encode("utf-8")).hexdigest()[:24]


def is_phone_id(phone_id):
    pid = (phone_id or "").strip() if isinstance(phone_id, str) else ""
    return bool(_PHONE_ID_RE.match(pid))


def related_keys(children):
    """Empreintes « liste » de toutes les sous-listes non vides des enfants
    (la liste entière comprise). Sert à reconnaître le même téléphone quand
    le parent ajoute ou retire un enfant. Pure."""
    cles = sorted({f"{c['school_code']}|{c['student_id']}"
                   for c in children or []})
    if not cles:
        return []
    if len(cles) > MERGE_MAX_CHILDREN:
        return [_set_hash(cles)]
    res = []
    for masque in range(1, 1 << len(cles)):
        res.append(_set_hash([c for i, c in enumerate(cles) if masque >> i & 1]))
    return sorted(res)


def phone_key(phone_id, children):
    """Empreinte du téléphone : son numéro anonyme s'il est valide, sinon la
    liste triée de ses enfants ("code|ID"). None si rien d'utilisable. Pure."""
    pid = (phone_id or "").strip() if isinstance(phone_id, str) else ""
    if _PHONE_ID_RE.match(pid):
        brut = "id:" + pid
    else:
        cles = sorted({f"{c['school_code']}|{c['student_id']}"
                       for c in children or []})
        if not cles:
            return None
        return _set_hash(cles)
    return hashlib.sha256(brut.encode("utf-8")).hexdigest()[:24]


def record_phone_hit(store, key, schools, now, related=None, with_id=False):
    """Passage d'un téléphone. Retourne True si c'est une nouvelle ouverture.
    Les écoles de ses enfants sont gardées pour le compter dans chaque école.
    `related` : empreintes des sous-listes de ses enfants (voir related_keys),
    pour fusionner les anciennes empreintes du même téléphone.
    Pure (testée seule)."""
    phones = store.setdefault("phones", {})
    last = store.setdefault("phone_last_seen", {})
    prev = last.get(key)
    nouvelle = not isinstance(prev, (int, float)) or now - prev > SESSION_GAP_SECONDS
    last[key] = int(now)
    jour = phones.setdefault(local_day(now), {})
    if key not in jour and len(jour) >= MAX_PHONES_PER_DAY:
        return nouvelle
    if key not in jour:
        jour[key] = {"n": 0, "s": [], "f": int(now)}
    entree = jour[key]
    if nouvelle or not entree["n"]:
        entree["n"] = int(entree.get("n", 0)) + 1
    entree["s"] = sorted(set(entree.get("s", [])) | set(schools))[:20]
    if with_id:
        entree["id"] = 1
    if related:
        entree["r"] = list(related)[:64]
        merge_phone_entries(jour, last, key, now)
    return nouvelle


def merge_phone_entries(jour, last, key, now):
    """Fusionne dans `key` les anciennes empreintes « liste » du même
    téléphone (voir l'en-tête). Retourne le nombre d'entrées fusionnées.
    Pure (testée seule)."""
    entree = jour.get(key)
    if not isinstance(entree, dict):
        return 0
    mine = set(entree.get("r") or [])
    f = entree.get("f")
    f = f if isinstance(f, (int, float)) else None
    fusion = 0
    for ok in list(jour):
        ov = jour[ok]
        if ok == key or not isinstance(ov, dict) or ov.get("id"):
            continue
        if ok not in mine and key not in set(ov.get("r") or []):
            continue
        ol = last.get(ok)
        if not isinstance(ol, (int, float)) or now - ol < MERGE_DEAD_SECONDS:
            continue  # encore utilisée : c'est peut-être un autre téléphone
        if f is not None and not (f - MERGE_WINDOW_SECONDS <= ol <= f + 60):
            continue  # pas un simple changement de liste sur ce téléphone
        meme_session = f is None or f - ol <= SESSION_GAP_SECONDS
        n = int(entree.get("n", 0) or 0) + int(ov.get("n", 0) or 0)
        entree["n"] = max(1, n - (1 if meme_session else 0))
        entree["s"] = sorted(set(entree.get("s", [])) | set(ov.get("s", [])))[:20]
        jour.pop(ok, None)
        fusion += 1
    return fusion


def purge(store, now):
    limite = local_day(now - KEEP_DAYS * 86400)
    days = store.get("days", {})
    for d in [d for d in days if d < limite]:
        days.pop(d, None)
    phones = store.get("phones", {})
    for d in [d for d in phones if d < limite]:
        phones.pop(d, None)
    for nom in ("last_seen", "phone_last_seen"):
        last = store.get(nom, {})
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


def phones_online(online, now, school_code=None):
    """{code école: nombre de téléphones vus depuis 2 min} et le nombre total
    de téléphones (un téléphone de 2 écoles ne compte qu'une fois). Pure."""
    par_ecole, total = {}, 0
    for v in (online or {}).values():
        if not isinstance(v, dict):
            continue
        ts = v.get("t")
        if not isinstance(ts, (int, float)) or now - ts > ONLINE_WINDOW_SECONDS:
            continue
        ecoles = [e for e in v.get("s", []) if isinstance(e, str)]
        if school_code:
            ecoles = [e for e in ecoles if e == school_code]
            if not ecoles:
                continue
        total += 1
        for e in ecoles:
            par_ecole[e] = par_ecole.get(e, 0) + 1
    return par_ecole, total


def phones_summary(phones_of_day, school_code=None):
    """({code école: (téléphones, ouvertures)}, téléphones, ouvertures) pour un
    jour ; les totaux comptent chaque téléphone une seule fois. Pure."""
    par_ecole, tel, ouv = {}, 0, 0
    for v in (phones_of_day or {}).values():
        if not isinstance(v, dict):
            continue
        n = int(v.get("n", 0) or 0)
        ecoles = [e for e in v.get("s", []) if isinstance(e, str)]
        if school_code:
            ecoles = [e for e in ecoles if e == school_code]
            if not ecoles:
                continue
        tel += 1
        ouv += n
        for e in ecoles:
            t, o = par_ecole.get(e, (0, 0))
            par_ecole[e] = (t + 1, o + n)
    return par_ecole, tel, ouv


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
    phone_online_path = os.path.join(data_dir, PHONE_ONLINE_FILE_NAME)
    phone_online_lock = deps["lock_cls"](
        os.path.join(data_dir, "phone_online.lock"))
    _memo_phone = {}         # empreinte -> dernier passage connu
    _memo_phone_online = {}  # empreinte -> dernière écriture de présence

    def _load_phone_online():
        try:
            d = load_json(phone_online_path, {})
        except Exception:
            d = {}
        return d if isinstance(d, dict) else {}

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
        for k in ("last_seen", "phones", "phone_last_seen"):
            if not isinstance(data.get(k), dict):
                data[k] = {}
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

    def note_phone(phone_id, children):
        """Appelé par /parent/conversations_summary avec les enfants suivis
        (déjà nettoyés : school_code en minuscules, student_id en majuscules)
        et le numéro anonyme du téléphone s'il y en a un. Ne lève jamais."""
        try:
            children = [c for c in (children or [])
                        if _SC_RE.match(c.get("school_code", ""))
                        and _ID_RE.match(c.get("student_id", ""))]
            key = phone_key(phone_id, children)
            if key is None:
                return
            with_id = is_phone_id(phone_id)
            related = related_keys(children)
            ecoles = sorted({c["school_code"] for c in children})
            ecoles = [e for e in ecoles if school_exists(e)]
            if not ecoles:
                return
            now = time.time()

            prev_on = _memo_phone_online.get(key)
            if prev_on is None or now - prev_on >= ONLINE_WRITE_SECONDS:
                with phone_online_lock:
                    d = _load_phone_online()
                    d[key] = {"t": int(now), "s": ecoles}
                    for k in [k for k, v in d.items()
                              if not isinstance(v, dict)
                              or not isinstance(v.get("t"), (int, float))
                              or now - v["t"] > 10 * 60]:
                        d.pop(k, None)
                    save_json(phone_online_path, d)
                _memo_phone_online[key] = now

            # Écrit au plus toutes les 5 min par téléphone, MAIS aussi pendant
            # une longue utilisation : « dernier passage » reste à jour, ce
            # qui permet de fusionner les anciennes empreintes du téléphone.
            prev = _memo_phone.get(key)
            if prev is not None and now - prev < MEMORY_REFRESH_SECONDS:
                return
            with lock:
                store = _load()
                record_phone_hit(store, key, ecoles, now, related, with_id)
                purge(store, now)
                save_json(path, store)
            _memo_phone[key] = now
            for m in (_memo_phone, _memo_phone_online):
                if len(m) > 50000:
                    m.clear()
        except Exception:
            logger.exception("parent_opens : note_phone")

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
        with phone_online_lock:
            tel_en_ligne, total_tel_en_ligne = phones_online(
                _load_phone_online(), time.time(), only or None)
        phones = store["phones"]
        tel_jour, total_tel, total_tel_ouv = phones_summary(
            phones.get(day, {}), only or None)

        noms = dict(list_schools())
        codes = sorted(set(noms) | set(days.get(day, {}).keys())
                       | set(en_ligne) | set(tel_jour) | set(tel_en_ligne))
        if only:
            codes = [c for c in codes if c.lower() == only]

        # Jours de la période (du plus ancien au plus récent, finit à `day`).
        d0 = datetime.datetime.strptime(day, "%Y-%m-%d")
        periode = [(d0 - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
                   for i in range(nb_days - 1, -1, -1)]
        tel_periode = {j: phones_summary(phones.get(j, {}), only or None)[0]
                       for j in periode}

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
                "telephones": tel_jour.get(sc, (0, 0))[0],
                "telephones_ouvertures": tel_jour.get(sc, (0, 0))[1],
                "telephones_en_ligne": tel_en_ligne.get(sc, 0),
                "detail": parents,
                "par_jour": [{
                    "day": j,
                    "parents": len(days.get(j, {}).get(sc, {})),
                    "ouvertures": sum(days.get(j, {}).get(sc, {}).values()),
                    "telephones": tel_periode[j].get(sc, (0, 0))[0],
                } for j in periode],
            })
        ecoles.sort(key=lambda e: (-e["en_ligne"], -e["telephones_en_ligne"],
                                   -e["ouvertures"],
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
            "total_telephones": total_tel,
            "total_telephones_ouvertures": total_tel_ouv,
            "total_telephones_en_ligne": total_tel_en_ligne,
            "en_ligne_minutes": ONLINE_WINDOW_SECONDS // 60,
        }), 200

    return {"note": note, "note_phone": note_phone}
