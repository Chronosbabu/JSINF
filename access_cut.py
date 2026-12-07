"""
⛔ COUPURE DE L'ACCÈS À LA GESTION — décidée par l'administrateur EduPay
=========================================================================
L'administrateur (application « EduPay Admin ») peut couper, en cas
d'urgence, l'accès d'une école à la gestion, puis le rétablir.

Côté serveur :
  - l'état est gardé dans access_cuts.json (fichier système, séparé de
    schools_registry.json pour qu'aucune autre route ne puisse l'effacer
    en réécrivant la fiche de l'école) ;
  - tant qu'une école est coupée, toutes les routes de GESTION de
    l'application de l'école sont refusées (403, en-tête X-Access-Cut: 1).
    L'application des parents, celle du promoteur et les formulaires des
    parents ne sont pas touchés ;
  - l'application de l'école interroge /school/access_status toutes les
    quelques secondes : dès qu'elle est en ligne, elle se coupe ou se
    reconnecte automatiquement.

Routes :
  GET  /school/access_status?school_code=XXX  → {"access_cut": bool, ...}
  POST /admin/set_access_cut   {admin_password, school_code,
                                confirm_code, cut: true|false, reason?}
  POST /admin/list_access_cuts {admin_password}
"""

import datetime
import logging
import os

logger = logging.getLogger("edupay")

ACCESS_FILE_NAME = "access_cuts.json"

ACCESS_CUT_MESSAGE = ("Votre connexion à la gestion a été coupée, "
                      "veuillez contacter l'administrateur EduPay.")

# Routes de gestion (hors /school/*) utilisées par l'application de l'école.
BLOCKED_EXACT = {
    "/backup", "/restore",
    "/record_payment", "/get_pending_payments", "/validate_payments",
    "/reject_payment", "/get_mobile_payments", "/confirm_mobile_payments",
    "/generate_key", "/verify_key", "/revoke_key", "/list_keys",
    "/generate_student_id",
}

# Routes /school/* qui restent ouvertes même pour une école coupée :
# état de l'accès, abonnement, activation, application du promoteur,
# formulaires des parents.
ALLOWED_SCHOOL = {
    "/school/access_status",
    "/school/check_subscription",
    "/school/redeem_reconnection_key",
    "/school/verify_registration_id",
    "/school/get_info_by_reg_id",
    "/school/activate",
    # application du promoteur
    "/school/get_promoter_requests",
    "/school/get_promoter_summary",
    "/school/register_fcm_token",
    "/school/resolve_promoter_request",
    # formulaires des parents
    "/school/submit_registration",
    "/school/get_autres_frais",
    "/school/submit_autre_frais_payment",
}


def is_blocked_path(path):
    if path in BLOCKED_EXACT:
        return True
    return path.startswith("/school/") and path not in ALLOWED_SCHOOL


def register_access_cut(app, deps):
    from flask import request, jsonify

    data_dir = deps["data_dir"]
    lock = deps["lock_cls"](os.path.join(data_dir, "access_cuts.lock"))
    load_json = deps["load_json"]
    save_json = deps["save_json_atomic"]
    find_school = deps["find_school_entry"]
    admin_ok = deps["admin_ok"]

    access_file = os.path.join(data_dir, ACCESS_FILE_NAME)
    _cache = {"stamp": None, "data": {}}

    # ------------------------------------------------------------------
    # Stockage (lecture mise en cache : la vérification a lieu à chaque
    # requête de l'application de l'école)
    # ------------------------------------------------------------------
    def _load():
        try:
            st = os.stat(access_file)
        except OSError:
            _cache["stamp"], _cache["data"] = None, {}
            return {}
        stamp = (st.st_mtime_ns, st.st_size)
        if _cache["stamp"] == stamp:
            return _cache["data"]
        try:
            data = load_json(access_file, {})
            if not isinstance(data, dict):
                data = {}
        except Exception:
            # Fichier illisible : on garde le dernier état connu plutôt
            # que de rouvrir par erreur une école coupée.
            logger.exception("access_cuts.json illisible")
            return _cache["data"]
        _cache["stamp"], _cache["data"] = stamp, data
        return data

    def is_cut(code):
        code = (code or "").strip().upper()
        if not code:
            return False
        entry = _load().get(code)
        return bool(entry and entry.get("cut"))

    def _entry(code):
        return _load().get((code or "").strip().upper()) or {}

    def _now():
        return datetime.datetime.now().isoformat(timespec="seconds")

    def _request_school_code():
        code = request.args.get("school_code")
        if not code and request.method in ("POST", "PUT", "DELETE"):
            body = request.get_json(silent=True)
            if isinstance(body, dict):
                code = body.get("school_code")
        return (code or "").strip()

    def _cut_response():
        resp = jsonify({
            "error": ACCESS_CUT_MESSAGE,
            "access_cut": True,
            "code": "ACCESS_CUT",
        })
        resp.status_code = 403
        resp.headers["X-Access-Cut"] = "1"
        return resp

    # ------------------------------------------------------------------
    # Contrôle de chaque requête
    # ------------------------------------------------------------------
    @app.before_request
    def _access_cut_guard():
        if request.method == "OPTIONS" or not is_blocked_path(request.path):
            return None
        code = _request_school_code()
        if code and is_cut(code):
            logger.info("⛔ accès coupé : %s refusé pour l'école '%s'",
                        request.path, code)
            return _cut_response()
        return None

    # ------------------------------------------------------------------
    # État pour l'application de l'école
    # ------------------------------------------------------------------
    @app.route("/school/access_status", methods=["GET"])
    def school_access_status():
        code = (request.args.get("school_code") or "").strip()
        if not code:
            return jsonify({"error": "Code manquant"}), 400
        cut = is_cut(code)
        resp = jsonify({
            "access_cut": cut,
            "message": ACCESS_CUT_MESSAGE if cut else "",
            "server_time": _now(),
        })
        resp.headers["Cache-Control"] = "no-store"
        return resp, 200

    # ------------------------------------------------------------------
    # Administration
    # ------------------------------------------------------------------
    @app.route("/admin/set_access_cut", methods=["POST"])
    def admin_set_access_cut():
        body = request.get_json(silent=True) or {}
        if not admin_ok(body.get("admin_password", "")):
            logger.warning("⛔ set_access_cut : mauvais mot de passe admin")
            return jsonify({"error": "Mot de passe admin incorrect"}), 401

        code = (body.get("school_code") or "").strip()
        confirm = (body.get("confirm_code") or "").strip()
        cut = body.get("cut")
        if not code:
            return jsonify({"error": "Code école manquant"}), 400
        if not isinstance(cut, bool):
            return jsonify({"error": "Action manquante (couper ou "
                                     "reconnecter)"}), 400
        # Double sécurité : le code retapé doit être identique.
        if confirm.upper() != code.upper():
            return jsonify({"error": "Le code de confirmation ne "
                                     "correspond pas au code de "
                                     "l'école."}), 400

        real_code, school = find_school(code)
        if not school:
            return jsonify({"error": "École introuvable"}), 404
        key = real_code.strip().upper()
        reason = (body.get("reason") or "").strip()[:300]

        with lock:
            store = load_json(access_file, {})
            if not isinstance(store, dict):
                store = {}
            entry = store.get(key) or {}
            was_cut = bool(entry.get("cut"))
            now = _now()
            entry["cut"] = cut
            entry["school_name"] = school.get("school_name") or key
            if cut:
                entry["cut_at"] = now
                entry["reason"] = reason
            else:
                entry["restored_at"] = now
            history = entry.get("history") or []
            history.append({
                "action": "coupure" if cut else "reconnexion",
                "at": now,
                "ip": request.remote_addr,
                "reason": reason,
            })
            entry["history"] = history[-50:]
            store[key] = entry
            save_json(access_file, store)
            _cache["stamp"] = None

        logger.warning("⛔ accès %s pour l'école '%s' (était %s)",
                       "COUPÉ" if cut else "RÉTABLI", key,
                       "coupé" if was_cut else "actif")
        return jsonify({
            "school_code": key,
            "school_name": entry["school_name"],
            "access_cut": cut,
            "changed": was_cut != cut,
            "at": now,
        }), 200

    @app.route("/admin/list_access_cuts", methods=["POST"])
    def admin_list_access_cuts():
        body = request.get_json(silent=True) or {}
        if not admin_ok(body.get("admin_password", "")):
            return jsonify({"error": "Accès refusé"}), 401
        data = _load()
        items = [{"school_code": k, **v} for k, v in data.items()]
        items.sort(key=lambda x: x.get("cut_at") or "", reverse=True)
        return jsonify({"schools": items}), 200

    return {
        "is_cut": is_cut,
        "entry": _entry,
        "message": ACCESS_CUT_MESSAGE,
    }
