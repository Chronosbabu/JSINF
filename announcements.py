"""
📢 ANNONCES DE L'ADMINISTRATEUR EDUPAY AUX ÉCOLES
==================================================
L'administrateur (application « EduPay Admin ») publie une annonce pour
une, plusieurs ou toutes les écoles. Dans l'application de l'école, elle
s'affiche dans une boîte de dialogue impossible à fermer tant que la
personne n'a pas confirmé l'avoir lue (« J'ai lu et compris »).

Ce n'est pas une messagerie : l'école ne peut pas répondre.

Stockage : announcements.json (fichier système), de la forme
  {"items": [{id, title, body, created_at, targets: [CODES],
              names: {CODE: nom}, cancelled, cancelled_at,
              reads: {CODE: [{at, device}]}}]}

Routes (hors /school/* pour ne jamais être bloquées par la coupure
d'accès : l'annonce doit rester lisible) :
  GET  /announcements/pending?school_code=XXX → {"announcements": [...]}
  POST /announcements/ack      {school_code, id, device?}
  POST /admin/send_announcement   {admin_password, title, body,
                                   school_codes: [...] | all: true}
  POST /admin/list_announcements  {admin_password}
  POST /admin/cancel_announcement {admin_password, id}
"""

import datetime
import logging
import os
import secrets

logger = logging.getLogger("edupay")

ANNOUNCEMENTS_FILE_NAME = "announcements.json"

MAX_TITLE = 200
MAX_BODY = 8000
MAX_ITEMS = 500
MAX_READS_PER_SCHOOL = 50


def register_announcements(app, deps):
    from flask import request, jsonify

    data_dir = deps["data_dir"]
    lock = deps["lock_cls"](os.path.join(data_dir, "announcements.lock"))
    load_json = deps["load_json"]
    save_json = deps["save_json_atomic"]
    find_school = deps["find_school_entry"]
    list_school_codes = deps["list_school_codes"]
    admin_ok = deps["admin_ok"]

    path = os.path.join(data_dir, ANNOUNCEMENTS_FILE_NAME)
    _cache = {"stamp": None, "data": {"items": []}}

    def _now():
        return datetime.datetime.now().isoformat(timespec="seconds")

    def _clean(store):
        if not isinstance(store, dict):
            store = {}
        items = store.get("items")
        if not isinstance(items, list):
            items = []
        store["items"] = [i for i in items if isinstance(i, dict)]
        return store

    # Lecture mise en cache : chaque ordinateur d'école interroge la route
    # toutes les quelques secondes.
    def _load():
        try:
            st = os.stat(path)
        except OSError:
            _cache["stamp"], _cache["data"] = None, {"items": []}
            return _cache["data"]
        stamp = (st.st_mtime_ns, st.st_size)
        if _cache["stamp"] == stamp:
            return _cache["data"]
        try:
            data = _clean(load_json(path, {}))
        except Exception:
            logger.exception("announcements.json illisible")
            return _cache["data"]
        _cache["stamp"], _cache["data"] = stamp, data
        return data

    def _code(raw):
        return (raw or "").strip().upper()

    def _public(item):
        return {
            "id": item.get("id"),
            "title": item.get("title") or "",
            "body": item.get("body") or "",
            "created_at": item.get("created_at"),
        }

    # ------------------------------------------------------------------
    # Application de l'école
    # ------------------------------------------------------------------
    @app.route("/announcements/pending", methods=["GET"])
    def announcements_pending():
        code = _code(request.args.get("school_code"))
        if not code:
            return jsonify({"error": "Code manquant"}), 400
        items = [
            _public(i) for i in _load()["items"]
            if not i.get("cancelled") and code in (i.get("targets") or [])
        ]
        resp = jsonify({"announcements": items, "server_time": _now()})
        resp.headers["Cache-Control"] = "no-store"
        return resp, 200

    @app.route("/announcements/ack", methods=["POST"])
    def announcements_ack():
        body = request.get_json(silent=True) or {}
        code = _code(body.get("school_code"))
        ann_id = (body.get("id") or "").strip()
        device = (body.get("device") or "").strip()[:100]
        if not code or not ann_id:
            return jsonify({"error": "Code ou annonce manquant"}), 400
        with lock:
            store = _clean(load_json(path, {}))
            item = next((i for i in store["items"]
                         if i.get("id") == ann_id), None)
            if item is None or code not in (item.get("targets") or []):
                return jsonify({"error": "Annonce introuvable"}), 404
            reads = item.get("reads")
            if not isinstance(reads, dict):
                reads = {}
            liste = reads.get(code)
            if not isinstance(liste, list):
                liste = []
            # Un même ordinateur n'est compté qu'une fois.
            if not any(r.get("device") == device for r in liste
                       if isinstance(r, dict)):
                liste.append({"at": _now(), "device": device})
            reads[code] = liste[-MAX_READS_PER_SCHOOL:]
            item["reads"] = reads
            save_json(path, store)
            _cache["stamp"] = None
        logger.info("📢 annonce %s lue par l'école '%s' (%s)",
                    ann_id, code, device or "?")
        return jsonify({"ok": True}), 200

    # ------------------------------------------------------------------
    # Administration
    # ------------------------------------------------------------------
    @app.route("/admin/send_announcement", methods=["POST"])
    def admin_send_announcement():
        body = request.get_json(silent=True) or {}
        if not admin_ok(body.get("admin_password", "")):
            logger.warning("⛔ send_announcement : mauvais mot de passe admin")
            return jsonify({"error": "Mot de passe admin incorrect"}), 401

        title = (body.get("title") or "").strip()
        text = (body.get("body") or "").strip()
        if not title or not text:
            return jsonify({"error": "Le titre et le texte de l'annonce "
                                     "sont obligatoires."}), 400
        if len(title) > MAX_TITLE or len(text) > MAX_BODY:
            return jsonify({"error": "Annonce trop longue."}), 400

        if body.get("all") is True:
            wanted = list_school_codes()
        else:
            raw = body.get("school_codes")
            if not isinstance(raw, list):
                return jsonify({"error": "Aucune école choisie."}), 400
            wanted = [str(c) for c in raw]

        targets, names, unknown = [], {}, []
        for c in wanted:
            real, school = find_school(c)
            if not school:
                unknown.append(c)
                continue
            key = _code(real)
            if key and key not in targets:
                targets.append(key)
                names[key] = school.get("school_name") or key
        if unknown:
            return jsonify({"error": "École(s) introuvable(s) : "
                                     + ", ".join(unknown)}), 404
        if not targets:
            return jsonify({"error": "Aucune école choisie."}), 400

        item = {
            "id": "ANN" + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                  + secrets.token_hex(3).upper(),
            "title": title,
            "body": text,
            "created_at": _now(),
            "targets": targets,
            "names": names,
            "cancelled": False,
            "reads": {},
            "ip": request.remote_addr,
        }
        with lock:
            store = _clean(load_json(path, {}))
            store["items"].append(item)
            store["items"] = store["items"][-MAX_ITEMS:]
            save_json(path, store)
            _cache["stamp"] = None

        logger.warning("📢 annonce %s publiée pour %s", item["id"],
                       ", ".join(targets))
        return jsonify({"id": item["id"], "targets": targets,
                        "names": names, "created_at": item["created_at"]}), 200

    @app.route("/admin/list_announcements", methods=["POST"])
    def admin_list_announcements():
        body = request.get_json(silent=True) or {}
        if not admin_ok(body.get("admin_password", "")):
            return jsonify({"error": "Accès refusé"}), 401
        items = list(reversed(_load()["items"]))
        return jsonify({"announcements": items}), 200

    @app.route("/admin/cancel_announcement", methods=["POST"])
    def admin_cancel_announcement():
        body = request.get_json(silent=True) or {}
        if not admin_ok(body.get("admin_password", "")):
            return jsonify({"error": "Accès refusé"}), 401
        ann_id = (body.get("id") or "").strip()
        with lock:
            store = _clean(load_json(path, {}))
            item = next((i for i in store["items"]
                         if i.get("id") == ann_id), None)
            if item is None:
                return jsonify({"error": "Annonce introuvable"}), 404
            item["cancelled"] = True
            item["cancelled_at"] = _now()
            save_json(path, store)
            _cache["stamp"] = None
        logger.warning("📢 annonce %s retirée", ann_id)
        return jsonify({"ok": True, "id": ann_id}), 200

    return {}
