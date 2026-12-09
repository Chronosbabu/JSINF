"""
📝 EXAMENS — application des enseignants ⇄ application de l'école
=====================================================================

Principe
--------
* L'école crée ses enseignants (page « Examens » de l'application de
  l'école). Chaque enseignant reçoit des AFFECTATIONS : une classe + ses
  matières.
    - primaire : une classe, « toutes les matières » (titulaire) ;
    - secondaire : plusieurs professeurs par classe, chacun avec SES
      matières (un professeur peut avoir plusieurs classes).
* L'école donne à l'enseignant un CODE ENSEIGNANT (6 caractères) et le code
  de l'école. L'enseignant se connecte avec ces deux codes dans
  l'application « EduPay Enseignant » et reçoit un jeton secret (en-tête
  X-Teacher-Token).
* L'enseignant compose l'examen sur son téléphone puis l'envoie. L'école le
  reçoit, l'imprime ou l'enregistre en PDF, et peut le renvoyer à
  l'enseignant avec une remarque (« à corriger »).

Données : DATA_DIR/exams/
  teachers.json                 {école: {"school_name", "teachers": [...]}}
  <école>/index.json            résumés des examens de l'école
  <école>/<id>.json             examen complet (avec images)

Routes enseignant (jeton X-Teacher-Token, sauf login) :
  POST /teacher/login            {school_code, code, device_name}
  GET  /teacher/me
  GET  /teacher/exams
  GET  /teacher/exams/get?id=
  POST /teacher/exams/submit     {exam}
  POST /teacher/exams/delete     {id}

Routes école (protégées comme toutes les routes /school/* : jeton
d'appareil + coupure d'accès) :
  GET  /school/exams/teachers?school_code=
  POST /school/exams/save_teacher    {school_code, school_name, teacher}
  POST /school/exams/reset_teacher_code {school_code, teacher_id}
  POST /school/exams/delete_teacher  {school_code, teacher_id}
  GET  /school/exams/list?school_code=
  GET  /school/exams/get?school_code=&id=
  POST /school/exams/set_status      {school_code, id, statut, remarque}
  POST /school/exams/delete          {school_code, id}
"""

import datetime
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time

from flask import request, jsonify

logger = logging.getLogger("edupay")

MAX_EXAM_REQUEST_BYTES = 25 * 1024 * 1024     # images comprises
MAX_TOKENS_PER_TEACHER = 5
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # sans 0/O, 1/I/L
CODE_LENGTH = 6
FAIL_WINDOW_SECONDS = 15 * 60
MAX_FAILS_IN_WINDOW = 10
STATUTS = ("nouveau", "vu", "imprime", "a_corriger")

_ID_RE = re.compile(r'^[a-f0-9]{8,32}$')


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _norm(text):
    return re.sub(r'\s+', ' ', (text or '').strip()).lower()


def register_exams(app, deps):
    data_dir = deps["data_dir"]
    lock_cls = deps["lock_cls"]
    load_json = deps["load_json"]
    save_json = deps["save_json_atomic"]
    valid_code = deps["valid_school_code"]
    school_path = deps["school_path"]

    exams_dir = os.path.join(data_dir, "exams")
    os.makedirs(exams_dir, exist_ok=True)
    teachers_file = os.path.join(exams_dir, "teachers.json")
    lock = lock_cls(os.path.join(exams_dir, "exams.lock"))

    fails = {}
    fails_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Outils
    # ------------------------------------------------------------------
    def _school_dir(code):
        d = os.path.join(exams_dir, code.lower())
        os.makedirs(d, exist_ok=True)
        return d

    def _load_teachers():
        return load_json(teachers_file, {})

    def _school_entry(store, code):
        return store.setdefault(code.lower(), {"school_name": "", "teachers": []})

    def _public_teacher(t):
        return {
            "id": t["id"],
            "nom": t.get("nom", ""),
            "telephone": t.get("telephone", ""),
            "affectations": t.get("affectations", []),
            "created_at": t.get("created_at", ""),
            "last_login": t.get("last_login", ""),
            "appareils": len(t.get("tokens", [])),
        }

    def _new_code():
        return ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))

    def _code_hash(school, code):
        return _sha(f"{school.lower()}|{code.strip().upper()}")

    def _clean_affectations(raw):
        out = []
        for a in raw or []:
            if not isinstance(a, dict):
                continue
            classe = (a.get("classe") or "").strip()[:80]
            if not classe:
                continue
            matieres = []
            for m in a.get("matieres") or []:
                m = (m or "").strip()[:80]
                if m and _norm(m) not in {_norm(x) for x in matieres}:
                    matieres.append(m)
            toutes = bool(a.get("toutes_matieres"))
            if not matieres and not toutes:
                toutes = True
            out.append({
                "classe": classe,
                "section": (a.get("section") or "").strip()[:80],
                "toutes_matieres": toutes,
                "matieres": matieres,
            })
        return out

    def _too_many_fails(key):
        now = time.time()
        with fails_lock:
            lst = [t for t in fails.get(key, []) if now - t < FAIL_WINDOW_SECONDS]
            fails[key] = lst
            return len(lst) >= MAX_FAILS_IN_WINDOW

    def _add_fail(key):
        with fails_lock:
            fails.setdefault(key, []).append(time.time())

    def _teacher_from_token():
        """→ (school_lower, teacher, store) ou (None, None, None)."""
        raw = request.headers.get("X-Teacher-Token", "").strip()
        parts = raw.split(".")
        if len(parts) != 3:
            return None, None, None
        school, tid, secret = parts
        store = _load_teachers()
        entry = store.get(school)
        if not entry:
            return None, None, None
        h = _sha(secret)
        for t in entry.get("teachers", []):
            if t["id"] == tid:
                for tok in t.get("tokens", []):
                    if hmac.compare_digest(tok.get("hash", ""), h):
                        return school, t, store
        return None, None, None

    def _deny_teacher():
        return jsonify({
            "error": "Votre accès a été retiré ou a expiré. "
                     "Demandez un nouveau code à l'école.",
            "auth_required": True,
        }), 401

    def _index_path(school):
        return os.path.join(_school_dir(school), "index.json")

    def _exam_path(school, exam_id):
        return os.path.join(_school_dir(school), f"{exam_id}.json")

    def _summary(exam):
        blocs = exam.get("blocs") or []
        nb_q = sum(1 for b in blocs if b.get("type") not in ("section", "texte", "image"))
        return {
            "id": exam["id"],
            "teacher_id": exam.get("teacher_id", ""),
            "teacher_nom": exam.get("teacher_nom", ""),
            "classe": exam.get("classe", ""),
            "section": exam.get("section", ""),
            "matiere": exam.get("matiere", ""),
            "titre": exam.get("titre", ""),
            "periode": exam.get("periode", ""),
            "date_examen": exam.get("date_examen", ""),
            "duree": exam.get("duree", ""),
            "total_points": exam.get("total_points", 0),
            "nb_questions": nb_q,
            "statut": exam.get("statut", "nouveau"),
            "remarque": exam.get("remarque", ""),
            "version": exam.get("version", 1),
            "created_at": exam.get("created_at", ""),
            "updated_at": exam.get("updated_at", ""),
            "envoye_at": exam.get("envoye_at", ""),
            "imprime_at": exam.get("imprime_at", ""),
        }

    def _save_summary(school, summary):
        idx = load_json(_index_path(school), [])
        idx = [s for s in idx if s.get("id") != summary["id"]]
        idx.append(summary)
        save_json(_index_path(school), idx)

    def _remove_summary(school, exam_id):
        idx = load_json(_index_path(school), [])
        save_json(_index_path(school), [s for s in idx if s.get("id") != exam_id])

    def _affectation_ok(teacher, classe, matiere):
        for a in teacher.get("affectations", []):
            if _norm(a.get("classe")) != _norm(classe):
                continue
            if a.get("toutes_matieres"):
                return True
            if _norm(matiere) in {_norm(m) for m in a.get("matieres", [])}:
                return True
        return False

    def _school_code_arg():
        code = (request.args.get("school_code") or "").strip()
        if not code:
            body = request.get_json(silent=True) or {}
            code = (body.get("school_code") or "").strip()
        return code

    # ------------------------------------------------------------------
    # Enseignant
    # ------------------------------------------------------------------
    @app.route("/teacher/login", methods=["POST"])
    def teacher_login():
        body = request.get_json(silent=True) or {}
        school = (body.get("school_code") or "").strip()
        code = (body.get("code") or "").strip().upper().replace(" ", "")
        if not school or not code or not valid_code(school):
            return jsonify({"error": "Code de l'école ou code enseignant manquant."}), 400
        fail_key = f"{request.remote_addr}|{school.lower()}"
        if _too_many_fails(fail_key):
            return jsonify({"error": "Trop d'essais. Réessayez dans 15 minutes."}), 429
        with lock:
            store = _load_teachers()
            entry = store.get(school.lower())
            h = _code_hash(school, code)
            teacher = None
            for t in (entry or {}).get("teachers", []):
                if hmac.compare_digest(t.get("code_hash", ""), h):
                    teacher = t
                    break
            if teacher is None:
                _add_fail(fail_key)
                return jsonify({"error": "Code incorrect. Vérifiez le code de l'école "
                                         "et votre code enseignant."}), 404
            secret = secrets.token_urlsafe(32)
            tokens = teacher.setdefault("tokens", [])
            tokens.append({
                "hash": _sha(secret),
                "device": (body.get("device_name") or "")[:80],
                "created_at": _now_iso(),
            })
            teacher["tokens"] = tokens[-MAX_TOKENS_PER_TEACHER:]
            teacher["last_login"] = _now_iso()
            save_json(teachers_file, store)
            logger.info("📝 enseignant connecté : %s / %s", school, teacher.get("nom"))
            return jsonify({
                "token": f"{school.lower()}.{teacher['id']}.{secret}",
                "school_code": school.upper(),
                "school_name": entry.get("school_name", ""),
                "teacher": _public_teacher(teacher),
            }), 200

    @app.route("/teacher/me", methods=["GET"])
    def teacher_me():
        school, teacher, store = _teacher_from_token()
        if teacher is None:
            return _deny_teacher()
        return jsonify({
            "school_code": school.upper(),
            "school_name": store[school].get("school_name", ""),
            "teacher": _public_teacher(teacher),
        }), 200

    @app.route("/teacher/logout", methods=["POST"])
    def teacher_logout():
        raw = request.headers.get("X-Teacher-Token", "").strip()
        parts = raw.split(".")
        if len(parts) != 3:
            return jsonify({"ok": True}), 200
        with lock:
            store = _load_teachers()
            entry = store.get(parts[0]) or {}
            h = _sha(parts[2])
            for t in entry.get("teachers", []):
                if t["id"] == parts[1]:
                    t["tokens"] = [x for x in t.get("tokens", []) if x.get("hash") != h]
            save_json(teachers_file, store)
        return jsonify({"ok": True}), 200

    @app.route("/teacher/exams", methods=["GET"])
    def teacher_exams():
        school, teacher, _ = _teacher_from_token()
        if teacher is None:
            return _deny_teacher()
        idx = load_json(_index_path(school), [])
        mine = [s for s in idx if s.get("teacher_id") == teacher["id"]]
        mine.sort(key=lambda s: s.get("updated_at", ""), reverse=True)
        return jsonify({"exams": mine}), 200

    @app.route("/teacher/exams/get", methods=["GET"])
    def teacher_exam_get():
        school, teacher, _ = _teacher_from_token()
        if teacher is None:
            return _deny_teacher()
        exam_id = (request.args.get("id") or "").strip()
        if not _ID_RE.match(exam_id):
            return jsonify({"error": "Examen introuvable"}), 404
        exam = load_json(_exam_path(school, exam_id), None)
        if not exam or exam.get("teacher_id") != teacher["id"]:
            return jsonify({"error": "Examen introuvable"}), 404
        return jsonify({"exam": exam}), 200

    @app.route("/teacher/exams/submit", methods=["POST"])
    def teacher_exam_submit():
        if (request.content_length or 0) > MAX_EXAM_REQUEST_BYTES:
            return jsonify({"error": "Examen trop lourd (trop d'images). "
                                     "Retirez ou réduisez des images."}), 413
        school, teacher, store = _teacher_from_token()
        if teacher is None:
            return _deny_teacher()
        body = request.get_json(silent=True) or {}
        exam = body.get("exam")
        if not isinstance(exam, dict):
            return jsonify({"error": "Examen manquant"}), 400
        classe = (exam.get("classe") or "").strip()
        matiere = (exam.get("matiere") or "").strip()
        if not classe or not matiere:
            return jsonify({"error": "Choisissez la classe et la matière."}), 400
        if not _affectation_ok(teacher, classe, matiere):
            return jsonify({"error": f"Vous n'êtes pas affecté à « {matiere} » "
                                     f"en {classe}. Demandez à l'école."}), 403
        if not exam.get("blocs"):
            return jsonify({"error": "L'examen est vide."}), 400
        with lock:
            exam_id = (exam.get("id") or "").strip()
            old = None
            if exam_id:
                if not _ID_RE.match(exam_id):
                    exam_id = ""
                else:
                    old = load_json(_exam_path(school, exam_id), None)
                    if old and old.get("teacher_id") != teacher["id"]:
                        exam_id, old = "", None
            if not exam_id:
                exam_id = secrets.token_hex(8)
            now = _now_iso()
            exam["id"] = exam_id
            exam["school_code"] = school.upper()
            exam["teacher_id"] = teacher["id"]
            exam["teacher_nom"] = teacher.get("nom", "")
            # noms imprimés sur la feuille : ceux enregistrés par l'école
            exam["enseignant"] = teacher.get("nom", "")
            if store[school].get("school_name"):
                exam["ecole"] = store[school]["school_name"]
            exam["statut"] = "nouveau"
            exam["remarque"] = ""
            exam["version"] = (old or {}).get("version", 0) + 1
            exam["created_at"] = (old or {}).get("created_at") or now
            exam["updated_at"] = now
            exam["envoye_at"] = now
            exam["imprime_at"] = ""
            exam["deja_imprime"] = bool((old or {}).get("imprime_at")
                                        or (old or {}).get("deja_imprime"))
            save_json(_exam_path(school, exam_id), exam)
            summary = _summary(exam)
            _save_summary(school, summary)
        logger.info("📝 examen reçu : %s / %s / %s (%s)", school, classe,
                    matiere, teacher.get("nom"))
        return jsonify({"ok": True, "exam": summary}), 200

    @app.route("/teacher/exams/delete", methods=["POST"])
    def teacher_exam_delete():
        school, teacher, _ = _teacher_from_token()
        if teacher is None:
            return _deny_teacher()
        body = request.get_json(silent=True) or {}
        exam_id = (body.get("id") or "").strip()
        if not _ID_RE.match(exam_id):
            return jsonify({"error": "Examen introuvable"}), 404
        with lock:
            path = _exam_path(school, exam_id)
            exam = load_json(path, None)
            if not exam or exam.get("teacher_id") != teacher["id"]:
                return jsonify({"error": "Examen introuvable"}), 404
            if exam.get("statut") == "imprime":
                return jsonify({"error": "L'école a déjà imprimé cet examen : "
                                         "il ne peut plus être retiré."}), 409
            os.remove(path)
            _remove_summary(school, exam_id)
        return jsonify({"ok": True}), 200

    # ------------------------------------------------------------------
    # École
    # ------------------------------------------------------------------
    @app.route("/school/exams/teachers", methods=["GET"])
    def school_exam_teachers():
        code = _school_code_arg()
        if not valid_code(code):
            return jsonify({"error": "Code manquant"}), 400
        entry = _load_teachers().get(code.lower()) or {}
        teachers = [_public_teacher(t) for t in entry.get("teachers", [])]
        teachers.sort(key=lambda t: _norm(t["nom"]))
        return jsonify({"teachers": teachers}), 200

    @app.route("/school/exams/save_teacher", methods=["POST"])
    def school_exam_save_teacher():
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        if not valid_code(code):
            return jsonify({"error": "Code manquant"}), 400
        if not os.path.exists(school_path(code)):
            return jsonify({"error": "École introuvable sur le serveur."}), 404
        data = body.get("teacher") or {}
        nom = (data.get("nom") or "").strip()[:120]
        if not nom:
            return jsonify({"error": "Le nom de l'enseignant est obligatoire."}), 400
        affectations = _clean_affectations(data.get("affectations"))
        if not affectations:
            return jsonify({"error": "Donnez au moins une classe à l'enseignant."}), 400
        with lock:
            store = _load_teachers()
            entry = _school_entry(store, code)
            if body.get("school_name"):
                entry["school_name"] = str(body["school_name"]).strip()[:160]
            tid = (data.get("id") or "").strip()
            new_code = None
            teacher = None
            if tid:
                teacher = next((t for t in entry["teachers"] if t["id"] == tid), None)
                if teacher is None:
                    return jsonify({"error": "Enseignant introuvable"}), 404
            else:
                teacher = {"id": secrets.token_hex(6), "created_at": _now_iso(),
                           "tokens": []}
                new_code = _new_code()
                existing = {t.get("code_hash") for t in entry["teachers"]}
                while _code_hash(code, new_code) in existing:
                    new_code = _new_code()
                teacher["code_hash"] = _code_hash(code, new_code)
                entry["teachers"].append(teacher)
            teacher["nom"] = nom
            teacher["telephone"] = (data.get("telephone") or "").strip()[:40]
            teacher["affectations"] = affectations
            save_json(teachers_file, store)
        resp = {"ok": True, "teacher": _public_teacher(teacher)}
        if new_code:
            resp["code"] = new_code
        return jsonify(resp), 200

    @app.route("/school/exams/reset_teacher_code", methods=["POST"])
    def school_exam_reset_code():
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        tid = (body.get("teacher_id") or "").strip()
        if not valid_code(code) or not tid:
            return jsonify({"error": "Données manquantes"}), 400
        with lock:
            store = _load_teachers()
            entry = _school_entry(store, code)
            teacher = next((t for t in entry["teachers"] if t["id"] == tid), None)
            if teacher is None:
                return jsonify({"error": "Enseignant introuvable"}), 404
            existing = {t.get("code_hash") for t in entry["teachers"]}
            new_code = _new_code()
            while _code_hash(code, new_code) in existing:
                new_code = _new_code()
            teacher["code_hash"] = _code_hash(code, new_code)
            teacher["tokens"] = []      # les anciens téléphones sont déconnectés
            save_json(teachers_file, store)
        return jsonify({"ok": True, "code": new_code,
                        "teacher": _public_teacher(teacher)}), 200

    @app.route("/school/exams/delete_teacher", methods=["POST"])
    def school_exam_delete_teacher():
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        tid = (body.get("teacher_id") or "").strip()
        if not valid_code(code) or not tid:
            return jsonify({"error": "Données manquantes"}), 400
        with lock:
            store = _load_teachers()
            entry = _school_entry(store, code)
            entry["teachers"] = [t for t in entry["teachers"] if t["id"] != tid]
            save_json(teachers_file, store)
        return jsonify({"ok": True}), 200

    @app.route("/school/exams/list", methods=["GET"])
    def school_exam_list():
        code = _school_code_arg()
        if not valid_code(code):
            return jsonify({"error": "Code manquant"}), 400
        idx = load_json(_index_path(code), [])
        idx.sort(key=lambda s: s.get("envoye_at", ""), reverse=True)
        return jsonify({"exams": idx}), 200

    @app.route("/school/exams/get", methods=["GET"])
    def school_exam_get():
        code = _school_code_arg()
        exam_id = (request.args.get("id") or "").strip()
        if not valid_code(code) or not _ID_RE.match(exam_id):
            return jsonify({"error": "Examen introuvable"}), 404
        with lock:
            path = _exam_path(code, exam_id)
            exam = load_json(path, None)
            if not exam:
                return jsonify({"error": "Examen introuvable"}), 404
            if exam.get("statut") == "nouveau":
                exam["statut"] = "vu"
                save_json(path, exam)
                _save_summary(code, _summary(exam))
        return jsonify({"exam": exam}), 200

    @app.route("/school/exams/set_status", methods=["POST"])
    def school_exam_set_status():
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        exam_id = (body.get("id") or "").strip()
        statut = (body.get("statut") or "").strip()
        if not valid_code(code) or not _ID_RE.match(exam_id) or statut not in STATUTS:
            return jsonify({"error": "Données invalides"}), 400
        with lock:
            path = _exam_path(code, exam_id)
            exam = load_json(path, None)
            if not exam:
                return jsonify({"error": "Examen introuvable"}), 404
            exam["statut"] = statut
            exam["remarque"] = (body.get("remarque") or "").strip()[:2000] \
                if statut == "a_corriger" else ""
            if statut == "imprime":
                exam["imprime_at"] = _now_iso()
            exam["updated_at"] = _now_iso()
            save_json(path, exam)
            summary = _summary(exam)
            _save_summary(code, summary)
        return jsonify({"ok": True, "exam": summary}), 200

    @app.route("/school/exams/delete", methods=["POST"])
    def school_exam_delete():
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        exam_id = (body.get("id") or "").strip()
        if not valid_code(code) or not _ID_RE.match(exam_id):
            return jsonify({"error": "Examen introuvable"}), 404
        with lock:
            path = _exam_path(code, exam_id)
            if os.path.exists(path):
                os.remove(path)
            _remove_summary(code, exam_id)
        return jsonify({"ok": True}), 200

    logger.info("📝 Examens : routes enseignants/école prêtes (%s)", exams_dir)
    return {"exams_dir": exams_dir}
