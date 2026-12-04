"""
📞 Notifications VoIP Apple (PushKit) pour les appels de l'école vers les
iPhones des parents.

Firebase ne sait pas envoyer de notification VoIP : on parle directement
au serveur d'Apple (APNs, HTTP/2), avec la clé .p8 (authentification par
jeton JWT).

Réglages (Render → Environment) :
  APNS_KEY_ID     identifiant de la clé (ex. 795LYZ39Y8)
  APNS_TEAM_ID    identifiant de l'équipe Apple (ex. 82G755KFW5)
  APNS_BUNDLE_ID  identifiant de l'app parents (com.chronosbabu.parents)
  Fichier secret  /etc/secrets/Authkey.p8 (ou APNS_KEY_PATH)

Sans ces réglages (ou sans les paquets httpx / PyJWT), configured()
renvoie False et le serveur continue d'utiliser Firebase comme avant.
"""

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

try:
    import httpx
    import jwt
    _LIBS_OK = True
except Exception as _e:  # paquets absents : VoIP désactivé
    _LIBS_OK = False
    logger.warning("APNs VoIP indisponible (httpx/PyJWT) : %s", _e)

_HOSTS = {
    "production": "https://api.push.apple.com",
    "sandbox": "https://api.sandbox.push.apple.com",
}

# Résultats de send()
OK = "ok"
DEAD = "dead"        # jeton VoIP plus valable (app désinstallée…)
ERROR = "error"      # autre échec : utiliser Firebase à la place


def _key_paths():
    p = (os.environ.get("APNS_KEY_PATH") or "").strip()
    out = [p] if p else []
    out += ["/etc/secrets/Authkey.p8", "/etc/secrets/AuthKey.p8",
            "Authkey.p8", "AuthKey.p8"]
    # tout autre fichier secret (nom différent, majuscules, extension…)
    for d in ("/etc/secrets", "."):
        try:
            for name in sorted(os.listdir(d)):
                full = os.path.join(d, name)
                if d == "." and not name.lower().endswith(".p8"):
                    continue
                if full not in out and os.path.isfile(full) and \
                        os.path.getsize(full) < 10000:
                    out.append(full)
        except Exception:
            pass
    return out


def _secret_file_names():
    """Noms (jamais le contenu) des fichiers secrets vus par le serveur."""
    try:
        return sorted(os.listdir("/etc/secrets"))
    except Exception:
        return []


class ApnsVoip:
    def __init__(self):
        self.key_id = (os.environ.get("APNS_KEY_ID") or "").strip()
        self.team_id = (os.environ.get("APNS_TEAM_ID") or "").strip()
        self.bundle_id = (os.environ.get("APNS_BUNDLE_ID") or "").strip()
        self._key = None
        # Clé collée directement dans une variable (autre possibilité)
        env_key = (os.environ.get("APNS_AUTH_KEY") or "").replace("\\n", "\n")
        if env_key.strip().startswith("-----BEGIN PRIVATE KEY-----"):
            self._key = env_key.strip()
        for p in ([] if self._key else _key_paths()):
            try:
                if os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        k = f.read().strip()
                    if k.startswith("-----BEGIN PRIVATE KEY-----"):
                        self._key = k
                        break
            except Exception:
                continue
        self._lock = threading.Lock()
        self._jwt = None
        self._jwt_at = 0.0
        self._client = None
        # environnement (production / sandbox) qui a marché pour un jeton
        self._env_of = {}

    def missing(self):
        """Ce qui manque (sans aucune valeur secrète), pour /admin/health."""
        out = []
        if not _LIBS_OK:
            out.append("paquets httpx/PyJWT")
        if not self._key:
            out.append("fichier .p8 (fichiers secrets vus : %s)"
                       % (", ".join(_secret_file_names()) or "aucun"))
        if not self.key_id:
            out.append("APNS_KEY_ID")
        if not self.team_id:
            out.append("APNS_TEAM_ID")
        if not self.bundle_id:
            out.append("APNS_BUNDLE_ID")
        return out

    def configured(self):
        return bool(_LIBS_OK and self._key and self.key_id and self.team_id
                    and self.bundle_id)

    # --------------------------------------------------------------
    def _token(self, force=False):
        with self._lock:
            # Apple : jeton valable 1 h, à renouveler au plus toutes les 20 min
            if force or not self._jwt or time.time() - self._jwt_at > 40 * 60:
                self._jwt = jwt.encode(
                    {"iss": self.team_id, "iat": int(time.time())},
                    self._key, algorithm="ES256",
                    headers={"kid": self.key_id})
                self._jwt_at = time.time()
            return self._jwt

    def _http(self):
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(http2=True, timeout=10.0)
            return self._client

    def _post(self, env, device_token, payload, expiration, force_jwt=False):
        headers = {
            "authorization": f"bearer {self._token(force_jwt)}",
            "apns-topic": f"{self.bundle_id}.voip",
            "apns-push-type": "voip",
            "apns-priority": "10",
            "apns-expiration": str(int(expiration or 0)),
        }
        r = self._http().post(f"{_HOSTS[env]}/3/device/{device_token}",
                              json=payload, headers=headers)
        reason = ""
        if r.status_code != 200:
            try:
                reason = (r.json() or {}).get("reason", "")
            except Exception:
                reason = r.text[:100]
        return r.status_code, reason

    def send(self, device_token, payload, expiration=0):
        """Envoie une notification VoIP. Essaie la production puis le
        bac à sable (app installée depuis Xcode). Renvoie OK, DEAD ou
        ERROR."""
        if not self.configured() or not device_token:
            return ERROR
        known = self._env_of.get(device_token)
        envs = [known] if known else ["production", "sandbox"]
        result = ERROR
        for env in envs:
            try:
                status, reason = self._post(env, device_token, payload,
                                            expiration)
                if status == 403 and reason == "ExpiredProviderToken":
                    status, reason = self._post(env, device_token, payload,
                                                expiration, force_jwt=True)
            except Exception as e:
                logger.error("❌ APNs VoIP (%s) : %s", env, e)
                with self._lock:
                    self._client = None   # connexion à refaire
                continue
            if status == 200:
                self._env_of[device_token] = env
                return OK
            if reason in ("BadDeviceToken", "DeviceTokenNotForTopic") and \
                    not known:
                result = DEAD
                continue  # peut-être l'autre environnement
            if status == 410 or reason == "Unregistered":
                return DEAD
            logger.error("❌ APNs VoIP refusé (%s) : %s %s",
                         env, status, reason)
            return ERROR
        if known:
            self._env_of.pop(device_token, None)
        return result


_instance = None
_instance_lock = threading.Lock()


def get_apns():
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = ApnsVoip()
            if _instance.configured():
                logger.info("📞 APNs VoIP prêt (clé %s)", _instance.key_id)
            else:
                logger.warning("📞 APNs VoIP non configuré : appels iPhone "
                               "par Firebase seulement")
        return _instance
