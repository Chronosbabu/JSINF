"""
🔐 APPAREILS DE CONFIANCE + CONFIRMATION PAR CHIFFRE (comme Google)
=====================================================================

Principe
--------
* Chaque appareil connecté (ordinateur de l'école, téléphone du promoteur)
  reçoit un « jeton d'appareil » secret. L'application l'envoie dans
  l'en-tête  X-Device-Token  à chaque requête.
* Quand quelqu'un se connecte à l'école sur un NOUVEL appareil avec le code
  et le mot de passe, le serveur ne le connecte pas tout de suite :
    1. il tire un chiffre au hasard (ex. 27) affiché sur l'ordinateur ;
    2. le téléphone du promoteur reçoit « C'est vous ? » avec 3 chiffres
       (ex. 30 · 27 · 90) ;
    3. bon chiffre → l'ordinateur est connecté ; mauvais chiffre ou
       « Ce n'est pas moi » → refusé ; sans réponse en 2 min → expiré.
* Un nouveau téléphone promoteur doit lui aussi être approuvé par un
  téléphone promoteur déjà connecté (ou par l'administrateur EduPay).
* Le promoteur voit la liste des appareils et peut en déconnecter un.
* Secours (téléphone perdu, promoteur injoignable) : l'administrateur
  génère une CLÉ DE SECOURS (script admin ou /admin/auth/rescue_key),
  valable une seule fois, pour une école et un côté (école / promoteur).
  Elle ne peut être entrée qu'APRÈS les 2 minutes d'attente sans
  confirmation. Clé « promoteur » : les anciens téléphones promoteur sont
  déconnectés (téléphone perdu).
  Page web de secours : /admin/securite.

Mise en service progressive (variable Render ENFORCE_DEVICE_AUTH)
-----------------------------------------------------------------
* 0 (défaut) : les anciennes versions des applications continuent de
  marcher. Les nouvelles versions obtiennent leur jeton ; un jeton
  révoqué est déjà refusé.
* 1 : à activer QUAND toutes les écoles et promoteurs ont la nouvelle
  version. Toute requête école/promoteur sans jeton valide est refusée,
  et les sessions existantes doivent être approuvées par chiffre.

Fichier de données : DATA_DIR/device_auth.json
"""

import datetime
import hashlib
import hmac
import logging
import os
import secrets
import time

logger = logging.getLogger(__name__)

AUTH_FILE_NAME = "device_auth.json"

REQUEST_TTL_SECONDS = 120          # durée de validité d'une demande
REQUEST_KEEP_SECONDS = 15 * 60     # on garde les demandes finies 15 min
MAX_PENDING_PER_SCHOOL = 5
FAIL_WINDOW_SECONDS = 15 * 60      # anti-essais de mots de passe
MAX_FAILS_IN_WINDOW = 8
LAST_SEEN_EVERY_SECONDS = 10 * 60
RESCUE_KEY_HOURS = 24              # validité d'une clé de secours
MAX_KEY_ATTEMPTS = 5               # essais de clé par demande
ROLES = ("ecole", "promoteur")

# Routes école/promoteur PROTÉGÉES par le jeton d'appareil.
PROTECTED_EXACT = {
    "/backup", "/restore", "/get_mobile_payments", "/get_pending_payments",
    "/validate_payments", "/confirm_mobile_payments", "/reject_payment",
}
# Routes /school/* qui restent publiques (inscription, activation,
# abonnement, formulaires des parents…).
PUBLIC_SCHOOL = {
    "/school/verify_registration_id", "/school/get_info_by_reg_id",
    "/school/activate", "/school/check_subscription",
    "/school/redeem_reconnection_key", "/school/submit_registration",
    "/school/get_autres_frais", "/school/submit_autre_frais_payment",
    "/school/register_fcm_token",   # traité à part ci-dessous
}


def _now():
    return time.time()


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def _hash(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _same(a, b):
    try:
        return hmac.compare_digest(str(a), str(b))
    except Exception:
        return False


def register_device_auth(app, deps):
    from flask import request, jsonify, Response
    from firebase_admin import messaging

    data_dir = deps["data_dir"]
    lock = deps["lock_cls"](os.path.join(data_dir, "device_auth.lock"))
    load_json = deps["load_json"]
    save_json = deps["save_json_atomic"]
    valid_code = deps["valid_school_code"]
    school_path = deps["school_path"]
    read_school = deps["read_school_json"]
    pw_equal = deps["pw_equal"]
    firebase_ready = deps["firebase_ready"]
    admin_password = deps["admin_password"]
    enforce = os.environ.get("ENFORCE_DEVICE_AUTH", "0") == "1"

    auth_file = os.path.join(data_dir, AUTH_FILE_NAME)
    _cache = {"mtime": None, "data": {}}

    # ------------------------------------------------------------------
    # Stockage
    # ------------------------------------------------------------------
    def _load():
        try:
            mtime = os.path.getmtime(auth_file)
        except OSError:
            return {}
        if _cache["mtime"] == mtime:
            return _cache["data"]
        try:
            data = load_json(auth_file, {})
        except Exception:
            logger.exception("device_auth.json illisible")
            data = {}
        _cache.update(mtime=mtime, data=data)
        return data

    def _save(store):
        save_json(auth_file, store)
        _cache["mtime"] = None

    def _school(store, code):
        s = store.setdefault(code.strip().lower(), {})
        s.setdefault("devices", {})
        s.setdefault("pending", {})
        s.setdefault("fails", [])
        s.setdefault("rescue_keys", [])
        return s

    def _clean(s):
        now = _now()
        s["pending"] = {
            k: r for k, r in s["pending"].items()
            if now - r.get("created", 0) < REQUEST_KEEP_SECONDS
        }
        for r in s["pending"].values():
            if r["status"] == "pending" and now > r["expires"]:
                r["status"] = "expired"
        s["fails"] = [t for t in s["fails"] if now - t < FAIL_WINDOW_SECONDS]
        s["rescue_keys"] = [k for k in s.get("rescue_keys", [])
                            if not k.get("used") and now < k["expires"]]

    def _promoters(s):
        return [d for d in s["devices"].values() if d.get("role") == "promoteur"]

    def _new_device(s, role, name, platform, approved_by):
        device_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        s["devices"][device_id] = {
            "id": device_id,
            "role": role,
            "name": (name or "Appareil")[:60],
            "platform": (platform or "")[:20],
            "token_hash": _hash(secret),
            "created_at": _iso(_now()),
            "last_seen": _now(),
            "approved_by": approved_by,
            "fcm_token": None,
        }
        return device_id, f"{device_id}.{secret}"

    def _client_ip():
        fwd = request.headers.get("X-Forwarded-For", "")
        return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or ""

    def _request_school_code():
        code = request.args.get("school_code")
        if not code and request.method in ("POST", "PUT", "DELETE"):
            body = request.get_json(silent=True)
            if isinstance(body, dict):
                code = body.get("school_code")
        return (code or "").strip()

    def check_token(raw):
        """→ (school_key, device) ou (None, None)."""
        if not raw or "." not in raw:
            return None, None
        device_id, secret = raw.split(".", 1)
        h = _hash(secret)
        for key, s in _load().items():
            d = (s.get("devices") or {}).get(device_id)
            if d and _same(d.get("token_hash"), h):
                return key, d
        return None, None

    def _touch(school_key, device_id):
        with lock:
            store = load_json(auth_file, {})
            d = (store.get(school_key) or {}).get("devices", {}).get(device_id)
            if d:
                d["last_seen"] = _now()
                _save(store)

    # ------------------------------------------------------------------
    # Mots de passe : blocage après trop d'erreurs
    # ------------------------------------------------------------------
    def is_locked(code):
        s = _load().get(code.strip().lower()) or {}
        now = _now()
        recent = [t for t in s.get("fails", []) if now - t < FAIL_WINDOW_SECONDS]
        return len(recent) >= MAX_FAILS_IN_WINDOW

    def note_failure(code):
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            s["fails"].append(_now())
            _save(store)
        logger.warning("🔐 mot de passe incorrect pour l'école '%s' (%s)",
                       code, _client_ip())

    def _password_ok(code, password):
        fp = school_path(code)
        if not os.path.exists(fp):
            return None
        data = read_school(fp)
        if data is None:
            return None
        stored = data.get("backup_password")
        if stored is None or not pw_equal(stored, password):
            return False
        return data

    # ------------------------------------------------------------------
    # Notifications aux téléphones du promoteur
    # ------------------------------------------------------------------
    def _notify_promoters(promoters, title, body, data):
        if not firebase_ready():
            return
        tokens = [d["fcm_token"] for d in promoters if d.get("fcm_token")]
        if not tokens:
            return
        payload = {k: str(v) for k, v in data.items()}
        try:
            messaging.send_each_for_multicast(messaging.MulticastMessage(
                notification=messaging.Notification(title=title, body=body),
                data=payload,
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(
                        sound="default"),
                ),
                apns=messaging.APNSConfig(
                    headers={"apns-priority": "10"},
                    payload=messaging.APNSPayload(
                        aps=messaging.Aps(sound="default")),
                ),
                tokens=tokens,
            ))
        except Exception:
            logger.exception("🔐 notification promoteur : échec")

    def _role_label(role):
        return "le téléphone du promoteur" if role == "promoteur" \
            else "l'application de l'école"

    # ------------------------------------------------------------------
    # Contrôle de chaque requête
    # ------------------------------------------------------------------
    def _is_protected(path):
        if path in PROTECTED_EXACT:
            return True
        return path.startswith("/school/") and path not in PUBLIC_SCHOOL

    def _deny(message, revoked=False):
        resp = jsonify({"error": message, "auth_required": True})
        resp.status_code = 401
        if revoked:
            resp.headers["X-Device-Auth"] = "revoked"
        return resp

    @app.before_request
    def _device_guard():
        path = request.path
        protected = _is_protected(path)
        fcm_route = path == "/school/register_fcm_token"
        if not protected and not fcm_route:
            return None
        raw = request.headers.get("X-Device-Token", "").strip()
        if raw:
            key, device = check_token(raw)
            if device is None:
                return _deny("Cet appareil a été déconnecté. "
                             "Reconnectez-vous.", revoked=True)
            code = _request_school_code()
            if code and code.lower() != key:
                return _deny("Cet appareil n'appartient pas à cette école.")
            if _now() - device.get("last_seen", 0) > LAST_SEEN_EVERY_SECONDS:
                try:
                    _touch(key, device["id"])
                except Exception:
                    logger.exception("device_auth : last_seen")
            return None
        if not enforce:
            return None
        if fcm_route:
            body = request.get_json(silent=True) or {}
            if (body.get("role") or "promoteur") != "promoteur":
                return None
        return _deny("Connexion requise : reconnectez-vous.")

    # ------------------------------------------------------------------
    # Connexion
    # ------------------------------------------------------------------
    @app.route("/auth/login", methods=["POST"])
    def auth_login():
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        password = (body.get("password") or "").strip()
        role = (body.get("role") or "ecole").strip()
        name = (body.get("device_name") or "").strip()
        platform = (body.get("platform") or "").strip()
        upgrade = bool(body.get("upgrade"))
        if role not in ROLES:
            return jsonify({"error": "Rôle invalide"}), 400
        if not code or not password or not valid_code(code):
            return jsonify({"error": "Code école ou mot de passe manquant"}), 400
        if is_locked(code):
            return jsonify({"error": "Trop d'essais. Réessayez dans 15 minutes."}), 429

        data = _password_ok(code, password)
        if data is None:
            return jsonify({"error": "École introuvable"}), 404
        if data is False:
            note_failure(code)
            return jsonify({"error": "Mot de passe incorrect"}), 401
        school_name = (data.get("config") or {}).get("schoolName", code)

        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            promoters = _promoters(s)
            direct = (not promoters) or (upgrade and not enforce)
            if direct:
                why = "premier appareil" if not promoters else "mise à jour"
                device_id, token = _new_device(s, role, name, platform, why)
                _save(store)
            else:
                waiting = [r for r in s["pending"].values()
                           if r["status"] == "pending"]
                if len(waiting) >= MAX_PENDING_PER_SCHOOL:
                    return jsonify({"error": "Trop de demandes en attente. "
                                             "Réessayez dans 2 minutes."}), 429
                number = secrets.randbelow(90) + 10
                choices = {number}
                while len(choices) < 3:
                    choices.add(secrets.randbelow(90) + 10)
                choices = list(choices)
                secrets.SystemRandom().shuffle(choices)
                request_id = secrets.token_hex(8)
                poll_secret = secrets.token_urlsafe(24)
                now = _now()
                s["pending"][request_id] = {
                    "id": request_id, "role": role,
                    "device_name": (name or "Appareil")[:60],
                    "platform": platform[:20], "ip": _client_ip(),
                    "number": number, "choices": choices,
                    "created": now, "expires": now + REQUEST_TTL_SECONDS,
                    "status": "pending", "poll_hash": _hash(poll_secret),
                    "token": None, "answered_by": None,
                }
                _save(store)

        if direct:
            logger.info("🔐 école '%s' : appareil %s ajouté (%s, %s)",
                        code, device_id, role, why)
            if promoters:
                _notify_promoters(
                    promoters, "Nouvel appareil connecté",
                    f"« {name or 'Appareil'} » est maintenant connecté à "
                    f"{_role_label(role)}. Si ce n'est pas vous, "
                    f"déconnectez-le dans « Appareils connectés ».",
                    {"type": "device_added", "school_code": code})
            return jsonify({"status": "approved", "device_token": token,
                            "device_id": device_id,
                            "school_name": school_name}), 200

        _notify_promoters(
            promoters, "Quelqu'un essaie de se connecter",
            f"« {name or 'Appareil'} » demande l'accès à {_role_label(role)}. "
            f"Touchez pour confirmer le chiffre affiché.",
            {"type": "login_approval", "school_code": code,
             "request_id": request_id})
        logger.info("🔐 école '%s' : demande %s en attente (%s, %s)",
                    code, request_id, role, _client_ip())
        return jsonify({"status": "pending", "request_id": request_id,
                        "poll_token": poll_secret, "number": number,
                        "expires_in": REQUEST_TTL_SECONDS,
                        "school_name": school_name}), 200

    @app.route("/auth/status", methods=["GET"])
    def auth_status():
        code = (request.args.get("school_code") or "").strip()
        request_id = request.args.get("request_id", "")
        poll = request.args.get("poll_token", "")
        if not code or not valid_code(code):
            return jsonify({"error": "Code manquant"}), 400
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            r = s["pending"].get(request_id)
            if not r or not _same(r["poll_hash"], _hash(poll)):
                return jsonify({"status": "expired"}), 200
            out = {"status": r["status"]}
            if r["status"] == "approved" and r.get("token"):
                out["device_token"] = r["token"]
                out["device_id"] = r["token"].split(".", 1)[0]
                r["token"] = None   # remis une seule fois
                r["status"] = "done"
            _save(store)
        if out["status"] == "done":
            out["status"] = "approved_already"
        return jsonify(out), 200

    # ------------------------------------------------------------------
    # Côté promoteur : demandes à confirmer, réponse, appareils
    # ------------------------------------------------------------------
    def _caller(require_promoter=False):
        key, device = check_token(request.headers.get("X-Device-Token", ""))
        if device is None:
            return None, None, _deny("Appareil non reconnu.", revoked=True)
        if require_promoter and device.get("role") != "promoteur":
            return None, None, (jsonify(
                {"error": "Réservé au téléphone du promoteur."}), 403)
        return key, device, None

    def _public_request(r):
        return {"id": r["id"], "role": r["role"],
                "device_name": r["device_name"], "platform": r["platform"],
                "ip": r["ip"], "choices": r["choices"],
                "created_at": _iso(r["created"]),
                "seconds_left": max(0, int(r["expires"] - _now()))}

    @app.route("/auth/pending", methods=["GET"])
    def auth_pending():
        key, _, err = _caller(require_promoter=True)
        if err:
            return err
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, key)
            _clean(s)
            _save(store)
            items = [_public_request(r) for r in s["pending"].values()
                     if r["status"] == "pending"]
        return jsonify({"requests": items}), 200

    def _decide(s, r, approve, answered_by):
        if approve:
            _, token = _new_device(s, r["role"], r["device_name"],
                                   r["platform"], answered_by)
            r["token"] = token
            r["status"] = "approved"
        else:
            r["status"] = "denied"
        r["answered_by"] = answered_by

    @app.route("/auth/respond", methods=["POST"])
    def auth_respond():
        key, device, err = _caller(require_promoter=True)
        if err:
            return err
        body = request.get_json(silent=True) or {}
        request_id = body.get("request_id", "")
        deny = bool(body.get("deny"))
        try:
            choice = int(body.get("choice")) if not deny else None
        except (TypeError, ValueError):
            return jsonify({"error": "Chiffre invalide"}), 400
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, key)
            _clean(s)
            r = s["pending"].get(request_id)
            if not r or r["status"] != "pending":
                _save(store)
                return jsonify({"result": "expired"}), 200
            ok = (not deny) and choice == r["number"]
            _decide(s, r, ok, f"promoteur:{device['id']}")
            _save(store)
        if deny:
            result = "denied"
        else:
            result = "approved" if ok else "wrong_number"
        logger.info("🔐 école '%s' : demande %s → %s", key, request_id, result)
        return jsonify({"result": result}), 200

    def _public_device(d, current_id=None):
        return {"id": d["id"], "role": d["role"], "name": d["name"],
                "platform": d["platform"], "created_at": d["created_at"],
                "last_seen": _iso(d.get("last_seen", 0)),
                "current": d["id"] == current_id}

    @app.route("/auth/devices", methods=["GET"])
    def auth_devices():
        key, device, err = _caller()
        if err:
            return err
        s = _load().get(key) or {}
        items = sorted((_public_device(d, device["id"])
                        for d in (s.get("devices") or {}).values()),
                       key=lambda d: d["created_at"])
        return jsonify({"devices": items}), 200

    @app.route("/auth/revoke", methods=["POST"])
    def auth_revoke():
        key, device, err = _caller()
        if err:
            return err
        target = (request.get_json(silent=True) or {}).get("device_id", "")
        if target != device["id"] and device.get("role") != "promoteur":
            return jsonify({"error": "Seul le promoteur peut déconnecter "
                                     "un autre appareil."}), 403
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, key)
            removed = s["devices"].pop(target, None)
            _save(store)
        if not removed:
            return jsonify({"error": "Appareil introuvable"}), 404
        logger.info("🔐 école '%s' : appareil %s déconnecté par %s",
                    key, target, device["id"])
        return jsonify({"message": "Appareil déconnecté"}), 200

    @app.route("/auth/logout", methods=["POST"])
    def auth_logout():
        key, device = check_token(request.headers.get("X-Device-Token", ""))
        if device is not None:
            with lock:
                store = load_json(auth_file, {})
                (store.get(key) or {}).get("devices", {}).pop(device["id"], None)
                _save(store)
        return jsonify({"message": "Déconnecté"}), 200

    @app.route("/auth/fcm", methods=["POST"])
    def auth_fcm():
        key, device, err = _caller()
        if err:
            return err
        fcm = ((request.get_json(silent=True) or {}).get("fcm_token") or "").strip()
        with lock:
            store = load_json(auth_file, {})
            d = (store.get(key) or {}).get("devices", {}).get(device["id"])
            if d is not None:
                d["fcm_token"] = fcm or None
                _save(store)
        return jsonify({"message": "OK"}), 200

    # ------------------------------------------------------------------
    # Administration EduPay (secours : téléphone du promoteur perdu)
    # ------------------------------------------------------------------
    def _admin_ok(body):
        return _same(body.get("admin_password", ""), admin_password)

    @app.route("/admin/auth/overview", methods=["POST"])
    def admin_auth_overview():
        body = request.get_json(silent=True) or {}
        if not _admin_ok(body):
            return jsonify({"error": "Mot de passe admin incorrect"}), 401
        code = (body.get("school_code") or "").strip()
        if not valid_code(code):
            return jsonify({"error": "Code école invalide"}), 400
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            _save(store)
            pending = [dict(_public_request(r), number=r["number"])
                       for r in s["pending"].values() if r["status"] == "pending"]
            devices = [_public_device(d) for d in s["devices"].values()]
        return jsonify({"devices": devices, "pending": pending,
                        "enforce": enforce,
                        "locked": is_locked(code)}), 200

    @app.route("/admin/auth/approve", methods=["POST"])
    def admin_auth_approve():
        body = request.get_json(silent=True) or {}
        if not _admin_ok(body):
            return jsonify({"error": "Mot de passe admin incorrect"}), 401
        code = (body.get("school_code") or "").strip()
        if not valid_code(code):
            return jsonify({"error": "Code école invalide"}), 400
        approve = body.get("action", "approve") == "approve"
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            r = s["pending"].get(body.get("request_id", ""))
            if not r or r["status"] != "pending":
                _save(store)
                return jsonify({"error": "Demande expirée ou introuvable"}), 404
            _decide(s, r, approve, "admin")
            _save(store)
        logger.info("🔐 admin : école '%s' demande %s → %s",
                    code, r["id"], "approuvée" if approve else "refusée")
        return jsonify({"result": "approved" if approve else "denied"}), 200

    # ------------------------------------------------------------------
    # Clé de secours
    # ------------------------------------------------------------------
    def _new_rescue_key():
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return "-".join("".join(secrets.choice(alphabet) for _ in range(4))
                        for _ in range(4))

    def _norm_key(k):
        return "".join(c for c in (k or "").upper() if c.isalnum())

    @app.route("/admin/auth/rescue_key", methods=["POST"])
    def admin_auth_rescue_key():
        body = request.get_json(silent=True) or {}
        if not _admin_ok(body):
            return jsonify({"error": "Mot de passe admin incorrect"}), 401
        code = (body.get("school_code") or "").strip()
        role = (body.get("role") or "ecole").strip()
        if not valid_code(code) or not os.path.exists(school_path(code)):
            return jsonify({"error": "École introuvable"}), 404
        if role not in ROLES:
            return jsonify({"error": "Côté invalide (ecole ou promoteur)"}), 400
        key = _new_rescue_key()
        now = _now()
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            s["rescue_keys"].append({
                "hash": _hash(_norm_key(key)), "role": role,
                "created": now, "expires": now + RESCUE_KEY_HOURS * 3600,
                "used": False,
            })
            _save(store)
        logger.info("🔐 admin : clé de secours créée (école '%s', %s)",
                    code, role)
        return jsonify({"key": key, "role": role,
                        "expires_at": _iso(now + RESCUE_KEY_HOURS * 3600),
                        "valid_hours": RESCUE_KEY_HOURS}), 200

    @app.route("/auth/redeem", methods=["POST"])
    def auth_redeem():
        """Clé de secours entrée sur l'appareil qui attend, APRÈS les
        2 minutes sans confirmation."""
        body = request.get_json(silent=True) or {}
        code = (body.get("school_code") or "").strip()
        if not code or not valid_code(code):
            return jsonify({"error": "Code manquant"}), 400
        given = _hash(_norm_key(body.get("key")))
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _clean(s)
            r = s["pending"].get(body.get("request_id", ""))
            if not r or not _same(r["poll_hash"],
                                  _hash(body.get("poll_token", ""))):
                _save(store)
                return jsonify({"error": "Demande introuvable : "
                                         "recommencez la connexion."}), 404
            if _now() < r["expires"]:
                _save(store)
                return jsonify({"error": "Attendez la fin des 2 minutes."}), 425
            if r["status"] not in ("pending", "expired"):
                _save(store)
                return jsonify({"error": "Cette demande est terminée : "
                                         "recommencez la connexion."}), 409
            if r.get("key_attempts", 0) >= MAX_KEY_ATTEMPTS:
                _save(store)
                return jsonify({"error": "Trop d'essais : recommencez "
                                         "la connexion."}), 429
            match = next((k for k in s["rescue_keys"]
                          if k["role"] == r["role"]
                          and _same(k["hash"], given)), None)
            if match is None:
                r["key_attempts"] = r.get("key_attempts", 0) + 1
                s["fails"].append(_now())
                _save(store)
                left = MAX_KEY_ATTEMPTS - r["key_attempts"]
                return jsonify({"error": f"Clé incorrecte ou déjà utilisée "
                                         f"({left} essai(s) restant(s))."}), 401
            match["used"] = True
            removed = 0
            if r["role"] == "promoteur":
                # Téléphone perdu : les anciens téléphones promoteur sont
                # déconnectés.
                for d in _promoters(s):
                    s["devices"].pop(d["id"], None)
                    removed += 1
            device_id, token = _new_device(s, r["role"], r["device_name"],
                                           r["platform"], "cle_secours")
            r["status"] = "done"
            r["answered_by"] = "cle_secours"
            _save(store)
        logger.warning("🔐 école '%s' : clé de secours utilisée (%s), "
                       "%d ancien(s) téléphone(s) promoteur retiré(s)",
                       code, r["role"], removed)
        return jsonify({"status": "approved", "device_token": token,
                        "device_id": device_id,
                        "removed_promoters": removed}), 200

    @app.route("/admin/auth/revoke", methods=["POST"])
    def admin_auth_revoke():
        body = request.get_json(silent=True) or {}
        if not _admin_ok(body):
            return jsonify({"error": "Mot de passe admin incorrect"}), 401
        code = (body.get("school_code") or "").strip()
        if not valid_code(code):
            return jsonify({"error": "Code école invalide"}), 400
        target = body.get("device_id", "")
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            if target == "all_promoteurs":
                ids = [d["id"] for d in _promoters(s)]
            elif target == "all":
                ids = list(s["devices"])
            else:
                ids = [target] if target in s["devices"] else []
            for i in ids:
                s["devices"].pop(i, None)
            if body.get("unlock"):
                s["fails"] = []
            _save(store)
        logger.info("🔐 admin : école '%s' → %d appareil(s) déconnecté(s)",
                    code, len(ids))
        return jsonify({"removed": len(ids)}), 200

    @app.route("/admin/securite", methods=["GET"])
    def admin_securite_page():
        resp = Response(ADMIN_PAGE, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    def issue_device(code, role, name, platform, why):
        """Jeton pour un appareil déjà vérifié autrement (ex. activation
        de l'école avec son ID d'enregistrement)."""
        with lock:
            store = load_json(auth_file, {})
            s = _school(store, code)
            _, token = _new_device(s, role, name, platform, why)
            _save(store)
        return token

    logger.info("🔐 Appareils de confiance actifs (ENFORCE_DEVICE_AUTH=%s)",
                enforce)
    return {"is_locked": is_locked, "note_failure": note_failure,
            "check_token": check_token, "issue_device": issue_device}


ADMIN_PAGE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sécurité des écoles</title>
<style>
body{font-family:system-ui,sans-serif;max-width:720px;margin:0 auto;padding:16px;background:#f5f6fa;color:#1a1a2e}
h1{font-size:1.3rem}section{background:#fff;border-radius:10px;padding:14px;margin:12px 0;box-shadow:0 1px 3px #0002}
input,button{font-size:1rem;padding:8px;margin:4px 0;border-radius:6px;border:1px solid #bbb}
input{width:100%;box-sizing:border-box}button{background:#1a237e;color:#fff;border:0;cursor:pointer}
button.rouge{background:#c62828}.num{font-size:1.6rem;font-weight:700}
.item{border-top:1px solid #eee;padding:8px 0}small{color:#666}
</style></head><body>
<h1>🔐 Sécurité des écoles — administration EduPay</h1>
<section>
<input id="pw" type="password" placeholder="Mot de passe admin">
<input id="code" placeholder="Code école (ex : MAPENDO)">
<button onclick="charger()">Afficher</button>
<div id="msg"></div>
</section>
<section><h2>Demandes de connexion en attente</h2><div id="pending">—</div></section>
<section><h2>Appareils connectés</h2><div id="devices">—</div>
<button class="rouge" onclick="revoke('all_promoteurs')">Déconnecter tous les téléphones promoteur (téléphone perdu)</button>
<button onclick="revoke('', true)">Débloquer après trop d'essais</button>
</section>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function post(url,extra){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify(Object.assign({admin_password:$('pw').value,school_code:$('code').value.trim()},extra||{}))});
 const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||('Erreur '+r.status));return j;}
async function charger(){$('msg').textContent='';try{const j=await post('/admin/auth/overview');
 $('pending').innerHTML=j.pending.length?j.pending.map(p=>`<div class="item">${esc(p.device_name)} <small>(${p.role==='promoteur'?'téléphone promoteur':'école'}, ${esc(p.ip)}, ${p.seconds_left}s)</small><br>
 Chiffre affiché sur l'appareil : <span class="num">${p.number}</span><br>
 <button onclick="decide('${esc(p.id)}','approve')">Approuver</button> <button class="rouge" onclick="decide('${esc(p.id)}','deny')">Refuser</button></div>`).join(''):'Aucune demande.';
 $('devices').innerHTML=j.devices.length?j.devices.map(d=>`<div class="item">${esc(d.name)} <small>(${d.role}, ${esc(d.platform)}, vu ${esc(d.last_seen)})</small>
 <button class="rouge" onclick="revoke('${esc(d.id)}')">Déconnecter</button></div>`).join(''):'Aucun appareil.';
 $('msg').textContent=(j.locked?'⚠️ Connexions bloquées (trop d\\'essais). ':'')+(j.enforce?'Protection stricte : ACTIVE':'Protection stricte : en transition');
 }catch(e){$('msg').textContent='❌ '+e.message;}}
async function decide(id,action){try{await post('/admin/auth/approve',{request_id:id,action});charger();}catch(e){alert(e.message);}}
async function revoke(id,unlock){if(id&&!confirm('Confirmer ?'))return;try{await post('/admin/auth/revoke',{device_id:id,unlock:!!unlock});charger();}catch(e){alert(e.message);}}
</script></body></html>"""
