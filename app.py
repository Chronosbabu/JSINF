from flask import Flask, request, jsonify, send_from_directory
import json
import os
import re
import time
import datetime
import secrets
import string
import logging
import sys
import hashlib
import hmac
import shutil
import threading
import unicodedata
import functools
try:
    import fcntl
except ImportError:          # Windows (dev local) : pas de verrou inter-processus
    fcntl = None
import firebase_admin
from firebase_admin import credentials, messaging
# ⚡ SYNC PAIEMENTS — synchronisation silencieuse des paiements école → parents
from payment_sync import (
    register_payment_sync, get_payment_version, bump_payment_versions,
)
# 📞 APPELS AUDIO — l'école appelle le parent (WebRTC, signalisation seule)
from voice_calls import register_voice_calls
# ✍️ « écrit… » dans la messagerie
from chat_typing import register_chat_typing
from device_auth import register_device_auth
from access_cut import register_access_cut
from announcements import register_announcements
from parent_opens import register_parent_opens
from exams import register_exams

app = Flask(__name__)

DATA_DIR = os.environ.get("DATA_DIR", "/var/data/school_data")
os.makedirs(DATA_DIR, exist_ok=True)

KEYS_FILE                  = os.path.join(DATA_DIR, "keys_store.json")
IDS_FILE                   = os.path.join(DATA_DIR, "ids_store.json")
PENDING_FILE                = os.path.join(DATA_DIR, "pending_payments.json")
MOBILE_PAYMENTS_FILE        = os.path.join(DATA_DIR, "mobile_payments.json")
SCHOOLS_FILE                = os.path.join(DATA_DIR, "schools_registry.json")
ATTENDANCE_FILE             = os.path.join(DATA_DIR, "attendance_records.json")
MESSAGES_FILE                = os.path.join(DATA_DIR, "parent_messages.json")
MESSAGES_SEQ_FLOOR_FILE      = os.path.join(DATA_DIR, "messages_seq_floor.json")
PENDING_REGISTRATIONS_FILE  = os.path.join(DATA_DIR, "pending_registrations.json")
PENDING_AUTRES_FRAIS_FILE   = os.path.join(DATA_DIR, "pending_autres_frais.json")
SUBSCRIPTION_KEYS_FILE      = os.path.join(DATA_DIR, "subscription_keys.json")
PROMOTER_SUMMARY_FILE       = os.path.join(DATA_DIR, "promoter_summary.json")
PROMOTER_PENDING_REQUESTS_FILE  = os.path.join(DATA_DIR, "promoter_pending_requests.json")
PROMOTER_RESOLVED_REQUESTS_FILE = os.path.join(DATA_DIR, "promoter_resolved_requests.json")
FCM_TOKENS_FILE             = os.path.join(DATA_DIR, "fcm_tokens.json")
PARENT_DEVICES_FILE         = os.path.join(DATA_DIR, "parent_devices.json")
# 🗑️ Codes des écoles supprimées définitivement par l'administrateur :
# un code présent ici est refusé partout (comme un code invalide), pour
# qu'aucun ancien ordinateur ne puisse recréer l'école en sauvegardant.
DELETED_SCHOOLS_FILE        = os.path.join(DATA_DIR, "deleted_schools.json")

# Dossier de l'HISTORIQUE des sauvegardes (un sous-dossier par école).
# Ce dossier n'est pas un fichier .json : il n'apparaît donc dans aucune
# des listes de fichiers écoles du serveur.
BACKUPS_DIR = os.path.join(DATA_DIR, "backups")

# ====================================================================
# ⚡ RÉGLAGES DE SÉCURITÉ (variables d'environnement Render)
# --------------------------------------------------------------------
# ADMIN_PASSWORD          : mot de passe admin (METTEZ-LE dans Render ;
#                           la valeur ci-dessous n'est qu'un secours).
# STRICT_AUTH=1           : à activer QUAND l'application sera mise à jour :
#                           /restore exigera alors le mot de passe, et
#                           /backup refusera les écoles inconnues.
# REQUIRE_BASE_REVISION=1 : à activer QUAND l'application enverra
#                           "base_revision" : /backup refusera alors toute
#                           sauvegarde qui n'indique pas la révision.
# BACKUP_GUARD_RATIO=0.7  : une sauvegarde qui contient moins de 70 % des
#                           élèves / paiements du serveur est refusée.
# MAX_SNAPSHOTS=40        : nombre de versions gardées par école.
# WEBHOOK_SECRET          : secret optionnel pour les webhooks Mobile Money.
# ====================================================================
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "edupay_admin_2026")
STRICT_AUTH = os.environ.get("STRICT_AUTH", "0") == "1"
REQUIRE_BASE_REVISION = os.environ.get("REQUIRE_BASE_REVISION", "0") == "1"
try:
    GUARD_RATIO = float(os.environ.get("BACKUP_GUARD_RATIO", "0.7"))
except ValueError:
    GUARD_RATIO = 0.7
try:
    MAX_SNAPSHOTS = max(5, int(os.environ.get("MAX_SNAPSHOTS", "40")))
except ValueError:
    MAX_SNAPSHOTS = 40
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")

AIRTEL_MERCHANT_ID  = os.environ.get('AIRTEL_MERCHANT_ID', '')
AIRTEL_API_KEY      = os.environ.get('AIRTEL_API_KEY', '')
ORANGE_MERCHANT_ID  = os.environ.get('ORANGE_MERCHANT_ID', '')
ORANGE_API_KEY      = os.environ.get('ORANGE_API_KEY', '')
VODACOM_MERCHANT_ID = os.environ.get('VODACOM_MERCHANT_ID', '')
VODACOM_API_KEY     = os.environ.get('VODACOM_API_KEY', '')

SUBSCRIPTION_TEST_MODE = False
SUBSCRIPTION_DURATION_SECONDS = 60 if SUBSCRIPTION_TEST_MODE else 30 * 24 * 60 * 60

MONTHS = [
    'Septembre', 'Octobre', 'Novembre', 'Decembre',
    'Janvier', 'Fevrier', 'Mars', 'Avril', 'Mai', 'Juin'
]

KEY_TYPES = {'PAY', 'DISC', 'INSC', 'AFR', 'MSG'}

SYSTEM_FILES = {
    'keys_store.json', 'ids_store.json',
    'pending_payments.json', 'mobile_payments.json',
    'schools_registry.json',
    'attendance_records.json', 'parent_messages.json',
    'messages_seq_floor.json',
    'pending_registrations.json', 'pending_autres_frais.json',
    'subscription_keys.json',
    'promoter_summary.json', 'promoter_pending_requests.json',
    'promoter_resolved_requests.json',
    'fcm_tokens.json',
    'parent_devices.json',
    'payments_versions.json',   # ⚡ SYNC PAIEMENTS
    'voice_calls.json',         # 📞 APPELS AUDIO
    'chat_typing.json',         # ✍️ « écrit… »
    'device_auth.json',         # 🔐 appareils de confiance
    'access_cuts.json',         # ⛔ accès à la gestion coupé par l'admin
    'announcements.json',       # 📢 annonces de l'admin aux écoles
    'parent_opens.json',        # 📱 ouvertures de l'app des parents par jour
    'parent_online.json',       # 📱 parents dans l'app en ce moment
    'phone_online.json',        # 📱 téléphones dans l'app en ce moment
    'deleted_schools.json',     # 🗑️ écoles supprimées définitivement
}

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stdout,
)
logger = logging.getLogger("edupay")


# ====================================================================
# ⚡ VERROUS (threads + processus gunicorn)
# --------------------------------------------------------------------
# Avant : seule la messagerie avait un verrou. Les routes qui lisent puis
# réécrivent le fichier d'une école (/backup, validations, webhooks...)
# pouvaient s'écraser mutuellement. Maintenant TOUTES les écritures de
# données passent par _DATA_LOCK. Le verrou est "réentrant" : une fonction
# qui le tient peut en appeler une autre qui le prend aussi, sans blocage.
# ====================================================================

class _ReentrantFileLock:
    def __init__(self, path):
        self.path = path
        self._tl = threading.RLock()
        self._depth = 0
        self._fd = None

    def __enter__(self):
        self._tl.acquire()
        try:
            if self._depth == 0 and fcntl is not None:
                self._fd = open(self.path, 'a')
                fcntl.flock(self._fd, fcntl.LOCK_EX)
            self._depth += 1
        except Exception:
            self._tl.release()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._depth -= 1
            if self._depth == 0 and self._fd is not None:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                finally:
                    self._fd.close()
                    self._fd = None
        finally:
            self._tl.release()
        return False


_DATA_LOCK = _ReentrantFileLock(os.path.join(DATA_DIR, "data.lock"))
_MSG_LOCK = _ReentrantFileLock(os.path.join(DATA_DIR, "parent_messages.lock"))


def _messages_lock():
    """Verrou de la messagerie (conserve l'ancien nom)."""
    return _MSG_LOCK


def _locked(fn):
    """Décorateur : toute la route s'exécute sous _DATA_LOCK."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _DATA_LOCK:
            return fn(*args, **kwargs)
    return wrapper


# ====================================================================
# FICHIERS JSON — lecture / écriture ATOMIQUE
# ====================================================================

def _load_json(path, default):
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    return default


def _save_json_atomic(path, data):
    """Écriture atomique : le fichier n'est jamais à moitié écrit, même si
    le serveur redémarre au milieu d'une sauvegarde."""
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


def _save_json(path, data):
    """Toutes les écritures du serveur sont désormais atomiques."""
    _save_json_atomic(path, data)


# ====================================================================
# ⚡ CODE ÉCOLE → CHEMIN DE FICHIER (sécurisé)
# --------------------------------------------------------------------
# Avant : le code école servait directement de nom de fichier. Avec
# "schools_registry" ou "../autre", on pouvait écraser un fichier système
# ou sortir du dossier de données. Maintenant le code doit ne contenir que
# lettres, chiffres, "-" et "_", et ne doit pas être un nom de fichier
# système. Un code invalide donne un chemin qui n'existe jamais (les
# routes répondent alors "École introuvable").
# ====================================================================

_SCHOOL_CODE_RE = re.compile(r'^[\w-]{1,40}$')
_INVALID_SCHOOL_PATH = os.path.join(DATA_DIR, "__invalid_school_code__.json")


_deleted_schools_cache = {"sig": None, "codes": frozenset()}
_deleted_schools_cache_lock = threading.Lock()


def _deleted_school_codes():
    """Codes (en MAJUSCULES) des écoles supprimées définitivement."""
    try:
        st = os.stat(DELETED_SCHOOLS_FILE)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return frozenset()
    with _deleted_schools_cache_lock:
        if _deleted_schools_cache["sig"] == sig:
            return _deleted_schools_cache["codes"]
    try:
        with open(DELETED_SCHOOLS_FILE, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        codes = frozenset(str(c).strip().upper() for c in (raw or {}).keys())
    except Exception:
        # Fichier illisible : on garde la dernière liste connue (jamais vide
        # par erreur, sinon une école supprimée pourrait revenir).
        logger.exception("deleted_schools.json illisible")
        return _deleted_schools_cache["codes"]
    with _deleted_schools_cache_lock:
        _deleted_schools_cache["sig"] = sig
        _deleted_schools_cache["codes"] = codes
    return codes


def _valid_school_code(code):
    code = (code or '').strip()
    return bool(_SCHOOL_CODE_RE.match(code)) and \
        f"{code.lower()}.json" not in SYSTEM_FILES and \
        code.upper() not in _deleted_school_codes()


def _school_path(code):
    code = (code or '').strip()
    if not _valid_school_code(code):
        return _INVALID_SCHOOL_PATH
    return os.path.join(DATA_DIR, f"{code.lower()}.json")


def _pw_equal(a, b):
    try:
        return hmac.compare_digest(str(a).encode('utf-8'), str(b).encode('utf-8'))
    except Exception:
        return False


# ====================================================================
# ⚡ HISTORIQUE DES SAUVEGARDES (instantanés)
# --------------------------------------------------------------------
# Avant chaque écriture importante du fichier d'une école, l'ancienne
# version est copiée dans backups/<ecole>/<date>.json (les MAX_SNAPSHOTS
# dernières sont gardées). Plus aucune perte définitive possible.
# ====================================================================

def _backup_dir_for(filepath):
    return os.path.join(BACKUPS_DIR, os.path.basename(filepath)[:-5])


def _list_snapshots(filepath):
    bdir = _backup_dir_for(filepath)
    if not os.path.isdir(bdir):
        return []
    return sorted(f for f in os.listdir(bdir) if f.endswith('.json'))


def _snapshot_before_write(filepath, min_interval_sec=0):
    """Copie l'ancien fichier dans l'historique. min_interval_sec > 0 :
    pas de nouvelle copie si la dernière date de moins de N secondes
    (utilisé pour les modifications automatiques du serveur)."""
    try:
        if not os.path.exists(filepath):
            return None
        bdir = _backup_dir_for(filepath)
        os.makedirs(bdir, exist_ok=True)
        existing = _list_snapshots(filepath)
        if min_interval_sec and existing:
            last_path = os.path.join(bdir, existing[-1])
            if time.time() - os.path.getmtime(last_path) < min_interval_sec:
                return None
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = os.path.join(bdir, f"{ts}.json")
        shutil.copyfile(filepath, dest)
        for old in _list_snapshots(filepath)[:-MAX_SNAPSHOTS]:
            try:
                os.remove(os.path.join(bdir, old))
            except Exception:
                pass
        return dest
    except Exception:
        logger.exception("Instantané avant écriture : échec (non bloquant)")
        return None


def _read_school_json(filepath):
    """Lit le fichier d'une école. Si le fichier est corrompu, tente la
    dernière version valide de l'historique. Retourne None si impossible."""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.error("Fichier école corrompu '%s' : %s", filepath, e)
        for name in reversed(_list_snapshots(filepath)):
            try:
                with open(os.path.join(_backup_dir_for(filepath), name),
                          'r', encoding='utf-8') as f:
                    data = json.load(f)
                logger.warning(
                    "🩹 Lecture de secours depuis l'instantané '%s'", name)
                return data
            except Exception:
                continue
        return None
    except Exception:
        logger.exception("Lecture fichier école impossible : %s", filepath)
        return None


def _open_school(school_code):
    """Retourne (filepath, data, erreur). erreur = (réponse, code) ou None."""
    filepath = _school_path(school_code)
    if not os.path.exists(filepath):
        return None, None, (jsonify({"error": "École introuvable"}), 404)
    saved = _read_school_json(filepath)
    if saved is None:
        return None, None, (jsonify({
            "error": "Fichier école illisible (aucune version de secours)"
        }), 500)
    return filepath, saved, None


def _school_revision(data):
    try:
        return int((data or {}).get('_revision') or 0)
    except (TypeError, ValueError):
        return 0


def _commit_school(filepath, saved, snapshot_interval=600):
    """Écrit le fichier d'une école modifié PAR LE SERVEUR (validation de
    paiement, inscription...) : révision +1, instantané (limité dans le
    temps) puis écriture atomique. L'appelant doit tenir _DATA_LOCK."""
    saved['_revision'] = _school_revision(saved) + 1
    saved['_saved_at'] = datetime.datetime.now().isoformat()
    _snapshot_before_write(filepath, snapshot_interval)
    _save_json(filepath, saved)


def _collect_ids(data):
    ids = set()
    if not isinstance(data, dict):
        return ids
    for yd in (data.get('history') or {}).values():
        for e in (yd or {}).get('eleves', []) or []:
            if isinstance(e, dict) and e.get('id'):
                ids.add(e['id'])
    arch = data.get('elevesSupprimesData')
    if isinstance(arch, dict):
        for e in arch.get('eleves', []) or []:
            if isinstance(e, dict) and e.get('id'):
                ids.add(e['id'])
    return ids


def _school_stats(data):
    students = 0
    txs = 0
    paid_total = 0.0
    for yd in ((data or {}).get('history') or {}).values():
        for e in (yd or {}).get('eleves', []) or []:
            if not isinstance(e, dict):
                continue
            students += 1
            txs += len(e.get('transactions') or [])
            paid = e.get('paid') or {}
            if isinstance(paid, dict):
                for v in paid.values():
                    try:
                        paid_total += float(v or 0)
                    except (TypeError, ValueError):
                        pass
    afr = 0
    for lst in ((data or {}).get('autresFraisPaiementsByYear') or {}).values():
        afr += len(lst or [])
    return {"students": students, "transactions": txs,
            "paid_total": paid_total, "autres_frais_paiements": afr}


def _eleves_paiements_modifies(old, new):
    """⚡ Élèves dont les paiements (paid / transactions) diffèrent entre
    l'ancien fichier du serveur et la nouvelle sauvegarde. Sert à mettre à
    jour la « version des paiements » lue par les applications des parents
    (aucune notification n'est envoyée)."""
    def _par_id(data):
        out = {}
        for yd in ((data or {}).get('history') or {}).values():
            for e in (yd or {}).get('eleves', []) or []:
                if isinstance(e, dict) and e.get('id'):
                    cle = json.dumps(
                        [e.get('paid') or {}, e.get('transactions') or []],
                        sort_keys=True, ensure_ascii=False, default=str)
                    out[str(e['id']).upper()] = out.get(
                        str(e['id']).upper(), '') + cle
        # ⚡ autres frais : un paiement ajouté / annulé change aussi la
        # version des paiements de l'élève (écran des parents à jour).
        afr = {}
        for lst in ((data or {}).get('autresFraisPaiementsByYear')
                    or {}).values():
            for p in lst or []:
                if isinstance(p, dict) and p.get('eleveId'):
                    afr.setdefault(str(p['eleveId']).upper(), []).append(
                        [p.get('id'), p.get('autreFraisId'), p.get('montant')])
        for sid, lignes in afr.items():
            out[sid] = out.get(sid, '') + '|AFR|' + json.dumps(
                sorted(lignes, key=str), ensure_ascii=False, default=str)
        return out
    a, b = _par_id(old), _par_id(new)
    return [sid for sid, v in b.items() if a.get(sid) != v]


_MAX_TX_SUPPRIMEES = 20000


def _maj_tx_supprimees(old, new):
    """⚡ Liste des paiements SUPPRIMÉS (annulés) par une sauvegarde complète,
    au format ["ID_ELEVE|ID_TRANSACTION", ...] (du plus ancien au plus
    récent). La route /school/sync_student_payments refuse de les
    réajouter : un ancien ordinateur en retard ne peut plus faire revenir
    un paiement annulé.
      • reprise de la liste précédente (les applications ne la renvoient
        pas) ;
      • un paiement présent à nouveau dans la sauvegarde en est retiré ;
      • seuls les vrais identifiants comptent (pas les LEG_ ni les
        transactions sans identifiant) ; un élève absent de la sauvegarde
        (archivé, renommé) n'est pas concerné ;
      • au plus _MAX_TX_SUPPRIMEES entrées (les plus anciennes sont
        oubliées)."""
    def _par_eleve(data):
        out = {}
        for yd in ((data or {}).get('history') or {}).values():
            for e in (yd or {}).get('eleves', []) or []:
                if not (isinstance(e, dict) and e.get('id')):
                    continue
                ids = out.setdefault(str(e['id']).strip().upper(), set())
                for t in e.get('transactions') or []:
                    if isinstance(t, dict):
                        tid = str(t.get('id') or '').strip()
                        if tid and not tid.startswith('LEG_'):
                            ids.add(tid)
        return out

    avant, apres = _par_eleve(old), _par_eleve(new)
    vivantes = {f"{sid}|{tid}" for sid, ids in apres.items() for tid in ids}

    liste = [x for x in ((old or {}).get('_tx_supprimees') or [])
             if isinstance(x, str) and x not in vivantes]
    deja = set(liste)
    for sid, ids in avant.items():
        if sid not in apres:
            continue
        for tid in sorted(ids - apres[sid]):
            cle = f"{sid}|{tid}"
            if cle not in deja:
                liste.append(cle)
                deja.add(cle)
    return liste[-_MAX_TX_SUPPRIMEES:]


def _detect_data_loss(old, new):
    """Compare l'état du serveur (old) à la sauvegarde reçue (new).
    Retourne la liste des problèmes (vide = tout va bien). Empêche qu'un PC
    vide, ou très en retard, remplace des données bien plus riches."""
    problems = []
    o = _school_stats(old)
    n = _school_stats(new)
    if o["students"] > 0 and n["students"] == 0:
        problems.append(
            f"la sauvegarde ne contient AUCUN élève alors que le serveur "
            f"en a {o['students']}")
    elif o["students"] >= 5 and n["students"] < o["students"] * GUARD_RATIO:
        problems.append(
            f"élèves : {n['students']} dans la sauvegarde contre "
            f"{o['students']} sur le serveur")
    if o["paid_total"] > 0 and n["paid_total"] < o["paid_total"] * GUARD_RATIO:
        problems.append(
            f"argent perçu : {n['paid_total']:.0f} dans la sauvegarde contre "
            f"{o['paid_total']:.0f} sur le serveur")
    if o["transactions"] >= 5 and \
            n["transactions"] < o["transactions"] * GUARD_RATIO:
        problems.append(
            f"transactions : {n['transactions']} dans la sauvegarde contre "
            f"{o['transactions']} sur le serveur")
    if o["autres_frais_paiements"] >= 5 and \
            n["autres_frais_paiements"] < o["autres_frais_paiements"] * GUARD_RATIO:
        problems.append(
            f"paiements autres frais : {n['autres_frais_paiements']} dans la "
            f"sauvegarde contre {o['autres_frais_paiements']} sur le serveur")
    return problems


# ====================================================================
# FIREBASE ADMIN SDK — initialisation et notifications FCM
# ====================================================================

_firebase_app = None


def _init_firebase():
    """Initialise Firebase Admin SDK à partir de la variable d'environnement
    FIREBASE_SERVICE_ACCOUNT (JSON du compte de service). Ne jamais logguer
    le contenu de cette variable. N'échoue pas le démarrage du serveur si
    la variable est absente ou invalide : les notifications seront alors
    simplement désactivées (les autres fonctionnalités continuent de marcher)."""
    global _firebase_app
    raw = os.environ.get('FIREBASE_SERVICE_ACCOUNT', '')
    if not raw:
        logger.warning(
            "⚠️ FIREBASE_SERVICE_ACCOUNT absente : les notifications FCM "
            "sont désactivées."
        )
        return None
    try:
        service_account_info = json.loads(raw)
        cred = credentials.Certificate(service_account_info)
        _firebase_app = firebase_admin.initialize_app(cred)
        logger.info("✅ Firebase Admin SDK initialisé avec succès.")
        return _firebase_app
    except Exception as e:
        logger.error(
            "❌ Erreur d'initialisation de Firebase Admin SDK "
            "(vérifiez le format JSON de FIREBASE_SERVICE_ACCOUNT) : %s", e
        )
        return None


def _firebase_ready():
    return _firebase_app is not None


# ====================================================================
# ⚡ ANTI-DOUBLONS DE TRANSACTIONS
# ====================================================================
# Cause du bug "le montant se multiplie à chaque clic sur Récupérer" :
# l'application fusionne les transactions locales et celles du serveur.
# Les transactions SANS 'id' ne peuvent jamais être reconnues comme
# doublons côté application, donc elles s'ajoutaient à chaque
# récupération. Solution côté serveur : toute transaction sans 'id'
# reçoit un id STABLE (déterministe : toujours le même pour la même
# transaction du même élève), et les doublons exacts sont supprimés.
#
# NOTE : seules les transactions SANS id (anciennes données) sont
# dédoublonnées par signature (date|mois|montant). Une transaction qui
# possède un id n'est jamais supprimée, sauf si le MÊME id apparaît deux
# fois.
# ====================================================================

def _tx_signature(t):
    try:
        amount = float(t.get('amount', 0) or 0)
    except (TypeError, ValueError):
        amount = 0.0
    return f"{t.get('date', '')}|{t.get('mois', '')}|{amount:.2f}"


def _stable_legacy_tx_id(eleve_id, signature):
    raw = f"{eleve_id}|{signature}".encode('utf-8')
    return "LEG_" + hashlib.sha1(raw).hexdigest()[:16]


def _tx_amount(t):
    try:
        return float(t.get('amount', 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _normalize_eleve_transactions(eleve, rebuild_paid=False):
    """Dédoublonne les transactions d'un élève et donne un id stable à
    celles qui n'en ont pas.

    Quand des doublons sont supprimés, on RETIRE seulement leur montant de
    'paid' (au lieu de reconstruire 'paid' depuis les transactions, ce qui
    effaçait les anciens paiements sans transaction et faisait baisser les
    totaux). La reconstruction complète n'est faite que si
    rebuild_paid=True (route admin de réparation, à utiliser avec prudence).
    Retourne le nombre de doublons supprimés."""
    txs = eleve.get('transactions')
    if not isinstance(txs, list) or not txs:
        return 0

    eleve_id = str(eleve.get('id', ''))
    seen_ids = set()
    leg_sigs = set()
    result = []
    removed = 0
    modified = False
    removed_by_mois = {}

    def _note_removed(tx):
        m = str(tx.get('mois', '') or '')
        if m:
            removed_by_mois[m] = removed_by_mois.get(m, 0.0) + _tx_amount(tx)

    for t in txs:
        if not isinstance(t, dict):
            result.append(t)
            continue
        tid = str(t.get('id') or '').strip()
        if tid:
            if tid in seen_ids:
                removed += 1
                _note_removed(t)
                continue
            seen_ids.add(tid)
            if tid.startswith('LEG_'):
                leg_sigs.add(_tx_signature(t))
            result.append(t)
        else:
            sig = _tx_signature(t)
            if sig in leg_sigs:
                removed += 1
                _note_removed(t)
                continue
            new_id = _stable_legacy_tx_id(eleve_id, sig)
            if new_id in seen_ids:
                removed += 1
                _note_removed(t)
                continue
            t['id'] = new_id
            seen_ids.add(new_id)
            leg_sigs.add(sig)
            modified = True
            result.append(t)

    if removed > 0 or modified:
        eleve['transactions'] = result

    if removed > 0:
        if rebuild_paid:
            paid = {}
            for t in result:
                if not isinstance(t, dict):
                    continue
                mois = str(t.get('mois', '') or '')
                if not mois:
                    continue
                paid[mois] = paid.get(mois, 0) + _tx_amount(t)
            eleve['paid'] = paid
        else:
            paid = eleve.get('paid')
            if isinstance(paid, dict):
                for mois, amt in removed_by_mois.items():
                    if mois in paid:
                        try:
                            paid[mois] = max(0.0, float(paid[mois] or 0) - amt)
                        except (TypeError, ValueError):
                            pass

    return removed


def _normalize_school_data(data, rebuild_paid=False):
    """Applique la normalisation à tous les élèves (années + archive des
    élèves supprimés). Retourne le total de doublons supprimés."""
    total_removed = 0
    if not isinstance(data, dict):
        return 0

    for yd in (data.get('history') or {}).values():
        if not isinstance(yd, dict):
            continue
        for e in yd.get('eleves', []) or []:
            if isinstance(e, dict):
                total_removed += _normalize_eleve_transactions(e, rebuild_paid)

    archive = data.get('elevesSupprimesData')
    if isinstance(archive, dict):
        for e in archive.get('eleves', []) or []:
            if isinstance(e, dict):
                total_removed += _normalize_eleve_transactions(e, rebuild_paid)

    return total_removed


def _store_promoter_summary(school_code, summary, notify=True):
    """Enregistre le résumé du promoteur en REMPLAÇANT entièrement l'ancien
    (aucune fusion : ce que le PC envoie est exactement ce que le promoteur
    voit). Utilisé par /backup et /school/push_promoter_summary."""
    with _DATA_LOCK:
        store = _load_json(PROMOTER_SUMMARY_FILE, {})
        summary['updated_at'] = datetime.datetime.now().isoformat()
        store[school_code.lower()] = summary
        _save_json(PROMOTER_SUMMARY_FILE, store)
    logger.info("promoter_summary : école='%s' résumé remplacé", school_code)

    if notify:
        try:
            money_today = summary.get('moneyToday')
            body = "Le tableau de bord vient d'être mis à jour."
            if isinstance(money_today, (int, float)):
                body = (f"Argent aujourd'hui : {money_today:,.0f} FC — "
                        f"données mises à jour.").replace(',', ' ')
            notify_school_role(
                school_code, "promoteur",
                "Nouvelles données disponibles",
                body,
                data={"type": "summary_update", "school_code": school_code},
            )
        except Exception:
            logger.exception("Notification résumé : échec (non bloquant)")


def _fcm_tokens_key(school_code):
    return school_code.strip().lower()


def register_fcm_token(school_code, role, token, platform):
    """Enregistre (ou met à jour) un token FCM pour une école/role donnés.
    Un même token ne sera jamais dupliqué dans la liste."""
    if not school_code or not token:
        return False

    with _DATA_LOCK:
        store       = _load_json(FCM_TOKENS_FILE, {})
        school_key  = _fcm_tokens_key(school_code)
        tokens_list = store.get(school_key, [])

        now_iso = datetime.datetime.now().isoformat()

        tokens_list = [t for t in tokens_list if t.get('token') != token]

        tokens_list.append({
            "token":        token,
            "role":         role or "unknown",
            "platform":     platform or "unknown",
            "updated_at":   now_iso,
        })

        store[school_key] = tokens_list
        _save_json(FCM_TOKENS_FILE, store)

    logger.info(
        "📱 register_fcm_token : école='%s' role='%s' plateforme='%s'",
        school_code, role, platform,
    )
    return True


def _get_tokens_for_role(school_code, role=None):
    store       = _load_json(FCM_TOKENS_FILE, {})
    school_key  = _fcm_tokens_key(school_code)
    tokens_list = store.get(school_key, [])
    if role is None:
        return [t.get('token') for t in tokens_list if t.get('token')]
    return [
        t.get('token') for t in tokens_list
        if t.get('token') and t.get('role') == role
    ]


def _remove_invalid_tokens(school_code, invalid_tokens):
    if not invalid_tokens:
        return
    with _DATA_LOCK:
        store       = _load_json(FCM_TOKENS_FILE, {})
        school_key  = _fcm_tokens_key(school_code)
        tokens_list = store.get(school_key, [])
        before      = len(tokens_list)
        tokens_list = [
            t for t in tokens_list if t.get('token') not in invalid_tokens
        ]
        store[school_key] = tokens_list
        _save_json(FCM_TOKENS_FILE, store)
    removed = before - len(tokens_list)
    if removed:
        logger.info(
            "🧹 %d token(s) FCM invalide(s)/expiré(s) retiré(s) pour l'école '%s'",
            removed, school_code,
        )


def send_fcm_to_tokens(tokens, title, body, data=None):
    """Envoie une notification FCM à une liste de tokens. Retourne la liste
    des tokens invalides/expirés détectés (à retirer par l'appelant)."""
    if not _firebase_ready() or not tokens:
        return []

    data_payload = {k: str(v) for k, v in (data or {}).items()}
    invalid_tokens = []

    batch_size = 500
    for i in range(0, len(tokens), batch_size):
        batch = tokens[i:i + batch_size]
        message = messaging.MulticastMessage(
            notification=messaging.Notification(title=title, body=body),
            data=data_payload,
            tokens=batch,
        )
        try:
            response = messaging.send_each_for_multicast(message)
        except Exception as e:
            logger.error("❌ Erreur d'envoi FCM (batch) : %s", e)
            continue

        for idx, result in enumerate(response.responses):
            if result.success:
                continue
            error = result.exception
            code = getattr(error, 'code', '') or ''
            msg  = str(error)
            if ('UNREGISTERED' in msg or 'NOT_FOUND' in msg or
                    'INVALID_ARGUMENT' in msg or code in
                    ('NOT_FOUND', 'UNREGISTERED', 'INVALID_ARGUMENT')):
                invalid_tokens.append(batch[idx])
            else:
                logger.warning(
                    "⚠️ Échec d'envoi FCM pour un token (non retiré) : %s", msg
                )

    return invalid_tokens


def notify_school_role(school_code, role, title, body, data=None):
    """Fonction centrale : envoie une notification FCM à tous les
    appareils enregistrés pour une école + un rôle donnés (ex: 'promoteur').
    Nettoie automatiquement les tokens invalides après l'envoi."""
    if not school_code:
        return
    tokens = _get_tokens_for_role(school_code, role)
    if not tokens:
        return
    invalid = send_fcm_to_tokens(tokens, title, body, data)
    if invalid:
        _remove_invalid_tokens(school_code, invalid)


def notify_multiple_schools(school_codes, role, title, body, data=None):
    """Envoie la même notification à plusieurs écoles (même rôle) —
    utile par exemple pour une annonce générale EduPay."""
    for sc in school_codes:
        notify_school_role(sc, role, title, body, data)


def _log_startup_state():
    try:
        files = os.listdir(DATA_DIR)
        school_files = [
            f for f in files
            if f.endswith('.json') and f not in SYSTEM_FILES
        ]
        logger.info(
            "=== DEMARRAGE SERVEUR === DATA_DIR='%s' | %d fichier(s) école "
            "trouvé(s) au démarrage : %s | mode_abonnement=%s (%ds)",
            os.path.abspath(DATA_DIR), len(school_files), school_files,
            "TEST" if SUBSCRIPTION_TEST_MODE else "PRODUCTION",
            SUBSCRIPTION_DURATION_SECONDS,
        )
        logger.info(
            "Sécurité : STRICT_AUTH=%s REQUIRE_BASE_REVISION=%s "
            "GUARD_RATIO=%s MAX_SNAPSHOTS=%s",
            STRICT_AUTH, REQUIRE_BASE_REVISION, GUARD_RATIO, MAX_SNAPSHOTS,
        )
        if not os.environ.get("ADMIN_PASSWORD"):
            logger.warning(
                "⚠️ ADMIN_PASSWORD n'est pas défini dans l'environnement : "
                "le mot de passe admin par défaut du code est utilisé. "
                "Définissez ADMIN_PASSWORD dans Render."
            )
        if not school_files:
            logger.warning(
                "⚠️ Aucun fichier école trouvé au démarrage. Vérifiez que "
                "le disque persistant Render est bien attaché et monté."
            )
    except Exception as e:
        logger.error("Erreur lors du log de démarrage : %s", e)


_init_firebase()
_log_startup_state()


def _generate_registration_id():
    chars  = string.ascii_uppercase + string.digits
    groups = [''.join(secrets.choice(chars) for _ in range(4))
              for _ in range(3)]
    return f"EDU-{'-'.join(groups)}"


def _generate_school_code(school_name):
    words = school_name.strip().upper().split()
    base  = words[0][:8] if words else "SCHOOL"
    # ⚡ le code sert de nom de fichier : on retire accents et symboles
    base = unicodedata.normalize('NFKD', base).encode('ascii', 'ignore').decode('ascii')
    base = re.sub(r'[^A-Z0-9]', '', base) or "SCHOOL"
    schools = _load_json(SCHOOLS_FILE, {})
    code    = base
    counter = 1
    while any(s.get('school_code') == code for s in schools.values()) or \
            not _valid_school_code(code):
        code    = f"{base}{counter}"
        counter += 1
    return code


def _get_all_ids_except(school_code):
    all_ids = set()
    for fname in os.listdir(DATA_DIR):
        if not fname.endswith('.json') or fname in SYSTEM_FILES:
            continue
        if fname == f"{school_code.lower()}.json":
            continue
        fpath = os.path.join(DATA_DIR, fname)
        try:
            with open(fpath, 'r', encoding='utf-8') as f:
                data = json.load(f)
            for yd in data.get('history', {}).values():
                for e in yd.get('eleves', []):
                    eid = e.get('id', '')
                    if eid:
                        all_ids.add(eid)
        except Exception:
            pass
    return all_ids


def _resolve_id_conflicts(school_code, backup_data):
    other_ids = _get_all_ids_except(school_code)
    if not other_ids:
        return backup_data, {}

    own_ids = set()
    for yd in backup_data.get('history', {}).values():
        for e in yd.get('eleves', []):
            eid = e.get('id', '')
            if eid:
                own_ids.add(eid)

    all_used    = other_ids | own_ids
    corrections = {}

    for yd in backup_data.get('history', {}).values():
        for e in yd.get('eleves', []):
            old_id = e.get('id', '')
            if not old_id or old_id not in other_ids:
                continue
            # ⚡ le même élève présent dans plusieurs années garde le MÊME
            # nouvel id (avant : un nouvel id différent par année).
            if old_id in corrections:
                e['id'] = corrections[old_id]
                continue
            match = re.match(r'^(.*?)(\d+)$', old_id)
            base  = match.group(1) if match else old_id + '_'
            counter = 1
            new_id  = f"{base}{counter}"
            while new_id in all_used:
                counter += 1
                new_id  = f"{base}{counter}"
            corrections[old_id] = new_id
            e['id'] = new_id
            all_used.add(new_id)

    if corrections:
        # ⚡ on applique AUSSI la correction aux paiements « autres frais »
        # et aux élèves archivés (avant : ces paiements devenaient orphelins).
        for plist in (backup_data.get('autresFraisPaiementsByYear') or {}).values():
            for p in plist or []:
                if isinstance(p, dict) and p.get('eleveId') in corrections:
                    p['eleveId'] = corrections[p['eleveId']]
        arch = backup_data.get('elevesSupprimesData')
        if isinstance(arch, dict):
            for e in arch.get('eleves', []) or []:
                if isinstance(e, dict) and e.get('id') in corrections:
                    e['id'] = corrections[e['id']]
        logger.info(
            "Conflits d'ID résolus pour l'école '%s' : %s",
            school_code, corrections,
        )

    return backup_data, corrections


def mobile_money_available():
    return bool(AIRTEL_API_KEY or ORANGE_API_KEY or VODACOM_API_KEY)


def _find_in_schools_dict(schools, school_code):
    if not school_code:
        return None, None
    target = school_code.strip().upper()
    for code, school in schools.items():
        if code.upper() == target:
            return code, school
    return None, None


def _find_school_entry(school_code):
    if not school_code:
        return None, None
    schools = _load_json(SCHOOLS_FILE, {})
    return _find_in_schools_dict(schools, school_code)


def _register_orphan_school_file(school_code, fpath=None):
    if not school_code:
        return False

    if school_code.strip().upper() in _deleted_school_codes():
        return False

    with _DATA_LOCK:
        schools = _load_json(SCHOOLS_FILE, {})
        _, existing = _find_in_schools_dict(schools, school_code)
        if existing is not None:
            return False

        if fpath is None:
            fpath = _school_path(school_code)
        if not os.path.exists(fpath):
            return False

        school_data = _read_school_json(fpath)
        if school_data is None:
            logger.error(
                "_register_orphan_school_file : fichier illisible '%s'", fpath)
            return False

        config = school_data.get('config', {})
        reg_id = _generate_registration_id()
        all_reg_ids = {s.get('registration_id') for s in schools.values()}
        while reg_id in all_reg_ids:
            reg_id = _generate_registration_id()

        try:
            mtime = datetime.datetime.fromtimestamp(
                os.path.getmtime(fpath)).isoformat()
        except Exception:
            mtime = datetime.datetime.now().isoformat()

        code_upper = school_code.strip().upper()
        schools[code_upper] = {
            "school_code":     code_upper,
            "school_name":     config.get('schoolName', code_upper),
            "city":            config.get('city', ''),
            "address":         '',
            "director":        config.get('director', ''),
            "phone":           config.get('phone', ''),
            "email":           config.get('email', ''),
            "bank_name":       config.get('bankName', ''),
            "bank_account":    config.get('bankAccount', ''),
            "bank_branch":     config.get('bankBranch', ''),
            "registration_id": reg_id,
            "activated":       True,
            "registered_at":   mtime,
            "activated_at":    mtime,
            "subscription_started_at": None,
            "subscription_expires_at": None,
            "subscription_blocked":    False,
            "recovered":       True,
        }
        _save_json(SCHOOLS_FILE, schools)
    logger.warning(
        "🩹 École orpheline réenregistrée automatiquement : code='%s' "
        "nom='%s' (source='%s')",
        code_upper, schools[code_upper]['school_name'], fpath,
    )
    return True


def _sync_orphan_schools():
    try:
        nb_reparees = 0
        for fname in os.listdir(DATA_DIR):
            if not fname.endswith('.json') or fname in SYSTEM_FILES:
                continue
            school_code = fname[:-5]
            fpath = os.path.join(DATA_DIR, fname)
            if _register_orphan_school_file(school_code, fpath):
                nb_reparees += 1
        if nb_reparees:
            logger.info(
                "🩹 _sync_orphan_schools : %d école(s) réparée(s).",
                nb_reparees,
            )
    except Exception:
        logger.exception("Erreur _sync_orphan_schools")


def _generate_reconnection_key_str():
    chars  = string.ascii_uppercase + string.digits
    groups = [''.join(secrets.choice(chars) for _ in range(4)) for _ in range(3)]
    return f"RECO-{'-'.join(groups)}"


def _start_new_subscription_period(school):
    now     = datetime.datetime.now()
    expires = now + datetime.timedelta(seconds=SUBSCRIPTION_DURATION_SECONDS)
    school['subscription_started_at'] = now.isoformat()
    school['subscription_expires_at'] = expires.isoformat()
    school['subscription_blocked']    = False
    return school


def _compute_subscription_status(school):
    if not school:
        return {
            "valid":             False,
            "blocked":           True,
            "expires_at":        None,
            "seconds_remaining": 0,
        }

    if school.get('subscription_blocked'):
        return {
            "valid":             False,
            "blocked":           True,
            "expires_at":        school.get('subscription_expires_at'),
            "seconds_remaining": 0,
        }

    expires_at_str = school.get('subscription_expires_at')
    if not expires_at_str:
        return {
            "valid":             True,
            "blocked":           False,
            "expires_at":        None,
            "seconds_remaining": None,
        }

    try:
        expires_at = datetime.datetime.fromisoformat(expires_at_str)
    except Exception:
        return {
            "valid":             True,
            "blocked":           False,
            "expires_at":        expires_at_str,
            "seconds_remaining": None,
        }

    now       = datetime.datetime.now()
    remaining = (expires_at - now).total_seconds()
    is_valid  = remaining > 0
    return {
        "valid":             is_valid,
        "blocked":           False,
        "expires_at":        expires_at_str,
        "seconds_remaining": max(0, int(remaining)),
    }


# Montant utilisé par l'application de l'école quand rien n'est configuré
# (FraisScolaires._montantSecoursSiNonConfigure).
MONTANT_SECOURS_NON_CONFIGURE = 35000.0


def _to_float(value):
    """Nombre lu dans le JSON de l'école ; None si absent ou illisible."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _get_required_for_month(config, section, mois, classe=None):
    """Montant requis d'un mois pour une section (et une classe).
    ⚠️ Copie EXACTE de FraisScolaires.getRequiredForMonth (application de
    l'école, frais_scolaires.dart) — les deux doivent rester identiques :
      1. exception de la CLASSE pour ce mois
      2. frais de la CLASSE
      3. exception de la SECTION pour ce mois
      4. frais de la SECTION
      5. 35 000 si rien n'est configuré
    La classe est repérée par « section|numéro », le numéro étant le premier
    mot de la classe complète (« 6 A » → « 6 »)."""
    config = config if isinstance(config, dict) else {}
    classe = (classe or '').strip()
    if classe:
        key = f"{section}|{classe.split(' ')[0]}"
        class_exc = (config.get('monthlyExceptionsByClasse') or {}).get(key)
        if isinstance(class_exc, dict) and mois in class_exc:
            v = _to_float(class_exc[mois])
            if v is not None:
                return v
        fees_classe = config.get('feesByClasse') or {}
        if key in fees_classe:
            v = _to_float(fees_classe[key])
            if v is not None:
                return v
    exc = (config.get('monthlyExceptionsBySection') or {}).get(section)
    if isinstance(exc, dict) and mois in exc:
        v = _to_float(exc[mois])
        if v is not None:
            return v
    v = _to_float((config.get('feesBySection') or {}).get(section))
    if v is not None:
        return v
    return MONTANT_SECOURS_NON_CONFIGURE


# ============================================================================
# ⚡ ÉLÈVES SORTIS (abandon, renvoi, déménagement…) — même règle que
# l'application de l'école (frais_scolaires.dart : moisApresSortie,
# requisPourMois). Après son dernier mois fréquenté, un élève sorti ne doit
# plus rien : le montant requis d'un mois est ce qu'il avait déjà payé.
# Aucun nouveau paiement ne peut être lancé pour lui.
# ============================================================================
def _eleve_sorti(eleve):
    return isinstance(eleve, dict) and eleve.get('sorti') is True


def _mois_apres_sortie(eleve, mois):
    if not _eleve_sorti(eleve) or mois not in MONTHS:
        return False
    dernier = eleve.get('sortieDernierMois') or ''
    idx_dernier = MONTHS.index(dernier) if dernier in MONTHS else -1
    return MONTHS.index(mois) > idx_dernier


def _message_eleve_sorti(eleve):
    motif = (eleve.get('sortieMotif') or 'sorti').strip().lower()
    return (f"Cet élève n'est plus inscrit à l'école ({motif}). "
            "Aucun paiement ne peut être fait pour lui. "
            "Contactez l'école.")


def _required_for_student_month(config, eleve, mois):
    """Montant requis d'un mois pour UN élève.
    ⚠️ Copie EXACTE de FraisScolaires.getRequiredForMonthForEleve :
      1. montant personnalisé de l'élève pour ce mois (négatif → 0)
      2. montant mensuel personnalisé de l'élève (réduction, bourse…)
      3. sinon la règle classe / section ci-dessus."""
    eleve = eleve if isinstance(eleve, dict) else {}
    # ⚡ Élève sorti : après son départ, rien n'est dû (requis = déjà payé).
    if _mois_apres_sortie(eleve, mois):
        return _to_float((eleve.get('paid') or {}).get(mois)) or 0.0
    perso_mois = eleve.get('exceptionsMoisPersonnalisees') or {}
    if isinstance(perso_mois, dict) and mois in perso_mois:
        v = _to_float(perso_mois[mois])
        if v is not None:
            return 0.0 if v < 0 else v
    perso = _to_float(eleve.get('montantMensuelPersonnalise'))
    if perso is not None:
        return perso
    section = eleve.get('section')
    if section is None:
        section = 'Primaire'   # même valeur par défaut que Eleve.fromJson
    return _get_required_for_month(config, section, mois,
                                   eleve.get('classe') or '')


# ============================================================================
# ⚡ AUTRES FRAIS POUR L'APPLICATION DES PARENTS
# Même calcul que l'application de l'école (frais_scolaires.dart :
# autreFraisAppliesToStudent, getMontantAutreFraisPourEleve,
# getTranchesPourEleve, getStatutAutreFrais, repartirSurTranchesAutreFrais).
# Lecture seule : rien n'est modifié dans les données de l'école.
# ============================================================================
_AFR_TOLERANCE = 0.5


def _afr_float(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _afr_classe_numero(classe):
    t = str(classe or '').strip()
    return t.split(' ')[0] if t else t


def _afr_concerne(frais, eleve):
    scope = frais.get('scope') or 'all'
    section = eleve.get('section', '')
    if scope == 'section':
        return frais.get('section') is not None and section == frais.get('section')
    if scope == 'classe':
        return (frais.get('section') is not None
                and frais.get('classe') is not None
                and section == frais.get('section')
                and _afr_classe_numero(eleve.get('classe')) == frais.get('classe'))
    return True


def _afr_montant(frais, eleve):
    section = eleve.get('section', '')
    cle = f"{section}|{_afr_classe_numero(eleve.get('classe'))}"
    par_classe = frais.get('montantsParClasse') or {}
    if cle in par_classe:
        return _afr_float(par_classe[cle])
    par_section = frais.get('montantsParSection') or {}
    if section in par_section:
        return _afr_float(par_section[section])
    return _afr_float(frais.get('montant'))


def _afr_tranches(frais, eleve):
    section = eleve.get('section', '')
    numero = _afr_classe_numero(eleve.get('classe'))
    par_cle = frais.get('tranchesParCle') or {}
    for cle in (f"C:{section}|{numero}", f"S:{section}", 'ALL'):
        liste = par_cle.get(cle)
        if isinstance(liste, list) and liste:
            return [t for t in liste if isinstance(t, dict)]
    return []


def _autres_frais_for_student(data, eleve, current_year):
    """Liste des autres frais qui concernent cet élève, avec le montant dû,
    le payé, le reste, l'état de chaque tranche et les paiements."""
    eleve_id = str(eleve.get('id', '')).strip().upper()
    annules = set(str(x) for x in (data.get('paiementsAutresFraisAnnules') or []))
    supprimes = set(str(x) for x in (data.get('autresFraisSupprimesIds') or []))
    paiements_annee = [
        p for p in ((data.get('autresFraisPaiementsByYear') or {})
                    .get(current_year) or [])
        if isinstance(p, dict)
        and str(p.get('eleveId', '')).strip().upper() == eleve_id
        and str(p.get('id', '')) not in annules]

    result = []
    for frais in data.get('autresFrais') or []:
        if not isinstance(frais, dict) or not frais.get('id'):
            continue
        if str(frais['id']) in supprimes or not _afr_concerne(frais, eleve):
            continue

        # paiements dans l'ordre (date, puis ordre d'enregistrement)
        indexes = [(str(p.get('date') or ''), i, p)
                   for i, p in enumerate(paiements_annee)
                   if p.get('autreFraisId') == frais['id']]
        indexes.sort(key=lambda x: (x[0], x[1]))
        paiements = [p for _, _, p in indexes]
        total_paye = sum(_afr_float(p.get('montant')) for p in paiements)
        tranches = _afr_tranches(frais, eleve)

        etats = []
        if not tranches:
            du = _afr_montant(frais, eleve)
            classique = any(not p.get('saisieLibre') for p in paiements)
            solde = bool(paiements) and (
                classique or total_paye + _AFR_TOLERANCE >= du)
            reste = 0.0 if solde else max(0.0, du - total_paye)
        else:
            du = 0.0
            prochaine = None
            for t in tranches:
                du += _afr_float(t.get('montant'))
                if total_paye + _AFR_TOLERANCE < du and prochaine is None:
                    prochaine = t
            solde = bool(paiements) and prochaine is None
            reste = 0.0 if solde else max(0.0, du - total_paye)
            avant = 0.0
            for i, t in enumerate(tranches):
                m = _afr_float(t.get('montant'))
                fin = avant + m
                verse = min(max(total_paye - avant, 0.0), m)
                if total_paye + _AFR_TOLERANCE >= fin:
                    etat = 'payee'
                elif verse > _AFR_TOLERANCE:
                    etat = 'partielle'
                else:
                    etat, verse = 'non_payee', 0.0
                etats.append({
                    "numero":  i + 1,
                    "nom":     str(t.get('nom') or f"Tranche {i + 1}"),
                    "mois":    str(t.get('mois') or ''),
                    "montant": m,
                    "verse":   m if etat == 'payee' else verse,
                    "reste":   0.0 if etat == 'payee' else max(0.0, m - verse),
                    "etat":    etat,
                })
                avant = fin

        if solde:
            statut = 'paye'
        elif paiements:
            statut = 'partiel'
        else:
            statut = 'non_paye'

        result.append({
            "id":         frais['id'],
            "nom":        str(frais.get('nom') or 'Frais'),
            "montant_du": du,
            "paye":       du if solde and total_paye > du else total_paye,
            "reste":      reste,
            "statut":     statut,
            "tranches":   etats,
            "paiements": [{
                "id":      p.get('id'),
                "montant": _afr_float(p.get('montant')),
                "date":    p.get('date'),
                "tranche": str(p.get('trancheNom') or ''),
            } for p in paiements],
        })

    result.sort(key=lambda f: f['nom'].lower())
    return result


def _required_by_month_for_student(config, eleve):
    """{mois: montant requis} pour les 10 mois de l'année scolaire."""
    return {m: _required_for_student_month(config, eleve, m) for m in MONTHS}


def _distribute_payment(config, eleve, start_mois, total_amount):
    index = MONTHS.index(start_mois) if start_mois in MONTHS else -1
    if index == -1:
        return []

    paid_map  = eleve.get('paid', {})
    remaining = float(total_amount)
    entries   = []

    while remaining > 0 and index < len(MONTHS):
        current_month = MONTHS[index]
        required      = _required_for_student_month(config, eleve, current_month)
        already_paid  = float(paid_map.get(current_month, 0))
        needed        = required - already_paid

        if needed > 0:
            to_add    = min(remaining, needed)
            entries.append({'mois': current_month, 'amount': to_add})
            remaining -= to_add

        index += 1

    return entries


@app.after_request
def _add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = \
        'Content-Type, X-Backup-Password, X-Webhook-Secret'
    response.headers['Access-Control-Max-Age'] = '86400'
    return response


@app.before_request
def _log_incoming_request():
    # ⛔ vérification de l'accès toutes les quelques secondes : pas de log.
    if request.path == '/school/access_status':
        return
    logger.info(
        "→ %s %s | IP=%s",
        request.method, request.path, request.remote_addr,
    )
    # garantit que le robot des rappels urgents tourne dans CE processus
    # (utile si gunicorn utilise --preload ou plusieurs workers).
    try:
        _ensure_reminder_worker()
    except Exception:
        logger.exception("Robot de rappels : démarrage impossible (non bloquant)")


_WEB_DIR = os.path.dirname(os.path.abspath(__file__))


@app.route('/parent.html', methods=['GET'])
def serve_parent_html():
    return send_from_directory(_WEB_DIR, 'parent.html')


@app.route('/parent', methods=['GET'])
def serve_parent_html_alias():
    return send_from_directory(_WEB_DIR, 'parent.html')


@app.route('/admin/register_school', methods=['POST'])
@_locked
def admin_register_school():
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            logger.warning("Tentative d'enregistrement école avec mauvais mot de passe admin")
            return jsonify({"error": "Mot de passe admin incorrect"}), 401

        school_name  = data.get('school_name', '').strip()
        city         = data.get('city', '').strip()
        director     = data.get('director', '').strip()
        phone        = data.get('phone', '').strip()
        email        = data.get('email', '').strip()
        address      = data.get('address', '').strip()
        bank_name    = data.get('bank_name', '').strip()
        bank_account = data.get('bank_account', '').strip()
        bank_branch  = data.get('bank_branch', '').strip()

        if not school_name or not city or not director:
            return jsonify({
                "error": "Nom, ville et directeur sont obligatoires"
            }), 400

        schools     = _load_json(SCHOOLS_FILE, {})
        school_code = _generate_school_code(school_name)
        reg_id      = _generate_registration_id()

        all_reg_ids = {s.get('registration_id') for s in schools.values()}
        while reg_id in all_reg_ids:
            reg_id = _generate_registration_id()

        schools[school_code] = {
            "school_code":     school_code,
            "school_name":     school_name,
            "city":            city,
            "address":         address,
            "director":        director,
            "phone":           phone,
            "email":           email,
            "bank_name":       bank_name,
            "bank_account":    bank_account,
            "bank_branch":     bank_branch,
            "registration_id": reg_id,
            "activated":       False,
            "registered_at":   datetime.datetime.now().isoformat(),
            "activated_at":    None,
            "subscription_started_at": None,
            "subscription_expires_at": None,
            "subscription_blocked":    False,
        }
        _save_json(SCHOOLS_FILE, schools)

        logger.info(
            "✅ École enregistrée : code='%s' nom='%s' registration_id='%s'",
            school_code, school_name, reg_id,
        )

        return jsonify({
            "message":         "École enregistrée avec succès",
            "school_code":     school_code,
            "school_name":     school_name,
            "registration_id": reg_id,
        }), 200
    except Exception as e:
        logger.exception("Erreur admin_register_school")
        return jsonify({"error": str(e)}), 500


@app.route('/school/verify_registration_id', methods=['POST'])
def verify_registration_id():
    try:
        data   = request.get_json()
        reg_id = data.get('registration_id', '').strip().upper()
        if not reg_id:
            return jsonify({"valid": False, "error": "ID manquant"}), 400

        schools = _load_json(SCHOOLS_FILE, {})
        for school_code, school in schools.items():
            if school.get('registration_id', '').upper() == reg_id:
                if school.get('activated'):
                    return jsonify({
                        "valid":       False,
                        "already_used": True,
                        "school_code": school_code,
                        "school_name": school.get('school_name'),
                        "error":       "Cet ID a déjà été utilisé.",
                    }), 200
                return jsonify({
                    "valid":        True,
                    "school_code":  school_code,
                    "school_name":  school.get('school_name'),
                    "city":         school.get('city'),
                    "director":     school.get('director'),
                    "phone":        school.get('phone'),
                    "bank_name":    school.get('bank_name'),
                    "bank_account": school.get('bank_account'),
                }), 200

        return jsonify({
            "valid": False,
            "error": "ID invalide. Vérifiez auprès de l'administrateur EduPay.",
        }), 200
    except Exception as e:
        logger.exception("Erreur verify_registration_id")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_info_by_reg_id', methods=['POST'])
def get_info_by_reg_id():
    try:
        data   = request.get_json()
        reg_id = data.get('registration_id', '').strip().upper()
        if not reg_id:
            return jsonify({"found": False}), 400

        schools = _load_json(SCHOOLS_FILE, {})
        for school_code, school in schools.items():
            if school.get('registration_id', '').upper() == reg_id:
                return jsonify({
                    "found":        True,
                    "school_code":  school_code,
                    "school_name":  school.get('school_name'),
                    "activated":    school.get('activated', False),
                }), 200

        return jsonify({"found": False}), 404
    except Exception as e:
        logger.exception("Erreur get_info_by_reg_id")
        return jsonify({"error": str(e)}), 500


@app.route('/school/activate', methods=['POST'])
@_locked
def activate_school():
    try:
        data     = request.get_json()
        reg_id   = data.get('registration_id', '').strip().upper()
        password = data.get('password', '').strip()

        if not reg_id or not password:
            return jsonify({"error": "Données manquantes"}), 400

        schools     = _load_json(SCHOOLS_FILE, {})
        target_code = None
        for sc, school in schools.items():
            if school.get('registration_id', '').upper() == reg_id:
                if school.get('activated'):
                    return jsonify({"error": "Cet ID a déjà été utilisé."}), 400
                target_code = sc
                break

        if not target_code:
            return jsonify({"error": "ID invalide"}), 404

        schools[target_code]['activated']    = True
        schools[target_code]['activated_at'] = datetime.datetime.now().isoformat()
        _start_new_subscription_period(schools[target_code])
        _save_json(SCHOOLS_FILE, schools)

        school_info = schools[target_code]
        final_name  = school_info.get('school_name', '')
        filepath    = _school_path(target_code)

        if not os.path.exists(filepath):
            initial_data = {
                "config": {
                    "schoolName":                 final_name,
                    "sections":                   ["Maternelle", "Primaire", "Secondaire"],
                    "feesBySection":              {},
                    "feesByClasse":               {},
                    "monthlyExceptionsBySection": {},
                    "monthlyExceptionsByClasse":  {},
                    "classesBySection":           {},
                    "subClassesByClasse":         {},
                    "administrations":            [],
                    "bankName":                   school_info.get('bank_name', ''),
                    "bankAccount":                school_info.get('bank_account', ''),
                    "bankBranch":                 school_info.get('bank_branch', ''),
                    "city":                       school_info.get('city', ''),
                    "director":                   school_info.get('director', ''),
                    "phone":                      school_info.get('phone', ''),
                    "email":                      school_info.get('email', ''),
                },
                "currentYear":    "2025-2026",
                "localIdCounter": 0,
                "history": {"2025-2026": {"eleves": []}},
                "backup_password": password,
                "autresFrais": [],
                "autresFraisPaiementsByYear": {},
                "_revision": 0,
            }
            _save_json(filepath, initial_data)
        # 🔐 premier appareil de l'école : jeton d'appareil direct.
        device_token = None
        try:
            device_token = _device_auth["issue_device"](
                target_code, "ecole",
                (data.get('device_name') or '').strip(),
                (data.get('platform') or '').strip(), "activation")
        except Exception:
            logger.exception("activate : jeton d'appareil non créé")
        return jsonify({
            "message":     "Compte activé avec succès. Bienvenue sur EduPay !",
            "device_token": device_token,
            "school_code": target_code,
            "school_name": final_name,
            "subscription_expires_at": schools[target_code].get('subscription_expires_at'),
            "subscription_seconds":    SUBSCRIPTION_DURATION_SECONDS,
        }), 200
    except Exception as e:
        logger.exception("Erreur activate_school")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/list_schools', methods=['POST'])
@_locked
def list_schools():
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401

        _sync_orphan_schools()

        schools = _load_json(SCHOOLS_FILE, {})
        summary = [{
            "school_code":   sc,
            "school_name":   s.get('school_name'),
            "city":          s.get('city'),
            "director":      s.get('director'),
            "activated":     s.get('activated', False),
            "registered_at": s.get('registered_at'),
            "activated_at":  s.get('activated_at'),
            "subscription":  _compute_subscription_status(s),
            "recovered":     s.get('recovered', False),
            "access_cut":    _access_cut["is_cut"](sc),
            "access_cut_at": _access_cut["entry"](sc).get('cut_at'),
        } for sc, s in schools.items()]
        return jsonify({"schools": summary, "total": len(summary)}), 200
    except Exception as e:
        logger.exception("Erreur list_schools")
        return jsonify({"error": str(e)}), 500


# ====================================================================
# ⚡ SAUVEGARDE / RÉCUPÉRATION — le cœur de la protection des données
# --------------------------------------------------------------------
# /backup :
#   1. code école validé (plus de fichier système écrasé) ;
#   2. mot de passe vérifié (celui enregistré dans le fichier de l'école) ;
#   3. verrou : une seule écriture à la fois ;
#   4. numéro de révision : si l'application envoie "base_revision" et
#      qu'il ne correspond pas à celui du serveur (quelqu'un a sauvegardé
#      entre-temps) → 409, le PC doit d'abord récupérer et fusionner ;
#   5. garde-fou : une sauvegarde qui contient bien moins d'élèves /
#      d'argent / de transactions que le serveur est refusée (409) ;
#      "force": true permet de passer outre, volontairement ;
#   6. l'ancien fichier est copié dans backups/ AVANT d'être remplacé ;
#   7. écriture atomique.
# /restore : LECTURE SEULE (ne réécrit plus jamais le fichier).
# ====================================================================

@app.route('/backup', methods=['POST'])
def backup():
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        backup_data = data.get('data')
        if not school_code or not isinstance(backup_data, dict) or not backup_data:
            return jsonify({"error": "Données invalides"}), 400
        if not _valid_school_code(school_code):
            return jsonify({
                "error": "Code école invalide (lettres, chiffres, - et _ uniquement)"
            }), 400

        filepath         = _school_path(school_code)
        force            = _as_bool(data.get('force', False))
        base_revision    = data.get('base_revision')
        given_password   = backup_data.get('backup_password')
        current_password = data.get('current_password')

        with _DATA_LOCK:
            # École supprimée pendant que cette sauvegarde attendait le
            # verrou : on n'écrit rien (sinon elle serait recréée).
            if not _valid_school_code(school_code):
                return jsonify({"error": "École introuvable"}), 404
            existing = None
            if os.path.exists(filepath):
                existing = _read_school_json(filepath)
                if existing is None and not force:
                    return jsonify({
                        "error": "Le fichier du serveur est illisible et aucune "
                                 "version de secours n'a été trouvée. Rien n'a "
                                 "été écrasé. Contactez l'administrateur.",
                        "code": "SERVER_FILE_UNREADABLE",
                    }), 500

            # --- 1) authentification ---
            if existing is None:
                _, entry = _find_school_entry(school_code)
                if entry is None and STRICT_AUTH:
                    return jsonify({
                        "error": "École non enregistrée sur le serveur."
                    }), 403
            else:
                stored_pw = existing.get('backup_password')
                if stored_pw:
                    ok = _pw_equal(stored_pw, given_password) or (
                        current_password and _pw_equal(stored_pw, current_password))
                    if not ok:
                        logger.warning(
                            "backup refusé (mot de passe) : école='%s'", school_code)
                        return jsonify({"error": "Mot de passe incorrect"}), 401

            # --- 2) nettoyage des doublons ---
            removed = _normalize_school_data(backup_data)
            if removed:
                logger.warning(
                    "🧹 backup : école='%s' → %d transaction(s) en double "
                    "supprimée(s) avant enregistrement.", school_code, removed,
                )

            # --- 3) révision + garde-fou ---
            server_rev = _school_revision(existing) if existing else 0
            if existing is not None and not force:
                if base_revision is not None:
                    try:
                        base_int = int(base_revision)
                    except (TypeError, ValueError):
                        base_int = -1
                    if base_int != server_rev:
                        logger.warning(
                            "backup refusé (révision) : école='%s' base=%s serveur=%s",
                            school_code, base_revision, server_rev)
                        return jsonify({
                            "error": "Le serveur contient une version plus récente "
                                     "que celle de cet ordinateur. Cliquez d'abord "
                                     "sur « Récupérer depuis le Serveur », puis "
                                     "sauvegardez à nouveau.",
                            "code": "STALE_REVISION",
                            "server_revision": server_rev,
                        }), 409
                elif REQUIRE_BASE_REVISION:
                    return jsonify({
                        "error": "Votre application doit être mise à jour "
                                 "(base_revision manquant).",
                        "code": "BASE_REVISION_REQUIRED",
                        "server_revision": server_rev,
                    }), 409

                problems = _detect_data_loss(existing, backup_data)
                if problems:
                    logger.warning(
                        "backup refusé (perte de données) : école='%s' : %s",
                        school_code, problems)
                    return jsonify({
                        "error": "Sauvegarde refusée pour protéger vos données : "
                                 + " ; ".join(problems)
                                 + ". Récupérez d'abord les données du serveur.",
                        "code": "DATA_LOSS_GUARD",
                        "server_revision": server_rev,
                    }), 409

            # --- 4) conflits d'ID entre écoles ---
            corrected_data, corrections = _resolve_id_conflicts(
                school_code, backup_data)

            new_rev = server_rev + 1
            corrected_data['_revision'] = new_rev
            corrected_data['_saved_at'] = datetime.datetime.now().isoformat()

            # ⚡ élèves dont les paiements changent (calculé AVANT l'écriture)
            modifies = _eleves_paiements_modifies(existing, corrected_data)
            # ⚡ paiements annulés : ne pourront plus être réajoutés par
            # /school/sync_student_payments
            corrected_data['_tx_supprimees'] = _maj_tx_supprimees(
                existing, corrected_data)

            # --- 5) instantané PUIS écriture atomique ---
            _snapshot_before_write(filepath)
            _save_json(filepath, corrected_data)

            # ⚡ les applications des parents rechargeront ces paiements
            # (l'envoi automatique des paiements est coupé dans l'application).
            if modifies:
                try:
                    bump_payment_versions(school_code, modifies)
                except Exception:
                    logger.exception("backup : version des paiements non "
                                     "mise à jour (non bloquant)")

            if _register_orphan_school_file(school_code, filepath):
                logger.info(
                    "🩹 backup : école='%s' réintégrée au registre.",
                    school_code,
                )

        # Résumé promoteur (hors du verrou : il envoie une notification).
        summary_saved = False
        promoter_summary = data.get('promoter_summary')
        if isinstance(promoter_summary, dict):
            try:
                _store_promoter_summary(school_code, promoter_summary)
                summary_saved = True
            except Exception:
                logger.exception("backup : résumé promoteur non enregistré")

        _, school_entry = _find_school_entry(school_code)
        return jsonify({
            "message":       "Sauvegarde réussie",
            "school_code":   school_code,
            "corrections":   corrections,
            "summary_saved": summary_saved,
            "revision":      new_rev,
            "subscription":  _compute_subscription_status(school_entry),
        }), 200
    except Exception as e:
        logger.exception("❌ Erreur lors du BACKUP")
        return jsonify({"error": str(e)}), 500


@app.route('/restore', methods=['GET'])
def restore():
    """LECTURE SEULE. Le mot de passe peut être donné dans l'en-tête
    X-Backup-Password (ou ?password=). Avec STRICT_AUTH=1 il est exigé.
    ?exists_only=1 : renvoie seulement le nom de l'école (vérification du code)."""
    school_code = (request.args.get('school_code') or '').strip()
    if not school_code:
        return jsonify({"error": "Code manquant"}), 400
    if not _valid_school_code(school_code):
        return jsonify({"error": "Code école invalide"}), 400

    filepath = _school_path(school_code)
    if not os.path.exists(filepath):
        return jsonify({"error": "Aucune sauvegarde trouvée"}), 404

    data = _read_school_json(filepath)
    if data is None:
        return jsonify({
            "error": "Fichier du serveur illisible. Contactez l'administrateur."
        }), 500

    if _as_bool(request.args.get('exists_only', '0')):
        return jsonify({
            "config": {"schoolName": (data.get('config') or {}).get('schoolName', '')}
        }), 200

    stored_pw = data.get('backup_password')
    given_pw = request.headers.get('X-Backup-Password')
    if given_pw is None:
        given_pw = request.args.get('password')
    if given_pw is not None:
        if stored_pw and not _pw_equal(stored_pw, given_pw):
            return jsonify({"error": "Mot de passe incorrect"}), 401
    elif STRICT_AUTH and stored_pw:
        return jsonify({"error": "Mot de passe requis"}), 401

    # Nettoyage EN MÉMOIRE seulement (le fichier du serveur n'est jamais
    # réécrit ici : plus de course critique avec /backup).
    removed = _normalize_school_data(data)
    if removed:
        logger.warning(
            "🧹 restore : école='%s' → %d doublon(s) ignoré(s) dans la réponse.",
            school_code, removed,
        )

    data.pop('backup_password', None)
    data.pop('_tx_supprimees', None)   # ⚡ usage interne du serveur
    _, school_entry = _find_school_entry(school_code)
    data['subscription'] = _compute_subscription_status(school_entry)
    data['revision'] = _school_revision(data)
    return jsonify(data), 200


@app.route('/admin/clean_duplicate_transactions', methods=['POST'])
def admin_clean_duplicate_transactions():
    """Répare les écoles dont les montants ont été multipliés. Body JSON :
    {"admin_password": "...", "rebuild_paid": false}
    ⚠️ rebuild_paid=true reconstruit 'paid' UNIQUEMENT depuis les
    transactions et efface les anciens paiements sans historique : à ne
    pas utiliser sans raison. Un instantané est fait avant chaque réparation."""
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401

        rebuild_paid = _as_bool(data.get('rebuild_paid', False))
        report = []
        with _DATA_LOCK:
            for fname in sorted(os.listdir(DATA_DIR)):
                if not fname.endswith('.json') or fname in SYSTEM_FILES:
                    continue
                fpath = os.path.join(DATA_DIR, fname)
                try:
                    school_data = _read_school_json(fpath)
                    if school_data is None:
                        report.append({"fichier": fname, "erreur": "illisible"})
                        continue
                    removed = _normalize_school_data(
                        school_data, rebuild_paid=rebuild_paid)
                    if removed:
                        _commit_school(fpath, school_data, snapshot_interval=0)
                    report.append({"fichier": fname, "doublons_supprimes": removed})
                except Exception as e:
                    report.append({"fichier": fname, "erreur": str(e)})

        return jsonify({"rapport": report, "total_fichiers": len(report),
                        "rebuild_paid": rebuild_paid}), 200
    except Exception as e:
        logger.exception("Erreur admin_clean_duplicate_transactions")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/list_backups', methods=['POST'])
def admin_list_backups():
    """Liste l'historique des versions d'une école (pour récupérer des
    données perdues). Body : {"admin_password", "school_code"}."""
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401
        school_code = (data.get('school_code') or '').strip()
        if not _valid_school_code(school_code):
            return jsonify({"error": "Code école invalide"}), 400
        filepath = _school_path(school_code)
        bdir = _backup_dir_for(filepath)
        items = []
        for name in reversed(_list_snapshots(filepath)):
            fpath = os.path.join(bdir, name)
            entry = {"filename": name, "size": os.path.getsize(fpath),
                     "modified": datetime.datetime.fromtimestamp(
                         os.path.getmtime(fpath)).isoformat()}
            try:
                with open(fpath, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                entry.update(_school_stats(d))
                entry["revision"] = _school_revision(d)
            except Exception:
                entry["erreur"] = "illisible"
            items.append(entry)
        current = _read_school_json(filepath) if os.path.exists(filepath) else None
        return jsonify({
            "school_code": school_code,
            "current": ({**_school_stats(current),
                         "revision": _school_revision(current)}
                        if current else None),
            "backups": items,
            "total": len(items),
        }), 200
    except Exception as e:
        logger.exception("Erreur admin_list_backups")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/restore_backup', methods=['POST'])
def admin_restore_backup():
    """Remet en place une ancienne version d'une école. La version actuelle
    est d'abord copiée dans l'historique (rien n'est perdu), et la révision
    est augmentée : les PC en retard seront obligés de récupérer d'abord.
    Body : {"admin_password", "school_code", "filename"}."""
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401
        school_code = (data.get('school_code') or '').strip()
        filename    = (data.get('filename') or '').strip()
        if not _valid_school_code(school_code):
            return jsonify({"error": "Code école invalide"}), 400
        if os.path.basename(filename) != filename or not filename.endswith('.json'):
            return jsonify({"error": "Nom de fichier invalide"}), 400

        filepath = _school_path(school_code)
        src = os.path.join(_backup_dir_for(filepath), filename)
        if not os.path.exists(src):
            return jsonify({"error": "Version introuvable"}), 404

        with _DATA_LOCK:
            with open(src, 'r', encoding='utf-8') as f:
                snapshot_data = json.load(f)
            current = _read_school_json(filepath) if os.path.exists(filepath) else None
            _snapshot_before_write(filepath)
            snapshot_data['_revision'] = _school_revision(current) + 1
            snapshot_data['_saved_at'] = datetime.datetime.now().isoformat()
            _save_json(filepath, snapshot_data)

        logger.warning("♻️ restore_backup : école='%s' version='%s' remise en place",
                       school_code, filename)
        return jsonify({"message": "Version restaurée",
                        "revision": snapshot_data['_revision'],
                        **_school_stats(snapshot_data)}), 200
    except Exception as e:
        logger.exception("Erreur admin_restore_backup")
        return jsonify({"error": str(e)}), 500


@app.route('/record_payment', methods=['POST'])
@_locked
def record_payment():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        annee       = data.get('annee')
        eleve_id    = data.get('eleve_id')
        mois        = data.get('mois')
        amount      = data.get('amount')

        if not all([school_code, annee, eleve_id, mois]) or amount is None:
            return jsonify({"error": "Données manquantes"}), 400

        filepath, saved, err = _open_school(school_code)
        if err:
            return err

        year_data = saved.get('history', {}).get(annee)
        if not year_data:
            return jsonify({"error": "Année introuvable"}), 404

        eleve = next(
            (e for e in year_data.get('eleves', [])
             if e.get('id') == eleve_id), None)
        if eleve is None:
            return jsonify({"error": "Élève introuvable"}), 404

        pending_store = _load_json(PENDING_FILE, {})
        school_key    = school_code.lower()
        pending_list  = pending_store.get(school_key, [])

        payment_id = (
            f"pay_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
            f"_{os.urandom(3).hex()}"
        )
        pending_list.append({
            "id":       payment_id,
            "eleve_id": eleve_id,
            "annee":    annee,
            "nom":      eleve.get('nom', ''),
            "postNom":  eleve.get('postNom', ''),
            "prenom":   eleve.get('prenom', ''),
            "section":  eleve.get('section', ''),
            "classe":   eleve.get('classe', ''),
            "mois":     mois,
            "amount":   amount,
            "date":     datetime.date.today().isoformat(),
        })
        pending_store[school_key] = pending_list
        _save_json(PENDING_FILE, pending_store)

        return jsonify({
            "message":    "Paiement reçu, en attente de validation",
            "pending_id": payment_id
        }), 200
    except Exception as e:
        logger.exception("Erreur record_payment")
        return jsonify({"error": str(e)}), 500


@app.route('/get_pending_payments', methods=['GET'])
def get_pending_payments():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        pending_store = _load_json(PENDING_FILE, {})
        pending_list  = pending_store.get(school_code.lower(), [])
        return jsonify({"pending_payments": pending_list}), 200
    except Exception as e:
        logger.exception("Erreur get_pending_payments")
        return jsonify({"error": str(e)}), 500


@app.route('/validate_payments', methods=['POST'])
@_locked
def validate_payments():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        payment_ids = data.get('payment_ids')

        if not school_code:
            return jsonify({"error": "Code manquant"}), 400

        school_key = school_code.lower()
        filepath, saved, err = _open_school(school_code)
        if err:
            return err
        history = saved.get('history', {})

        pending_store = _load_json(PENDING_FILE, {})
        pending_list  = pending_store.get(school_key, [])

        if payment_ids:
            to_validate = [p for p in pending_list if p.get('id') in payment_ids]
            remaining   = [p for p in pending_list if p.get('id') not in payment_ids]
        else:
            to_validate = pending_list
            remaining   = []

        validated_count = 0
        touched_ids = []
        for entry in to_validate:
            year_data = history.get(entry.get('annee'))
            if not year_data:
                continue
            eleve = next(
                (e for e in year_data.get('eleves', [])
                 if e.get('id') == entry.get('eleve_id')), None)
            if not eleve:
                continue
            eleve.setdefault('paid', {})
            eleve['paid'][entry['mois']] = (
                eleve['paid'].get(entry['mois'], 0) + entry['amount'])
            eleve.setdefault('transactions', [])
            # id stable pour éviter tout doublon côté application
            eleve['transactions'].append({
                'id':           f"SRV_{entry.get('id')}",
                'date':         entry.get('date'),
                'mois':         entry['mois'],
                'amount':       entry['amount'],
                'from_subuser': True,
                'validated':    True,
            })
            validated_count += 1
            touched_ids.append(entry.get('eleve_id'))

        if validated_count:
            # révision +1 : un PC qui n'a pas encore récupéré ces paiements
            # sera obligé de récupérer avant de pouvoir sauvegarder.
            _commit_school(filepath, saved)
            # ⚡ SYNC PAIEMENTS — le parent rechargera ses montants
            bump_payment_versions(school_code, touched_ids)

        pending_store[school_key] = remaining
        _save_json(PENDING_FILE, pending_store)

        return jsonify({
            "message":           "Paiements validés",
            "validated_count":   validated_count,
            "remaining_pending": len(remaining),
        }), 200
    except Exception as e:
        logger.exception("Erreur validate_payments")
        return jsonify({"error": str(e)}), 500


@app.route('/reject_payment', methods=['POST'])
@_locked
def reject_payment():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        payment_id  = data.get('payment_id')
        if not school_code or not payment_id:
            return jsonify({"error": "Données manquantes"}), 400

        school_key    = school_code.lower()
        pending_store = _load_json(PENDING_FILE, {})
        pending_list  = pending_store.get(school_key, [])
        pending_list  = [p for p in pending_list if p.get('id') != payment_id]
        pending_store[school_key] = pending_list
        _save_json(PENDING_FILE, pending_store)
        return jsonify({"message": "Paiement rejeté"}), 200
    except Exception as e:
        logger.exception("Erreur reject_payment")
        return jsonify({"error": str(e)}), 500


@app.route('/payment/status', methods=['GET'])
def payment_status():
    return jsonify({
        "mobile_money_available": mobile_money_available(),
        "networks_available": {
            "airtel":  bool(AIRTEL_API_KEY),
            "orange":  bool(ORANGE_API_KEY),
            "vodacom": bool(VODACOM_API_KEY),
        }
    }), 200


@app.route('/parent/find_student', methods=['GET'])
def parent_find_student():
    """Cherche un élève par son ID. ⚡ Paramètre optionnel school_code :
    si deux écoles ont le même ID d'élève, il évite de renvoyer le mauvais
    enfant. Sans lui, la réponse contient "matches_count" (nombre d'écoles
    où cet ID existe)."""
    try:
        student_id  = request.args.get('student_id', '').strip().upper()
        only_school = request.args.get('school_code', '').strip().lower()
        if not student_id:
            return jsonify({"found": False, "error": "ID manquant"}), 400

        fichiers_ecoles = [
            f for f in os.listdir(DATA_DIR)
            if f.endswith('.json') and f not in SYSTEM_FILES
        ]
        if only_school:
            fichiers_ecoles = [f for f in fichiers_ecoles
                               if f == f"{only_school}.json"]

        first_match = None
        matches_count = 0

        for fname in fichiers_ecoles:
            fpath = os.path.join(DATA_DIR, fname)
            data = _read_school_json(fpath)
            if data is None:
                continue

            school_code  = fname.replace('.json', '').upper()
            school_name  = data.get('config', {}).get('schoolName', school_code)
            current_year = data.get('currentYear', '')
            config       = data.get('config', {})

            found_here = None
            for yd in data.get('history', {}).values():
                for e in yd.get('eleves', []):
                    if e.get('id', '').upper() == student_id:
                        found_here = e
                        break
                if found_here:
                    break
            if not found_here:
                continue

            matches_count += 1
            if first_match is None:
                first_match = {
                    "found":   True,
                    "student": {
                        "id":      found_here.get('id'),
                        "nom":     found_here.get('nom', ''),
                        "postNom": found_here.get('postNom', ''),
                        "prenom":  found_here.get('prenom', ''),
                        "classe":  found_here.get('classe', ''),
                        "section": found_here.get('section', ''),
                    },
                    "school_code":  school_code,
                    "school_name":  school_name,
                    "current_year": current_year,
                    "config": {
                        "feesBySection":
                            config.get('feesBySection', {}),
                        "monthlyExceptionsBySection":
                            config.get('monthlyExceptionsBySection', {}),
                    }
                }
            if only_school:
                break

        if first_match is not None:
            first_match["matches_count"] = matches_count
            return jsonify(first_match), 200

        return jsonify({
            "found": False,
            "error": "Aucun élève trouvé avec cet ID"
        }), 404
    except Exception as e:
        logger.exception("Erreur parent_find_student")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/get_payment_history', methods=['GET'])
def parent_get_payment_history():
    try:
        student_id  = request.args.get('student_id', '').strip().upper()
        school_code = request.args.get('school_code', '').strip()
        if not student_id or not school_code:
            return jsonify({"error": "Paramètres manquants"}), 400

        filepath, data, err = _open_school(school_code)
        if err:
            return err

        config       = data.get('config', {})
        current_year = data.get('currentYear', '')
        year_data    = data.get('history', {}).get(current_year, {})

        for e in year_data.get('eleves', []):
            if e.get('id', '').upper() == student_id:
                _parent_opens["note"](school_code, student_id)
                return jsonify({
                    "paid":               e.get('paid', {}),
                    "transactions":       e.get('transactions', []),
                    "fees_by_section":    config.get('feesBySection', {}),
                    "monthly_exceptions": config.get('monthlyExceptionsBySection', {}),
                    "fees_by_classe":     config.get('feesByClasse', {}),
                    "monthly_exceptions_by_classe":
                        config.get('monthlyExceptionsByClasse', {}),
                    # ⚡ Montant requis de CHAQUE mois pour CET élève, calculé
                    # avec toutes les règles de l'école (montant personnalisé,
                    # classe, section). L'application parent affiche ces
                    # montants tels quels : mêmes chiffres que l'école.
                    "required_by_month":
                        _required_by_month_for_student(config, e),
                    # ⚡ Autres frais de l'élève (même calcul que l'école).
                    "autres_frais":
                        _autres_frais_for_student(data, e, current_year),
                    "months":             MONTHS,
                    "classe":             e.get('classe', ''),
                    "section":            e.get('section', ''),
                    "current_year":       current_year,
                    # ⚡ Élève sorti (abandon, renvoi…).
                    "sorti":              _eleve_sorti(e),
                    "sortie_motif":       e.get('sortieMotif', '')
                                          if _eleve_sorti(e) else '',
                    "sortie_dernier_mois": e.get('sortieDernierMois', '')
                                           if _eleve_sorti(e) else '',
                }), 200

        return jsonify({"error": "Élève introuvable"}), 404
    except Exception as e:
        logger.exception("Erreur parent_get_payment_history")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/preview_payment', methods=['POST'])
def parent_preview_payment():
    try:
        data        = request.get_json()
        student_id  = data.get('student_id', '').strip().upper()
        school_code = data.get('school_code', '').strip()
        start_mois  = data.get('start_mois', '')
        amount      = float(data.get('amount', 0))

        if not all([student_id, school_code, start_mois]) or amount <= 0:
            return jsonify({"error": "Données manquantes"}), 400

        filepath, saved, err = _open_school(school_code)
        if err:
            return err

        config       = saved.get('config', {})
        current_year = saved.get('currentYear', '')
        year_data    = saved.get('history', {}).get(current_year, {})

        eleve = next(
            (e for e in year_data.get('eleves', [])
             if e.get('id', '').upper() == student_id), None)
        if eleve is None:
            return jsonify({"error": "Élève introuvable"}), 404
        if _eleve_sorti(eleve):
            return jsonify({"error": _message_eleve_sorti(eleve)}), 403

        distribution = _distribute_payment(config, eleve, start_mois, amount)
        total_covered = sum(d['amount'] for d in distribution)
        remainder     = amount - total_covered

        return jsonify({
            "distribution": distribution,
            "total_covered": total_covered,
            "remainder":     max(0.0, remainder),
        }), 200
    except Exception as e:
        logger.exception("Erreur parent_preview_payment")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/submit_mobile_payment', methods=['POST'])
def parent_submit_mobile_payment():
    try:
        data = request.get_json()
        return _store_pending_mobile_payment(data)
    except Exception as e:
        logger.exception("Erreur parent_submit_mobile_payment")
        return jsonify({"error": str(e)}), 500


def _store_pending_mobile_payment(data):
    try:
        student_id    = data.get('student_id', '').strip().upper()
        school_code   = data.get('school_code', '').strip()
        network       = data.get('network', '')
        parent_name   = data.get('parent_name', 'Parent')
        month_entries = data.get('month_entries')
        start_mois    = data.get('mois')
        total_amount  = data.get('amount', 0)

        if not student_id or not school_code:
            return jsonify({"error": "Données manquantes"}), 400

        with _DATA_LOCK:
            filepath, saved, err = _open_school(school_code)
            if err:
                return err

            config       = saved.get('config', {})
            current_year = saved.get('currentYear', '')
            year_data    = saved.get('history', {}).get(current_year, {})

            eleve = next(
                (e for e in year_data.get('eleves', [])
                 if e.get('id', '').upper() == student_id), None)
            if eleve is None:
                return jsonify({"error": "Élève introuvable"}), 404
            # ⚡ Élève sorti : aucun nouveau paiement.
            if _eleve_sorti(eleve):
                return jsonify({"error": _message_eleve_sorti(eleve)}), 403

            if not month_entries:
                if not start_mois or not total_amount:
                    return jsonify({"error": "Mois et montant requis"}), 400
                month_entries = _distribute_payment(
                    config, eleve, start_mois, float(total_amount))

            if not month_entries:
                return jsonify({
                    "error": "Aucune distribution possible "
                             "(mois déjà payés ou montant nul)"
                }), 400

            mobile_store  = _load_json(MOBILE_PAYMENTS_FILE, {})
            school_key    = school_code.lower()
            mobile_list   = mobile_store.get(school_key, [])
            today         = datetime.date.today().isoformat()
            created_ids   = []

            for entry in month_entries:
                payment_id = (
                    f"mob_{datetime.datetime.now().strftime('%Y%m%d%H%M%S%f')}"
                    f"_{os.urandom(3).hex()}"
                )
                mobile_list.append({
                    "id":          payment_id,
                    "type":        "mobile_money",
                    "eleve_id":    student_id,
                    "annee":       current_year,
                    "nom":         eleve.get('nom', ''),
                    "postNom":     eleve.get('postNom', ''),
                    "prenom":      eleve.get('prenom', ''),
                    "section":     eleve.get('section', ''),
                    "classe":      eleve.get('classe', ''),
                    "mois":        entry['mois'],
                    "amount":      entry['amount'],
                    "network":     network,
                    "parent_name": parent_name,
                    "date":        today,
                    "status":      "pending",
                    "mode":        "manual",
                })
                created_ids.append(payment_id)

            mobile_store[school_key] = mobile_list
            _save_json(MOBILE_PAYMENTS_FILE, mobile_store)

            total_sent = sum(e['amount'] for e in month_entries)
            eleve_nom      = eleve.get('nom', '')
            eleve_postnom  = eleve.get('postNom', '')
            months_covered = len(month_entries)

        # notification hors du verrou
        notify_school_role(
            school_code, "promoteur",
            "Nouveau paiement Mobile Money",
            f"{eleve_nom} {eleve_postnom} — "
            f"{total_sent:.0f} FC en attente de confirmation ({network}).",
            data={"type": "mobile_payment", "school_code": school_code},
        )

        return jsonify({
            "success":       True,
            "mode":          "manual",
            "message":       "Demande envoyée. En attente de confirmation par l'école.",
            "months_covered": months_covered,
            "total_sent":    total_sent,
            "payment_ids":   created_ids,
        }), 200

    except Exception as e:
        logger.exception("Erreur _store_pending_mobile_payment")
        return jsonify({"error": str(e)}), 500


@app.route('/get_mobile_payments', methods=['GET'])
def get_mobile_payments():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        mobile_store = _load_json(MOBILE_PAYMENTS_FILE, {})
        mobile_list  = mobile_store.get(school_code.lower(), [])
        return jsonify({
            "mobile_payments": mobile_list,
            "count":           len(mobile_list)
        }), 200
    except Exception as e:
        logger.exception("Erreur get_mobile_payments")
        return jsonify({"error": str(e)}), 500


@app.route('/confirm_mobile_payments', methods=['POST'])
@_locked
def confirm_mobile_payments():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        payment_ids = data.get('payment_ids')

        if not school_code:
            return jsonify({"error": "Code manquant"}), 400

        school_key = school_code.lower()
        filepath, saved, err = _open_school(school_code)
        if err:
            return err
        history = saved.get('history', {})

        mobile_store = _load_json(MOBILE_PAYMENTS_FILE, {})
        mobile_list  = mobile_store.get(school_key, [])

        if payment_ids:
            to_confirm = [p for p in mobile_list if p.get('id') in payment_ids]
            remaining  = [p for p in mobile_list if p.get('id') not in payment_ids]
        else:
            to_confirm = mobile_list
            remaining  = []

        confirmed_count = 0
        touched_ids = []
        for entry in to_confirm:
            year_data = history.get(entry.get('annee'))
            if not year_data:
                continue
            eleve = next(
                (e for e in year_data.get('eleves', [])
                 if e.get('id', '').upper() == str(
                     entry.get('eleve_id', '')).upper()), None)
            if not eleve:
                continue
            eleve.setdefault('paid', {})
            eleve['paid'][entry['mois']] = (
                eleve['paid'].get(entry['mois'], 0) + entry['amount'])
            eleve.setdefault('transactions', [])
            # id stable pour éviter tout doublon côté application
            eleve['transactions'].append({
                'id':          f"SRV_{entry.get('id')}",
                'date':        entry.get('date'),
                'mois':        entry['mois'],
                'amount':      entry['amount'],
                'network':     entry.get('network', ''),
                'from_parent': True,
                'validated':   True,
            })
            confirmed_count += 1
            touched_ids.append(entry.get('eleve_id'))

        if confirmed_count:
            _commit_school(filepath, saved)
            # ⚡ SYNC PAIEMENTS — le parent rechargera ses montants
            bump_payment_versions(school_code, touched_ids)

        mobile_store[school_key] = remaining
        _save_json(MOBILE_PAYMENTS_FILE, mobile_store)

        return jsonify({
            "message":         "Paiements confirmés",
            "confirmed_count": confirmed_count,
            "remaining":       len(remaining),
        }), 200
    except Exception as e:
        logger.exception("Erreur confirm_mobile_payments")
        return jsonify({"error": str(e)}), 500


def _webhook_authorized():
    """Si WEBHOOK_SECRET est défini dans l'environnement, les webhooks
    doivent envoyer l'en-tête X-Webhook-Secret correspondant."""
    if not WEBHOOK_SECRET:
        return True
    return _pw_equal(WEBHOOK_SECRET, request.headers.get('X-Webhook-Secret', ''))


@app.route('/webhook/airtel', methods=['POST'])
def webhook_airtel():
    if not _webhook_authorized():
        return jsonify({"error": "Accès refusé"}), 401
    data = request.get_json()
    if data.get('status') != 'SUCCESS':
        return jsonify({"ok": True}), 200
    ref   = data.get('transaction', {}).get('id', '')
    parts = ref.replace('EDU_', '').split('_')
    if len(parts) >= 2:
        _auto_confirm_payment(
            parts[0], parts[1],
            float(data.get('transaction', {}).get('amount', 0)),
            'airtel',
            ref,
        )
    return jsonify({"ok": True}), 200


@app.route('/webhook/orange', methods=['POST'])
def webhook_orange():
    return jsonify({"ok": True}), 200


@app.route('/webhook/vodacom', methods=['POST'])
def webhook_vodacom():
    return jsonify({"ok": True}), 200


def _auto_confirm_payment(eleve_id, mois, amount, network, tx_ref=''):
    with _DATA_LOCK:
        for fname in os.listdir(DATA_DIR):
            if not fname.endswith('.json') or fname in SYSTEM_FILES:
                continue
            fpath = os.path.join(DATA_DIR, fname)
            saved = _read_school_json(fpath)
            if saved is None:
                continue

            current_year = saved.get('currentYear', '')
            year_data    = saved.get('history', {}).get(current_year, {})

            for e in year_data.get('eleves', []):
                if e.get('id', '').upper() != eleve_id.upper():
                    continue

                # id stable + protection contre un webhook rejoué
                tx_id = (f"SRV_AUTO_{tx_ref}" if tx_ref
                         else f"SRV_AUTO_{os.urandom(6).hex()}")
                e.setdefault('transactions', [])
                if any(t.get('id') == tx_id for t in e['transactions']):
                    return

                e.setdefault('paid', {})
                e['paid'][mois] = e['paid'].get(mois, 0) + amount
                e['transactions'].append({
                    'id':          tx_id,
                    'date':        datetime.date.today().isoformat(),
                    'mois':        mois,
                    'amount':      amount,
                    'network':     network,
                    'from_parent': True,
                    'validated':   True,
                    'auto':        True,
                })
                _commit_school(fpath, saved)
                # ⚡ SYNC PAIEMENTS — le parent rechargera ses montants
                bump_payment_versions(fname[:-5], [e.get('id')])
                return


@app.route('/verify_password', methods=['POST'])
def verify_password():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        password    = data.get('password')
        if not school_code or not password:
            return jsonify({"error": "Données manquantes"}), 400
        if _valid_school_code(school_code) and \
                _device_auth["is_locked"](school_code):
            return jsonify({
                "error": "Trop d'essais. Réessayez dans 15 minutes."
            }), 429
        filepath = _school_path(school_code)
        if os.path.exists(filepath):
            saved_data = _read_school_json(filepath)
            if saved_data is None:
                return jsonify({"error": "Fichier du serveur illisible"}), 500
            stored = saved_data.get('backup_password')
            if stored is not None and _pw_equal(stored, password):
                _, school_entry = _find_school_entry(school_code)
                subscription = _compute_subscription_status(school_entry)
                return jsonify({
                    "valid":        True,
                    "subscription": subscription,
                    "access_cut":   _access_cut["is_cut"](school_code),
                    "school_name": saved_data.get('config', {}).get('schoolName', school_code),
                }), 200
            _device_auth["note_failure"](school_code)
            return jsonify({
                "valid": False, "error": "Mot de passe incorrect"
            }), 401
        return jsonify({"error": "Aucune sauvegarde trouvée"}), 404
    except Exception as e:
        logger.exception("Erreur verify_password")
        return jsonify({"error": str(e)}), 500


@app.route('/school/check_subscription', methods=['GET'])
def check_subscription():
    try:
        school_code = request.args.get('school_code', '').strip()
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        _, school = _find_school_entry(school_code)
        if not school:
            return jsonify({"error": "École introuvable"}), 404
        status = _compute_subscription_status(school)
        status["access_cut"] = _access_cut["is_cut"](school_code)
        return jsonify(status), 200
    except Exception as e:
        logger.exception("Erreur check_subscription")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/generate_reconnection_key', methods=['POST'])
@_locked
def generate_reconnection_key():
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Mot de passe admin incorrect"}), 401

        school_code = (data.get('school_code') or '').strip()
        if not school_code:
            return jsonify({"error": "Code école manquant"}), 400

        real_code, school = _find_school_entry(school_code)
        if not school:
            return jsonify({"error": "École introuvable"}), 404

        key = _generate_reconnection_key_str()
        keys_store      = _load_json(SUBSCRIPTION_KEYS_FILE, {})
        while key in keys_store:
            key = _generate_reconnection_key_str()

        keys_store[key] = {
            "school_code": real_code,
            "school_name": school.get('school_name'),
            "created_at":  datetime.datetime.now().isoformat(),
            "used":        False,
            "used_at":     None,
        }
        _save_json(SUBSCRIPTION_KEYS_FILE, keys_store)

        return jsonify({
            "key":         key,
            "school_code": real_code,
            "school_name": school.get('school_name'),
        }), 200
    except Exception as e:
        logger.exception("Erreur generate_reconnection_key")
        return jsonify({"error": str(e)}), 500


@app.route('/school/redeem_reconnection_key', methods=['POST'])
@_locked
def redeem_reconnection_key():
    try:
        data        = request.get_json()
        school_code = (data.get('school_code') or '').strip()
        key         = (data.get('key') or '').strip().upper()

        if not school_code or not key:
            return jsonify({"error": "Données manquantes"}), 400

        real_code, school = _find_school_entry(school_code)
        if not school:
            return jsonify({"error": "École introuvable"}), 404

        keys_store = _load_json(SUBSCRIPTION_KEYS_FILE, {})
        key_info   = keys_store.get(key)

        if not key_info:
            return jsonify({"error": "Clé de reconnexion invalide"}), 404

        if key_info.get('used'):
            return jsonify({"error": "Cette clé a déjà été utilisée"}), 400

        if key_info.get('school_code', '').upper() != real_code.upper():
            return jsonify({
                "error": "Cette clé ne correspond pas à cette école"
            }), 400

        schools = _load_json(SCHOOLS_FILE, {})
        _start_new_subscription_period(schools[real_code])
        _save_json(SCHOOLS_FILE, schools)

        key_info['used']    = True
        key_info['used_at'] = datetime.datetime.now().isoformat()
        keys_store[key]     = key_info
        _save_json(SUBSCRIPTION_KEYS_FILE, keys_store)

        return jsonify({
            "message":    "Abonnement réactivé avec succès",
            "expires_at": schools[real_code].get('subscription_expires_at'),
        }), 200
    except Exception as e:
        logger.exception("Erreur redeem_reconnection_key")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/list_reconnection_keys', methods=['POST'])
def list_reconnection_keys():
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401
        school_code = (data.get('school_code') or '').strip()
        keys_store  = _load_json(SUBSCRIPTION_KEYS_FILE, {})
        result = [
            {"key": k, **v}
            for k, v in keys_store.items()
            if not school_code or v.get('school_code', '').upper() == school_code.upper()
        ]
        result.sort(key=lambda x: x.get('created_at', ''), reverse=True)
        return jsonify({"keys": result, "total": len(result)}), 200
    except Exception as e:
        logger.exception("Erreur list_reconnection_keys")
        return jsonify({"error": str(e)}), 500


def _key_sections(info):
    if info.get('sections'):
        return list(info['sections'])
    single = info.get('section')
    return [single] if single else []


def _slug(value, max_len=12):
    cleaned = re.sub(r'[^A-Za-z0-9]', '', value or '')
    return cleaned.upper()[:max_len] if cleaned else "ALL"


def _sections_slug(sections):
    if not sections:
        return "ALL"
    parts = [s.upper()[:3] for s in sections if s]
    joined = '+'.join(parts)
    return joined[:24] if joined else "ALL"


@app.route('/generate_key', methods=['POST'])
@_locked
def generate_key():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')

        sections_raw = data.get('sections')
        if sections_raw is None:
            single_section = data.get('section')
            sections_raw = [single_section] if single_section else []
        sections = [s.strip() for s in sections_raw if s and s.strip()]
        seen = set()
        sections = [s for s in sections if not (s in seen or seen.add(s))]

        key_type = (data.get('type') or 'PAY').strip().upper()

        classe = (data.get('classe') or '').strip()
        if len(sections) != 1:
            classe = ''

        if not school_code or not sections:
            return jsonify({
                "error": "École et au moins une section sont requis"
            }), 400

        if key_type not in KEY_TYPES:
            return jsonify({
                "error": f"Type de clé invalide. Valeurs possibles : "
                         f"{', '.join(sorted(KEY_TYPES))}"
            }), 400

        try:
            duration_value = int(data.get('duration_value', 30))
        except (TypeError, ValueError):
            duration_value = 30
        if duration_value < 1:
            duration_value = 1
        duration_unit = (data.get('duration_unit') or 'days').strip().lower()
        if duration_unit != 'minutes':
            duration_unit = 'days'

        key = (
            f"{school_code.upper()}*{key_type}*{_sections_slug(sections)}"
            f"*{_slug(classe)}*{os.urandom(4).hex()}"
        )
        keys      = _load_json(KEYS_FILE, {})
        keys[key] = {
            "school_code": school_code,
            "sections":    sections,
            "section":     sections[0],
            "type":        key_type,
            "classe":      classe if classe else None,
            "durationValue": duration_value,
            "durationUnit":  duration_unit,
        }
        _save_json(KEYS_FILE, keys)
        return jsonify({
            "key":      key,
            "sections": sections,
            "section":  sections[0],
            "type":     key_type,
            "classe":   classe or None,
            "duration_value": duration_value,
            "duration_unit":  duration_unit,
        }), 200
    except Exception as e:
        logger.exception("Erreur generate_key")
        return jsonify({"error": str(e)}), 500


@app.route('/verify_key', methods=['POST'])
def verify_key():
    try:
        data = request.get_json()
        key  = data.get('key')
        if not key:
            return jsonify({"valid": False, "error": "Clé manquante"}), 400
        keys = _load_json(KEYS_FILE, {})
        info = keys.get(key)
        if not info:
            return jsonify({"valid": False, "error": "Clé invalide"}), 404
        school_code  = info["school_code"]
        sections     = _key_sections(info)
        filepath     = _school_path(school_code)
        school_name  = school_code
        current_year = None
        if os.path.exists(filepath):
            saved = _read_school_json(filepath) or {}
            school_name  = saved.get('config', {}).get('schoolName', school_code)
            current_year = saved.get('currentYear')

        duration_value = info.get('durationValue', 30)
        duration_unit  = info.get('durationUnit', 'days')

        return jsonify({
            "valid":        True,
            "school_code":  school_code,
            "sections":     sections,
            "section":      sections[0] if sections else None,
            "type":         info.get("type", "PAY"),
            "classe":       info.get("classe") if len(sections) == 1 else None,
            "school_name":  school_name,
            "current_year": current_year,
            "duration_value": duration_value,
            "duration_unit":  duration_unit,
        }), 200
    except Exception as e:
        logger.exception("Erreur verify_key")
        return jsonify({"error": str(e)}), 500


@app.route('/revoke_key', methods=['POST'])
@_locked
def revoke_key():
    try:
        data = request.get_json()
        key  = data.get('key')
        if not key:
            return jsonify({"error": "Clé manquante"}), 400
        keys = _load_json(KEYS_FILE, {})
        if key in keys:
            del keys[key]
            _save_json(KEYS_FILE, keys)
        return jsonify({"message": "Clé révoquée"}), 200
    except Exception as e:
        logger.exception("Erreur revoke_key")
        return jsonify({"error": str(e)}), 500


@app.route('/list_keys', methods=['GET'])
def list_keys():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        keys   = _load_json(KEYS_FILE, {})
        result = [
            {
                "key":      k,
                "type":     v.get("type", "PAY"),
                "sections": _key_sections(v),
                "classe":   v.get("classe"),
                "durationValue": v.get("durationValue", 30),
                "durationUnit":  v.get("durationUnit", "days"),
            }
            for k, v in keys.items()
            if v.get("school_code") == school_code
        ]
        return jsonify({"keys": result, "total": len(result)}), 200
    except Exception as e:
        logger.exception("Erreur list_keys")
        return jsonify({"error": str(e)}), 500


def _generate_student_id_for_school(school_code, nom, year, school_name,
                                    proposed_id=None, avoid_ids=None):
    """Génère un ID élève unique. ⚡ avoid_ids = ID déjà utilisés ailleurs
    (autres écoles + élèves déjà présents dans le fichier de cette école) :
    le serveur ne propose plus un ID qui existe déjà."""
    ids_store = _load_json(IDS_FILE, {})
    used_ids  = set(ids_store.get(school_code.lower(), []))
    blocked   = used_ids | set(avoid_ids or ())

    if proposed_id and proposed_id not in blocked:
        candidate = proposed_id
    else:
        year_short    = year[-2:] if year and len(year) >= 2 else "26"
        alnum_school  = re.sub(r'[^A-Za-z0-9]', '', school_name or '')
        school_letter = alnum_school[0].upper() if alnum_school else "B"
        name_prefix   = nom.strip()[:2].upper() if nom.strip() else "XX"
        base_id       = f"{name_prefix}{year_short}{school_letter}"
        counter       = 1
        candidate     = f"{base_id}{counter}"
        while candidate in blocked:
            counter  += 1
            candidate = f"{base_id}{counter}"

    used_ids.add(candidate)
    ids_store[school_code.lower()] = list(used_ids)
    _save_json(IDS_FILE, ids_store)
    return candidate


@app.route('/generate_student_id', methods=['POST'])
@_locked
def generate_student_id():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        nom         = data.get('nom', '')
        year        = data.get('year', '2025-2026')
        proposed_id = data.get('proposed_id')
        school_name = data.get('school_name', '')

        if not school_code or not nom:
            return jsonify({"error": "Données manquantes"}), 400

        avoid = _get_all_ids_except(school_code)
        fp = _school_path(school_code)
        if os.path.exists(fp):
            avoid |= _collect_ids(_read_school_json(fp))

        candidate = _generate_student_id_for_school(
            school_code, nom, year, school_name, proposed_id, avoid_ids=avoid)
        return jsonify({"id": candidate}), 200
    except Exception as e:
        logger.exception("Erreur generate_student_id")
        return jsonify({"error": str(e)}), 500


@app.route('/school/submit_registration', methods=['POST'])
@_locked
def submit_registration():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        annee       = data.get('annee')
        section     = (data.get('section') or '').strip()
        classe      = (data.get('classe') or '').strip()
        nom         = (data.get('nom') or '').strip()
        post_nom    = (data.get('postNom') or '').strip()
        prenom      = (data.get('prenom') or '').strip()
        pere_nom    = (data.get('pereNom') or '').strip()
        mere_nom    = (data.get('mereNom') or '').strip()
        adresse     = (data.get('adresse') or '').strip()
        naissance   = (data.get('dateNaissance') or '').strip()
        submitted_by = (data.get('submitted_by') or 'Agent inscriptions').strip()

        if not all([school_code, annee, section, classe, nom]):
            return jsonify({
                "error": "École, année, section, classe et nom sont obligatoires"
            }), 400

        filepath = _school_path(school_code)
        if not os.path.exists(filepath):
            return jsonify({"error": "École introuvable"}), 404

        registration_id = (
            f"reg_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
            f"_{os.urandom(3).hex()}"
        )

        pending_store = _load_json(PENDING_REGISTRATIONS_FILE, {})
        school_key    = school_code.lower()
        pending_list  = pending_store.get(school_key, [])
        pending_list.append({
            "id":            registration_id,
            "annee":         annee,
            "section":       section,
            "classe":        classe,
            "nom":           nom,
            "postNom":       post_nom,
            "prenom":        prenom,
            "pereNom":       pere_nom,
            "mereNom":       mere_nom,
            "adresse":       adresse,
            "dateNaissance": naissance,
            "submitted_by":  submitted_by,
            "date":          datetime.date.today().isoformat(),
        })
        pending_store[school_key] = pending_list
        _save_json(PENDING_REGISTRATIONS_FILE, pending_store)

        return jsonify({
            "message":         "Inscription reçue, en attente de validation",
            "registration_id": registration_id,
        }), 200
    except Exception as e:
        logger.exception("Erreur submit_registration")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_pending_registrations', methods=['GET'])
def get_pending_registrations():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        pending_store = _load_json(PENDING_REGISTRATIONS_FILE, {})
        pending_list  = pending_store.get(school_code.lower(), [])
        return jsonify({"pending_registrations": pending_list}), 200
    except Exception as e:
        logger.exception("Erreur get_pending_registrations")
        return jsonify({"error": str(e)}), 500


@app.route('/school/validate_registrations', methods=['POST'])
@_locked
def validate_registrations():
    try:
        data            = request.get_json()
        school_code     = data.get('school_code')
        registration_ids = data.get('registration_ids')

        if not school_code:
            return jsonify({"error": "Code manquant"}), 400

        school_key = school_code.lower()
        filepath, saved, err = _open_school(school_code)
        if err:
            return err

        school_name = saved.get('config', {}).get('schoolName', school_code)

        pending_store = _load_json(PENDING_REGISTRATIONS_FILE, {})
        pending_list  = pending_store.get(school_key, [])

        if registration_ids:
            to_validate = [p for p in pending_list if p.get('id') in registration_ids]
            remaining   = [p for p in pending_list if p.get('id') not in registration_ids]
        else:
            to_validate = pending_list
            remaining   = []

        # ⚡ ID déjà pris par d'autres écoles OU déjà présents dans cette école
        avoid = _get_all_ids_except(school_code) | _collect_ids(saved)

        created_students = []
        for entry in to_validate:
            annee = entry.get('annee')
            saved.setdefault('history', {}).setdefault(annee, {}).setdefault('eleves', [])
            year_data = saved['history'][annee]

            new_id = _generate_student_id_for_school(
                school_code, entry.get('nom', ''), annee, school_name,
                avoid_ids=avoid)
            avoid.add(new_id)

            year_data['eleves'].append({
                "id":            new_id,
                "nom":           entry.get('nom', ''),
                "postNom":       entry.get('postNom', ''),
                "prenom":        entry.get('prenom', ''),
                "classe":        entry.get('classe', ''),
                "section":       entry.get('section', ''),
                "paid":          {},
                "transactions":  [],
                "pereNom":       entry.get('pereNom', ''),
                "mereNom":       entry.get('mereNom', ''),
                "adresse":       entry.get('adresse', ''),
                "dateNaissance": entry.get('dateNaissance', ''),
                "customFields":  {},
            })
            created_students.append({"registration_id": entry.get('id'), "new_id": new_id})

        if created_students:
            _commit_school(filepath, saved)

        pending_store[school_key] = remaining
        _save_json(PENDING_REGISTRATIONS_FILE, pending_store)

        return jsonify({
            "message":          "Inscriptions validées",
            "created_students": created_students,
            "remaining":        len(remaining),
        }), 200
    except Exception as e:
        logger.exception("Erreur validate_registrations")
        return jsonify({"error": str(e)}), 500


@app.route('/school/reject_registration', methods=['POST'])
@_locked
def reject_registration():
    try:
        data            = request.get_json()
        school_code     = data.get('school_code')
        registration_id = data.get('registration_id')
        if not school_code or not registration_id:
            return jsonify({"error": "Données manquantes"}), 400

        school_key    = school_code.lower()
        pending_store = _load_json(PENDING_REGISTRATIONS_FILE, {})
        pending_list  = pending_store.get(school_key, [])
        pending_list  = [p for p in pending_list if p.get('id') != registration_id]
        pending_store[school_key] = pending_list
        _save_json(PENDING_REGISTRATIONS_FILE, pending_store)
        return jsonify({"message": "Inscription rejetée"}), 200
    except Exception as e:
        logger.exception("Erreur reject_registration")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_autres_frais', methods=['GET'])
def get_autres_frais():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        filepath, saved, err = _open_school(school_code)
        if err:
            return err
        return jsonify({
            "autres_frais": saved.get('autresFrais', []),
        }), 200
    except Exception as e:
        logger.exception("Erreur get_autres_frais")
        return jsonify({"error": str(e)}), 500


@app.route('/school/submit_autre_frais_payment', methods=['POST'])
@_locked
def submit_autre_frais_payment():
    try:
        data            = request.get_json()
        school_code     = data.get('school_code')
        annee           = data.get('annee')
        eleve_id        = data.get('eleve_id')
        autre_frais_id  = data.get('autre_frais_id')
        montant         = data.get('montant')
        enregistre_par  = (data.get('enregistre_par') or 'Agent').strip()

        if not all([school_code, annee, eleve_id, autre_frais_id]) or montant is None:
            return jsonify({"error": "Données manquantes"}), 400

        filepath, saved, err = _open_school(school_code)
        if err:
            return err

        frais = next(
            (f for f in saved.get('autresFrais', [])
             if f.get('id') == autre_frais_id), None)
        if frais is None:
            return jsonify({"error": "Frais introuvable"}), 404

        year_data = saved.get('history', {}).get(annee, {})
        eleve = next(
            (e for e in year_data.get('eleves', [])
             if e.get('id') == eleve_id), None)
        if eleve is None:
            return jsonify({"error": "Élève introuvable"}), 404
        # ⚡ Élève sorti : aucun nouveau paiement.
        if _eleve_sorti(eleve):
            return jsonify({"error": _message_eleve_sorti(eleve)}), 403

        payment_id = (
            f"afr_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
            f"_{os.urandom(3).hex()}"
        )

        pending_store = _load_json(PENDING_AUTRES_FRAIS_FILE, {})
        school_key    = school_code.lower()
        pending_list  = pending_store.get(school_key, [])
        pending_list.append({
            "id":             payment_id,
            "annee":          annee,
            "eleve_id":       eleve_id,
            "nom":            eleve.get('nom', ''),
            "postNom":        eleve.get('postNom', ''),
            "prenom":         eleve.get('prenom', ''),
            "autreFraisId":   autre_frais_id,
            "autreFraisNom":  frais.get('nom', ''),
            "montant":        montant,
            "enregistrePar":  enregistre_par,
            "date":           datetime.datetime.now().isoformat(),
        })
        pending_store[school_key] = pending_list
        _save_json(PENDING_AUTRES_FRAIS_FILE, pending_store)

        return jsonify({
            "message":    "Paiement reçu, en attente de validation",
            "pending_id": payment_id,
        }), 200
    except Exception as e:
        logger.exception("Erreur submit_autre_frais_payment")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_pending_autres_frais', methods=['GET'])
def get_pending_autres_frais():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        pending_store = _load_json(PENDING_AUTRES_FRAIS_FILE, {})
        pending_list  = pending_store.get(school_code.lower(), [])
        return jsonify({"pending_autres_frais": pending_list}), 200
    except Exception as e:
        logger.exception("Erreur get_pending_autres_frais")
        return jsonify({"error": str(e)}), 500


@app.route('/school/validate_autres_frais_payments', methods=['POST'])
@_locked
def validate_autres_frais_payments():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        payment_ids = data.get('payment_ids')

        if not school_code:
            return jsonify({"error": "Code manquant"}), 400

        school_key = school_code.lower()
        filepath, saved, err = _open_school(school_code)
        if err:
            return err
        saved.setdefault('autresFraisPaiementsByYear', {})

        pending_store = _load_json(PENDING_AUTRES_FRAIS_FILE, {})
        pending_list  = pending_store.get(school_key, [])

        if payment_ids:
            to_validate = [p for p in pending_list if p.get('id') in payment_ids]
            remaining   = [p for p in pending_list if p.get('id') not in payment_ids]
        else:
            to_validate = pending_list
            remaining   = []

        validated_count = 0
        for entry in to_validate:
            annee = entry.get('annee')
            saved['autresFraisPaiementsByYear'].setdefault(annee, [])
            # on évite d'ajouter deux fois le même paiement (même id)
            if any(p.get('id') == entry.get('id')
                   for p in saved['autresFraisPaiementsByYear'][annee]):
                continue
            saved['autresFraisPaiementsByYear'][annee].append({
                "id":            entry.get('id'),
                "autreFraisId":  entry.get('autreFraisId'),
                "autreFraisNom": entry.get('autreFraisNom'),
                "eleveId":       entry.get('eleve_id'),
                "montant":       entry.get('montant'),
                "date":          entry.get('date'),
                "enregistrePar": entry.get('enregistrePar', 'Agent'),
            })
            validated_count += 1

        if validated_count:
            _commit_school(filepath, saved)
            # ⚡ les applications des parents rechargeront ces élèves
            try:
                bump_payment_versions(school_code, list({
                    str(e.get('eleve_id')) for e in to_validate
                    if e.get('eleve_id')}))
            except Exception:
                logger.exception("autres frais : version des paiements non "
                                 "mise à jour (non bloquant)")

        pending_store[school_key] = remaining
        _save_json(PENDING_AUTRES_FRAIS_FILE, pending_store)

        return jsonify({
            "message":           "Paiements validés",
            "validated_count":   validated_count,
            "remaining_pending": len(remaining),
        }), 200
    except Exception as e:
        logger.exception("Erreur validate_autres_frais_payments")
        return jsonify({"error": str(e)}), 500


@app.route('/school/reject_autre_frais_payment', methods=['POST'])
@_locked
def reject_autre_frais_payment():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        payment_id  = data.get('payment_id')
        if not school_code or not payment_id:
            return jsonify({"error": "Données manquantes"}), 400

        school_key    = school_code.lower()
        pending_store = _load_json(PENDING_AUTRES_FRAIS_FILE, {})
        pending_list  = pending_store.get(school_key, [])
        pending_list  = [p for p in pending_list if p.get('id') != payment_id]
        pending_store[school_key] = pending_list
        _save_json(PENDING_AUTRES_FRAIS_FILE, pending_store)
        return jsonify({"message": "Paiement rejeté"}), 200
    except Exception as e:
        logger.exception("Erreur reject_autre_frais_payment")
        return jsonify({"error": str(e)}), 500


# ====================================================================
# MESSAGERIE ÉCOLE ⇄ PARENTS — une conversation par élève (façon
# WhatsApp). Chaque message a un `seq` croissant (par école) qui sert
# de curseur de synchronisation fiable : l'application demande
# « donne-moi tout ce qui a un seq > X » et ne rate ni ne duplique rien.
#
#   sender = 'school' → message envoyé PAR l'école au parent
#   sender = 'parent' → message envoyé PAR le parent à l'école
#   read   = le DESTINATAIRE a lu le message
#            (école→parent : le parent l'a lu ; parent→école : l'école l'a lu)
#   read_at       = moment de la lecture
#   delivered_at  = moment où le téléphone du parent a téléchargé le message
#   urgent        = message URGENT : rappels vibrants automatiques tant
#                   que le parent ne l'a pas lu
#   batch_id      = identifiant d'un envoi groupé (un communiqué envoyé à
#                   30 élèves = 30 messages, 1 seul batch_id)
# Les anciens messages (sans 'sender'/'seq') restent valides : ils sont
# considérés comme venant de l'école et reçoivent un seq au démarrage.
# ====================================================================

MAX_MESSAGE_LENGTH      = 2000
MAX_TITLE_LENGTH        = 80
MAX_MESSAGE_REQUEST_BYTES = 256 * 1024
MESSAGE_PURGE_DEFAULT_MAX_CHARS = 10000
MESSAGE_PURGE_MAX_TITLE_CHARS   = 1000
MESSAGE_PURGE_MARKER    = "[[MESSAGE_TROP_LONG_SUPPRIME]]"
STREAM_SHRINK_THRESHOLD_BYTES = 30 * 1024 * 1024
PARENT_RATE_LIMIT       = 20          # messages max / minute / élève
# Canaux Android des parents (« _ntii » : son ntii ; Android ne permet pas de
# changer le son d'un canal existant). Doivent être IDENTIQUES à
# kMessagesChannelId / kUrgentChannelId dans notification_service.dart.
PARENT_PUSH_CHANNEL_ID  = "edupay_parent_messages_ntii"
PARENT_URGENT_PUSH_CHANNEL_ID = "edupay_parent_urgent_ntii"
# Son des notifications des parents (messages normaux et urgents, PAS les
# appels). iOS : fichier ios/Runner/ntii.caf de l'app (si une ancienne
# version de l'app ne l'a pas, l'iPhone joue le son par défaut).
# Android : res/raw/ntii (le son réel est celui du canal, Android 8+).
PARENT_PUSH_SOUND_IOS     = "ntii.caf"
PARENT_PUSH_SOUND_ANDROID = "ntii"
MAX_CHILDREN_PER_DEVICE = 30

# Rappels d'un message urgent non lu : délais (en minutes) entre l'envoi
# et chaque rappel. Après le dernier, le robot s'arrête.
#   envoi → +2 min → +5 min → +10 min → +15 min → +30 min → +60 min
URGENT_REMINDER_DELAYS_MIN = [2, 5, 10, 15, 30, 60]
URGENT_WORKER_INTERVAL_SEC = 30       # fréquence de vérification du robot

_SIZE_LIMITED_POST_PATHS = {
    '/school/send_convocation',
    '/school/send_announcement',
    '/school/record_absences',
    '/school/reply_message',
    '/parent/send_message',
}


@app.before_request
def _guard_message_payload_size():
    if request.method != 'POST' or request.path not in _SIZE_LIMITED_POST_PATHS:
        return None
    length = request.content_length
    if length is not None and length > MAX_MESSAGE_REQUEST_BYTES:
        logger.warning(
            "Message refusé (requête trop grosse) : %s %d octets",
            request.path, length)
        return jsonify({
            "error": f"Message trop long. Maximum {MAX_MESSAGE_LENGTH} "
                     f"caractères.",
            "code": "MESSAGE_TOO_LARGE",
        }), 413
    return None


def _check_message_limits(text, title=None):
    if len(text or '') > MAX_MESSAGE_LENGTH:
        return jsonify({
            "error": f"Message trop long : {len(text)} caractères "
                     f"(maximum {MAX_MESSAGE_LENGTH}).",
            "code": "MESSAGE_TOO_LONG",
        }), 413
    if title is not None and len(title) > MAX_TITLE_LENGTH:
        return jsonify({
            "error": f"Titre trop long : {len(title)} caractères "
                     f"(maximum {MAX_TITLE_LENGTH}).",
            "code": "TITLE_TOO_LONG",
        }), 413
    return None


def _utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_iso(s):
    """Date ISO → datetime avec fuseau (UTC si absent). None si illisible."""
    if not s:
        return None
    try:
        d = datetime.datetime.fromisoformat(str(s))
    except Exception:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d


def _as_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ('1', 'true', 'yes', 'oui')


def _sender_of(m):
    return m.get('sender') or 'school'


def _preview(text, n=140):
    text = (text or '').strip().replace('\n', ' ')
    return text if len(text) <= n else text[:n - 1].rstrip() + '…'


def _run_async(fn, *args, **kwargs):
    """Lance un travail en arrière-plan (envoi push) pour que la réponse
    HTTP reste instantanée."""
    def _runner():
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception("Tâche d'arrière-plan : échec (non bloquant)")
    threading.Thread(target=_runner, daemon=True).start()


def _shrink_huge_message_lines(path, max_chars):
    tmp = f"{path}.shrink.{os.getpid()}"
    replaced = 0
    line_re = re.compile(r'^(\s*)"(message|title)":\s*"')
    try:
        with open(path, 'r', encoding='utf-8') as src, \
                open(tmp, 'w', encoding='utf-8') as dst:
            for line in src:
                if len(line) > max_chars + 64:
                    m = line_re.match(line)
                    if m:
                        comma = ',' if line.rstrip().endswith(',') else ''
                        dst.write(
                            f'{m.group(1)}"{m.group(2)}": '
                            f'"{MESSAGE_PURGE_MARKER}"{comma}\n')
                        replaced += 1
                        continue
                dst.write(line)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise
    return replaced


def _is_oversized_message(m, limit):
    text  = str(m.get('message') or '')
    title = str(m.get('title') or '')
    return (text == MESSAGE_PURGE_MARKER
            or title == MESSAGE_PURGE_MARKER
            or len(text) > limit
            or len(title) > MESSAGE_PURGE_MAX_TITLE_CHARS)


def _purge_oversized_messages(max_chars=None):
    limit = int(max_chars or MESSAGE_PURGE_DEFAULT_MAX_CHARS)
    limit = max(limit, MAX_MESSAGE_LENGTH)
    report = {
        "limit":        limit,
        "removed":      0,
        "schools":      {},
        "size_before":  0,
        "size_after":   0,
        "lines_shrunk": 0,
    }
    with _messages_lock():
        if not os.path.exists(MESSAGES_FILE):
            return report
        report["size_before"] = os.path.getsize(MESSAGES_FILE)
        if report["size_before"] > STREAM_SHRINK_THRESHOLD_BYTES:
            report["lines_shrunk"] = _shrink_huge_message_lines(
                MESSAGES_FILE, limit)

        store  = _load_json(MESSAGES_FILE, {})
        floors = _load_json(MESSAGES_SEQ_FLOOR_FILE, {})
        changed = False
        for school_key, lst in list(store.items()):
            keep, dropped = [], []
            for m in lst:
                if _is_oversized_message(m, limit):
                    dropped.append(m)
                else:
                    keep.append(m)
            if not dropped:
                continue
            top_dropped = max((m.get('seq') or 0 for m in dropped), default=0)
            floors[school_key] = max(floors.get(school_key, 0), top_dropped)
            store[school_key] = keep
            report["schools"][school_key] = len(dropped)
            report["removed"] += len(dropped)
            changed = True

        if changed:
            _save_json_atomic(MESSAGES_SEQ_FLOOR_FILE, floors)
            _save_json_atomic(MESSAGES_FILE, store)
        report["size_after"] = os.path.getsize(MESSAGES_FILE)
    if report["removed"]:
        logger.warning(
            "🧹 Messages trop longs supprimés : %d (%s) — fichier %d → %d octets",
            report["removed"], report["schools"],
            report["size_before"], report["size_after"])
    return report


def _migrate_messages_store():
    """Donne un `seq` aux anciens messages (une seule fois)."""
    try:
        with _messages_lock():
            store = _load_json(MESSAGES_FILE, {})
            changed = False
            for _key, lst in store.items():
                missing = [m for m in lst if not m.get('seq')]
                if not missing:
                    continue
                top = max((m.get('seq') or 0 for m in lst), default=0)
                missing.sort(key=lambda m: m.get('created_at', ''))
                for m in missing:
                    top += 1
                    m['seq'] = top
                changed = True
            if changed:
                _save_json_atomic(MESSAGES_FILE, store)
                logger.info("📨 Migration messages : seq ajoutés aux anciens messages.")
    except Exception:
        logger.exception("Migration messages : échec (non bloquant)")


# ⚡ CACHES EN LECTURE SEULE (messagerie rapide)
# --------------------------------------------------------------------
# Chaque envoi / chaque actualisation relisait ENTIÈREMENT le fichier des
# messages et le fichier de l'école (plusieurs Mo) : plus il y avait de
# messages, plus l'envoi d'un parent était lent (délais, envois qui
# expiraient côté téléphone). Les lectures sans modification utilisent
# maintenant une copie en mémoire, rechargée dès que le fichier change
# (date + taille). Les écritures relisent toujours le fichier sous verrou.
# --------------------------------------------------------------------
_read_cache_lock = threading.Lock()
_messages_read_cache = {"sig": None, "data": {}}
_students_map_cache = {}


def _file_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _read_messages_store():
    """Copie en mémoire du fichier des messages, POUR LECTURE SEULEMENT
    (ne jamais modifier l'objet retourné)."""
    sig = _file_sig(MESSAGES_FILE)
    if sig is None:
        return {}
    with _read_cache_lock:
        if _messages_read_cache["sig"] == sig:
            return _messages_read_cache["data"]
    data = _load_json(MESSAGES_FILE, {})
    with _read_cache_lock:
        _messages_read_cache["sig"] = sig
        _messages_read_cache["data"] = data
    return data


def _school_students_map(school_code):
    """{ID_ELEVE_MAJ: {nom, postNom, prenom, classe, section}} pour l'école
    (copie en mémoire tant que le fichier de l'école ne change pas)."""
    fpath = _school_path(school_code)
    sig = _file_sig(fpath)
    if sig is None:
        return {}
    with _read_cache_lock:
        hit = _students_map_cache.get(fpath)
        if hit and hit[0] == sig:
            return hit[1]
    out = {}
    try:
        data = _read_school_json(fpath)
        if data is None:
            return out
        for yd in (data.get('history') or {}).values():
            if not isinstance(yd, dict):
                continue
            for e in yd.get('eleves') or []:
                if not isinstance(e, dict):
                    continue
                sid = str(e.get('id') or '').strip().upper()
                if sid:
                    out[sid] = {
                        "nom":     e.get('nom', ''),
                        "postNom": e.get('postNom', ''),
                        "prenom":  e.get('prenom', ''),
                        "classe":  e.get('classe', ''),
                        "section": e.get('section', ''),
                    }
    except Exception:
        logger.exception("_school_students_map : échec")
        return out
    with _read_cache_lock:
        _students_map_cache[fpath] = (sig, out)
    return out


def _student_label(students, m):
    """Nom complet affichable d'un élève à partir d'un message."""
    sid = (m.get('student_id') or '').upper()
    stu = students.get(sid, {})
    name = f"{stu.get('nom','')} {stu.get('postNom','')} {stu.get('prenom','')}".strip()
    return name or m.get('nom_eleve') or sid


def _new_batch_id():
    return f"bat_{datetime.datetime.now().strftime('%Y%m%d%H%M%S%f')}_{os.urandom(3).hex()}"


def _add_messages_bulk(school_code, items):
    """Ajoute plusieurs messages en UNE seule lecture/écriture du fichier.
    items = liste de dict(student_id, type, title, message, sender, extra,
    client_id, urgent). Retourne la liste de (entry, created_bool).
    Idempotent : un même (student_id, client_id) n'est jamais dupliqué.
    Tous les messages d'un même appel partagent le même `batch_id`."""
    school_key = school_code.strip().lower()
    results = []
    with _messages_lock():
        store    = _load_json(MESSAGES_FILE, {})
        msg_list = store.get(school_key, [])
        floors   = _load_json(MESSAGES_SEQ_FLOOR_FILE, {})
        seq      = max(
            max((m.get('seq') or 0 for m in msg_list), default=0),
            floors.get(school_key, 0))
        now_dt   = datetime.datetime.now(datetime.timezone.utc)
        now_iso  = now_dt.isoformat()
        today    = datetime.date.today().isoformat()
        batch_id = _new_batch_id()
        known    = {}
        for m in msg_list:
            if m.get('client_id'):
                known[(m.get('student_id', '').upper(), m['client_id'])] = m

        for it in items:
            sid = (it.get('student_id') or '').strip().upper()
            cid = it.get('client_id')
            if cid and (sid, cid) in known:
                results.append((known[(sid, cid)], False))
                continue
            seq += 1
            sender = it.get('sender') or 'school'
            entry = {
                "id":         _new_message_id(),
                "seq":        seq,
                "batch_id":   batch_id,
                "type":       it.get('type') or 'message',
                "student_id": sid,
                "title":      (it.get('title') or '')[:MAX_TITLE_LENGTH],
                "message":    (it.get('message') or '')[:MAX_MESSAGE_LENGTH],
                "sender":     sender,
                "date":       today,
                "created_at": now_iso,
                "read":       False,
            }
            # ⚡ Message URGENT (école → parent uniquement) : le robot de
            # rappels renverra des notifications vibrantes tant qu'il n'est
            # pas lu.
            if it.get('urgent') and sender == 'school':
                entry["urgent"] = True
                entry["reminder_count"] = 0
                entry["next_reminder_at"] = (
                    now_dt + datetime.timedelta(
                        minutes=URGENT_REMINDER_DELAYS_MIN[0])
                ).isoformat()
            if cid:
                entry["client_id"] = cid
                known[(sid, cid)] = entry
            if it.get('extra'):
                entry.update(it['extra'])
            msg_list.append(entry)
            results.append((entry, True))

        store[school_key] = msg_list
        _save_json_atomic(MESSAGES_FILE, store)
    return results


def _new_message_id():
    return f"msg_{datetime.datetime.now().strftime('%Y%m%d%H%M%S%f')}_{os.urandom(3).hex()}"


def _add_message_for_student(school_code, student_id, msg_type, title, message,
                             extra=None, urgent=False):
    """Compatibilité avec l'ancien code : message ÉCOLE → parent."""
    res = _add_messages_bulk(school_code, [{
        "student_id": student_id, "type": msg_type, "title": title,
        "message": message, "sender": "school", "extra": extra,
        "urgent": urgent,
    }])
    return res[0][0]


def _public_message(m):
    out = dict(m)
    out['sender'] = _sender_of(m)
    # champs internes du robot de rappels : inutiles pour les applications
    out.pop('next_reminder_at', None)
    out.pop('reminders_stopped', None)
    return out


def _student_messages(msg_list, student_id):
    sid = student_id.strip().upper()
    return [m for m in msg_list if (m.get('student_id') or '').upper() == sid]


def _unread_for_parent(msgs):
    return sum(1 for m in msgs if _sender_of(m) != 'parent' and not m.get('read'))


def _urgent_unread_for_parent(msgs):
    return sum(1 for m in msgs
               if _sender_of(m) != 'parent' and not m.get('read')
               and m.get('urgent'))


def _unread_for_school(msgs):
    return sum(1 for m in msgs if _sender_of(m) == 'parent' and not m.get('read'))


def _slice_conversation(msgs, after_seq, before_seq, limit):
    """Retourne (messages_asc, has_more_older)."""
    msgs = sorted(msgs, key=lambda m: m.get('seq') or 0)
    if after_seq > 0:
        out = [m for m in msgs if (m.get('seq') or 0) > after_seq][:max(limit, 1)]
        return out, False
    if before_seq > 0:
        older = [m for m in msgs if (m.get('seq') or 0) < before_seq]
        out = older[-limit:]
        return out, len(older) > len(out)
    out = msgs[-limit:]
    return out, len(msgs) > len(out)


def _int_arg(name, default=0, lo=0, hi=1000000000):
    try:
        v = int(request.args.get(name, default))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _mark_delivered(school_code, student_id, seqs):
    """Note que le téléphone du parent a bien REÇU ces messages de l'école
    (état « reçu » côté école, avant « lu »)."""
    if not seqs:
        return
    school_key = school_code.strip().lower()
    sid = student_id.strip().upper()
    wanted = set(seqs)
    with _messages_lock():
        store    = _load_json(MESSAGES_FILE, {})
        msg_list = store.get(school_key, [])
        now_iso  = _utc_now_iso()
        changed  = False
        for m in msg_list:
            if ((m.get('student_id') or '').upper() == sid
                    and (m.get('seq') or 0) in wanted
                    and _sender_of(m) != 'parent'
                    and not m.get('delivered_at')):
                m['delivered_at'] = now_iso
                changed = True
        if changed:
            store[school_key] = msg_list
            _save_json_atomic(MESSAGES_FILE, store)


# --------------------------------------------------------------------
# APPAREILS DES PARENTS (token FCM ⇄ élèves suivis)
# --------------------------------------------------------------------

def _clean_children(raw):
    clean, seen = [], set()
    for c in (raw or [])[:MAX_CHILDREN_PER_DEVICE]:
        if not isinstance(c, dict):
            continue
        sc  = (c.get('school_code') or '').strip().lower()
        sid = (c.get('student_id') or '').strip().upper()
        if sc and sid and (sc, sid) not in seen:
            seen.add((sc, sid))
            clean.append({"school_code": sc, "student_id": sid})
    return clean


def _devices_count_by_student(school_code):
    """{ID_ELEVE: nombre de téléphones de parents enregistrés pour lui}.
    Permet à l'école de savoir si un parent peut recevoir des notifications."""
    school_key = school_code.strip().lower()
    counts = {}
    devices = _load_json(PARENT_DEVICES_FILE, {})
    for dev in devices.values():
        for c in dev.get('children', []):
            if (c.get('school_code') or '').lower() != school_key:
                continue
            sid = (c.get('student_id') or '').upper()
            if sid:
                counts[sid] = counts.get(sid, 0) + 1
    return counts


@app.route('/parent/register_device', methods=['POST'])
def parent_register_device():
    """L'app parent envoie son token FCM + la liste COMPLÈTE des élèves
    qu'elle suit. Appelée au démarrage, quand le token change, et quand
    le parent ajoute/retire un enfant. Liste vide = désinscription."""
    try:
        data     = request.get_json(silent=True) or {}
        token    = (data.get('token') or '').strip()
        platform = (data.get('platform') or 'unknown').strip()
        children = _clean_children(data.get('children'))
        # 📞 iPhone : jeton VoIP (PushKit) pour l'écran d'appel CallKit
        voip_token = (data.get('voip_token') or '').strip().lower()
        if not re.fullmatch(r'[0-9a-f]{32,200}', voip_token):
            voip_token = ''
        if not token:
            return jsonify({"error": "Token manquant"}), 400

        with _messages_lock():
            devices = _load_json(PARENT_DEVICES_FILE, {})
            if children:
                devices[token] = {
                    "platform":   platform,
                    "children":   children,
                    "updated_at": _utc_now_iso(),
                }
                if voip_token:
                    devices[token]["voip_token"] = voip_token
            else:
                devices.pop(token, None)
            _save_json_atomic(PARENT_DEVICES_FILE, devices)

        logger.info("📱 parent_register_device : %d élève(s), plateforme=%s",
                    len(children), platform)
        return jsonify({"message": "Appareil enregistré",
                        "children": len(children)}), 200
    except Exception as e:
        logger.exception("Erreur parent_register_device")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/confirm_delivery', methods=['POST'])
def parent_confirm_delivery():
    """✓✓ « REÇU » comme WhatsApp : le téléphone du parent a reçu la
    notification (même application fermée). Les messages de l'école pour
    ces élèves passent à « reçu » : l'école voit deux coches grises.
    Corps : school_code, student_ids (liste) ou student_id."""
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        raw = data.get('student_ids') or []
        if isinstance(raw, str):
            raw = raw.split(',')
        if data.get('student_id'):
            raw = list(raw) + [data.get('student_id')]
        ids = []
        for x in raw[:MAX_CHILDREN_PER_DEVICE]:
            sid = str(x or '').strip().upper()
            if sid and sid not in ids:
                ids.append(sid)
        if not _valid_school_code(school_code) or not ids:
            return jsonify({"error": "Paramètres manquants"}), 400

        msgs = _read_messages_store().get(school_code.lower(), [])
        marked = 0
        for sid in ids:
            seqs = [m.get('seq') or 0 for m in msgs
                    if (m.get('student_id') or '').upper() == sid
                    and _sender_of(m) != 'parent'
                    and not m.get('delivered_at')]
            if seqs:
                _mark_delivered(school_code, sid, seqs)
                marked += len(seqs)
        return jsonify({"message": "Réception confirmée",
                        "marked": marked}), 200
    except Exception as e:
        logger.exception("Erreur parent_confirm_delivery")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/unregister_device', methods=['POST'])
def parent_unregister_device():
    try:
        data  = request.get_json(silent=True) or {}
        token = (data.get('token') or '').strip()
        if not token:
            return jsonify({"error": "Token manquant"}), 400
        with _messages_lock():
            devices = _load_json(PARENT_DEVICES_FILE, {})
            devices.pop(token, None)
            _save_json_atomic(PARENT_DEVICES_FILE, devices)
        return jsonify({"message": "Appareil retiré"}), 200
    except Exception as e:
        logger.exception("Erreur parent_unregister_device")
        return jsonify({"error": str(e)}), 500


def _remove_invalid_parent_tokens(tokens):
    if not tokens:
        return
    with _messages_lock():
        devices = _load_json(PARENT_DEVICES_FILE, {})
        n = 0
        for t in tokens:
            if devices.pop(t, None) is not None:
                n += 1
        if n:
            _save_json_atomic(PARENT_DEVICES_FILE, devices)
            logger.info("🧹 %d appareil(s) parent invalide(s) retiré(s)", n)


def _is_dead_token_error(exc):
    try:
        if isinstance(exc, (messaging.UnregisteredError,
                            messaging.SenderIdMismatchError)):
            return True
    except Exception:
        pass
    s = str(exc)
    return 'UNREGISTERED' in s or 'registration-token-not-registered' in s


def notify_parents_of_messages(school_code, entries, reminder=False):
    """Envoie une notification push aux téléphones des parents concernés.
    `entries` = messages (sender='school') qui viennent d'être créés.
    Un téléphone qui suit plusieurs élèves visés reçoit UNE seule
    notification. Le badge iOS = total des non-lus de ses enfants.

    ⚡ Si un message est URGENT (ou si c'est un RAPPEL d'urgent non lu),
    la notification part sur le canal Android « urgent » (importance
    maximale, vibration longue) et porte `urgent=1` pour que l'application
    l'affiche aussi en vibrant quand elle est ouverte."""
    if not entries or not _firebase_ready():
        return
    school_key = school_code.strip().lower()
    by_student = {}
    for e in entries:
        sid = (e.get('student_id') or '').upper()
        cur = by_student.get(sid)
        # on garde de préférence le message urgent, sinon le plus récent
        if cur is None or bool(e.get('urgent')) >= bool(cur.get('urgent')):
            by_student[sid] = e

    devices = _load_json(PARENT_DEVICES_FILE, {})
    if not devices:
        return

    students = _school_students_map(school_code)
    store    = _read_messages_store()
    msg_list = store.get(school_key, [])
    unread_by_student = {}
    for m in msg_list:
        if _sender_of(m) != 'parent' and not m.get('read'):
            sid = (m.get('student_id') or '').upper()
            unread_by_student[sid] = unread_by_student.get(sid, 0) + 1

    def first_name(sid):
        s = students.get(sid) or {}
        return s.get('prenom') or s.get('nom') or sid

    outgoing, tokens_order = [], []
    for token, dev in devices.items():
        kids = dev.get('children', [])
        matched = [c['student_id'].upper() for c in kids
                   if c.get('school_code', '').lower() == school_key
                   and c.get('student_id', '').upper() in by_student]
        if not matched:
            continue

        urgent_any = reminder or any(
            by_student[s].get('urgent') for s in matched)

        ref = by_student[matched[0]]
        if len(matched) == 1:
            if reminder:
                title = "🚨 Rappel : message urgent non lu"
            elif urgent_any:
                title = "🚨 URGENT — " + (ref.get('title') or "Message de l'école")
            else:
                title = ref.get('title') or "Nouveau message de l'école"
            body  = f"{first_name(matched[0])} : {_preview(ref.get('message'), 110)}"
            tag   = matched[0]
        else:
            if reminder:
                title = f"🚨 Rappel : {len(matched)} messages urgents non lus"
            elif urgent_any:
                title = f"🚨 {len(matched)} messages de l'école dont un URGENT"
            else:
                title = f"{len(matched)} nouveaux messages de l'école"
            body  = "Pour " + ", ".join(first_name(s) for s in matched[:4])
            if len(matched) > 4:
                body += "…"
            tag = None

        badge = sum(unread_by_student.get((c.get('student_id') or '').upper(), 0)
                    for c in kids if c.get('school_code', '').lower() == school_key)

        data_payload = {
            "type":        "parent_message",
            "school_code": school_code,
            "student_id":  matched[0],
            "message_id":  str(ref.get('id', '')),
            # ✓✓ tous les enfants concernés (le téléphone confirme « reçu »)
            "student_ids": ",".join(matched[:MAX_CHILDREN_PER_DEVICE]),
            "msg_type":    str(ref.get('type', '')),
            "urgent":      "1" if urgent_any else "0",
            "reminder":    "1" if reminder else "0",
        }
        outgoing.append(messaging.Message(
            token=token,
            notification=messaging.Notification(title=title, body=body),
            data=data_payload,
            android=messaging.AndroidConfig(
                priority='high',
                ttl=datetime.timedelta(days=3),
                notification=messaging.AndroidNotification(
                    channel_id=(PARENT_URGENT_PUSH_CHANNEL_ID if urgent_any
                                else PARENT_PUSH_CHANNEL_ID),
                    sound=PARENT_PUSH_SOUND_ANDROID,
                    tag=tag,
                    priority='max' if urgent_any else 'high',
                ),
            ),
            apns=messaging.APNSConfig(
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(sound=PARENT_PUSH_SOUND_IOS, badge=max(badge, 1)),
                ),
            ),
        ))
        tokens_order.append(token)

    if not outgoing:
        return

    dead = []
    for i in range(0, len(outgoing), 500):
        chunk = outgoing[i:i + 500]
        try:
            resp = messaging.send_each(chunk)
        except Exception as e:
            logger.error("❌ Envoi FCM parents (lot) : %s", e)
            continue
        for idx, r in enumerate(resp.responses):
            if r.success:
                continue
            if _is_dead_token_error(r.exception):
                dead.append(tokens_order[i + idx])
            else:
                logger.warning("⚠️ Échec push parent (token conservé) : %s", r.exception)
    _remove_invalid_parent_tokens(dead)
    logger.info("🔔 Push parents : %d envoyé(s), %d token(s) mort(s)%s",
                len(outgoing), len(dead), " [RAPPEL URGENT]" if reminder else "")


def _notify_school_of_parent_message(school_code, entry, student_label):
    for role in ("promoteur", "direction"):
        notify_school_role(
            school_code, role,
            f"Message d'un parent — {student_label}",
            _preview(entry.get('message'), 110),
            data={
                "type":        "parent_reply",
                "school_code": school_code,
                "student_id":  entry.get('student_id', ''),
                "message_id":  str(entry.get('id', '')),
            },
        )


# --------------------------------------------------------------------
# ⚡ ROBOT DES RAPPELS URGENTS
# Toutes les 30 s il cherche les messages URGENTS que le parent n'a pas
# encore lus et dont le rappel est dû. Le « marquage » du rappel se fait
# sous verrou inter-processus AVANT l'envoi : même avec plusieurs workers
# gunicorn, un rappel n'est jamais envoyé deux fois.
# --------------------------------------------------------------------

_reminder_state = {"pid": None}
_reminder_start_lock = threading.Lock()


def _claim_due_reminders():
    """Retourne {school_key: [messages dont le rappel est dû]} et avance
    leur compteur / prochaine échéance."""
    claimed = {}
    if not _firebase_ready():
        return claimed
    now_dt  = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_dt.isoformat()
    delays  = URGENT_REMINDER_DELAYS_MIN
    with _messages_lock():
        store   = _load_json(MESSAGES_FILE, {})
        changed = False
        for school_key, lst in store.items():
            for m in lst:
                if (not m.get('urgent') or m.get('read')
                        or _sender_of(m) == 'parent'
                        or m.get('reminders_stopped')):
                    continue
                count = m.get('reminder_count') or 0
                if count >= len(delays):
                    continue
                due = _parse_iso(m.get('next_reminder_at'))
                if due is None:
                    # message urgent sans échéance : on la planifie
                    created = _parse_iso(m.get('created_at')) or now_dt
                    m['next_reminder_at'] = (
                        created + datetime.timedelta(minutes=delays[count])
                    ).isoformat()
                    changed = True
                    continue
                if due > now_dt:
                    continue
                count += 1
                m['reminder_count']   = count
                m['last_reminder_at'] = now_iso
                if count < len(delays):
                    m['next_reminder_at'] = (
                        now_dt + datetime.timedelta(minutes=delays[count])
                    ).isoformat()
                else:
                    m['next_reminder_at'] = None
                changed = True
                claimed.setdefault(school_key, []).append(dict(m))
        if changed:
            _save_json_atomic(MESSAGES_FILE, store)
    return claimed


def _send_due_reminders():
    claimed = _claim_due_reminders()
    for school_key, entries in claimed.items():
        try:
            notify_parents_of_messages(school_key, entries, reminder=True)
            logger.info("⏰ Rappels urgents : école='%s' %d message(s)",
                        school_key, len(entries))
        except Exception:
            logger.exception("Rappels urgents : envoi échoué (non bloquant)")


def _reminder_loop():
    while True:
        try:
            _send_due_reminders()
        except Exception:
            logger.exception("Robot de rappels : erreur (il continue)")
        time.sleep(URGENT_WORKER_INTERVAL_SEC)


def _ensure_reminder_worker():
    """Démarre le robot une seule fois PAR PROCESSUS. Mettre la variable
    d'environnement DISABLE_REMINDER_WORKER=1 pour le désactiver."""
    if os.environ.get('DISABLE_REMINDER_WORKER') == '1':
        return
    pid = os.getpid()
    if _reminder_state["pid"] == pid:
        return
    with _reminder_start_lock:
        if _reminder_state["pid"] == pid:
            return
        _reminder_state["pid"] = pid
        threading.Thread(
            target=_reminder_loop, daemon=True, name="urgent-reminders"
        ).start()
        logger.info("⏰ Robot des rappels urgents démarré (pid=%s)", pid)


# --------------------------------------------------------------------
# ENVOIS DE L'ÉCOLE (absences, convocation, communiqués) — inchangés
# côté application école, mais ils déclenchent maintenant AUSSI la
# notification push sur le téléphone des parents. Les convocations,
# communiqués et messages libres acceptent maintenant "urgent": true.
# --------------------------------------------------------------------

@app.route('/school/record_absences', methods=['POST'])
def record_absences():
    try:
        data           = request.get_json()
        school_code    = data.get('school_code')
        annee          = data.get('annee')
        classe         = data.get('classe', '')
        section        = data.get('section', '')
        date_str       = data.get('date') or datetime.date.today().isoformat()
        absent_ids     = data.get('absent_ids', [])
        recorded_by    = data.get('recorded_by', 'Direction')
        custom_message = (data.get('message') or '').strip()

        if not school_code or not annee:
            return jsonify({"error": "Données manquantes"}), 400

        limit_err = _check_message_limits(custom_message)
        if limit_err:
            return limit_err

        filepath, saved, err = _open_school(school_code)
        if err:
            return err
        year_data     = saved.get('history', {}).get(annee, {})
        eleves_by_id  = {e.get('id'): e for e in year_data.get('eleves', [])}

        with _DATA_LOCK:
            attendance_store  = _load_json(ATTENDANCE_FILE, {})
            school_key        = school_code.lower()
            school_attendance = attendance_store.get(school_key, {})
            date_attendance    = school_attendance.get(date_str, {})
            class_key          = classe or "toutes"
            date_attendance[class_key] = {
                "absents":     absent_ids,
                "section":     section,
                "recorded_at": datetime.datetime.now().isoformat(),
                "recorded_by": recorded_by,
            }
            school_attendance[date_str] = date_attendance
            attendance_store[school_key] = school_attendance
            _save_json(ATTENDANCE_FILE, attendance_store)

        default_text = (custom_message or
            "Votre enfant était absent(e) à l'école aujourd'hui "
            "sans justification. Merci de contacter l'administration "
            "pour toute clarification.")

        items = []
        for sid in absent_ids:
            eleve       = eleves_by_id.get(sid)
            nom_complet = (f"{eleve.get('nom','')} {eleve.get('postNom','')}".strip()
                           if eleve else sid)
            items.append({
                "student_id": sid, "type": "absence",
                "title": "Absence non justifiée", "message": default_text,
                "sender": "school",
                "extra": {"nom_eleve": nom_complet, "classe": classe},
            })
        created = _add_messages_bulk(school_code, items) if items else []
        entries = [e for e, _new in created]

        if entries:
            _run_async(notify_parents_of_messages, school_code, entries)
            notify_school_role(
                school_code, "promoteur",
                "Absences enregistrées",
                f"{len(entries)} élève(s) marqué(s) absent(s) — {classe or 'toutes classes'}.",
                data={"type": "absences", "school_code": school_code},
            )

        return jsonify({
            "message":        "Absences enregistrées et parents notifiés",
            "notified_count": len(entries),
        }), 200
    except Exception as e:
        logger.exception("Erreur record_absences")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_attendance', methods=['GET'])
def get_attendance():
    try:
        school_code = request.args.get('school_code')
        date_str    = request.args.get('date') or datetime.date.today().isoformat()
        classe      = request.args.get('classe', 'toutes')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        attendance_store  = _load_json(ATTENDANCE_FILE, {})
        school_attendance = attendance_store.get(school_code.lower(), {})
        date_attendance   = school_attendance.get(date_str, {})
        record = date_attendance.get(classe, {"absents": []})
        return jsonify(record), 200
    except Exception as e:
        logger.exception("Erreur get_attendance")
        return jsonify({"error": str(e)}), 500


@app.route('/school/send_convocation', methods=['POST'])
def send_convocation():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        student_id  = data.get('student_id')
        title       = (data.get('title') or 'Convocation des parents').strip()
        message     = (data.get('message') or '').strip()
        urgent      = _as_bool(data.get('urgent', False))

        if not school_code or not student_id or not message:
            return jsonify({"error": "Données manquantes"}), 400

        limit_err = _check_message_limits(message, title)
        if limit_err:
            return limit_err

        stu   = _school_students_map(school_code).get(student_id.strip().upper(), {})
        extra = {}
        if stu:
            extra = {"nom_eleve": f"{stu.get('nom','')} {stu.get('postNom','')}".strip(),
                     "classe": stu.get('classe', '')}
        entry = _add_message_for_student(
            school_code, student_id, "convocation", title, message,
            extra=extra, urgent=urgent)

        _run_async(notify_parents_of_messages, school_code, [entry])
        notify_school_role(
            school_code, "promoteur",
            "Convocation envoyée" + (" (URGENTE)" if urgent else ""),
            f"{title} — élève {student_id}.",
            data={"type": "convocation", "school_code": school_code},
        )

        return jsonify({"message": "Convocation envoyée", "id": entry["id"],
                        "batch_id": entry.get("batch_id"),
                        "urgent": urgent}), 200
    except Exception as e:
        logger.exception("Erreur send_convocation")
        return jsonify({"error": str(e)}), 500


@app.route('/school/send_announcement', methods=['POST'])
def send_announcement():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        annee       = data.get('annee')
        title       = (data.get('title') or "Communiqué de l'école").strip()
        message     = (data.get('message') or '').strip()
        target      = data.get('target', 'all')
        student_ids = data.get('student_ids', [])
        classe      = data.get('classe', '')
        section     = data.get('section', '')
        sections    = data.get('sections') or ([section] if section else [])
        urgent      = _as_bool(data.get('urgent', False))

        if not school_code or not annee or not message:
            return jsonify({"error": "Données manquantes"}), 400

        limit_err = _check_message_limits(message, title)
        if limit_err:
            return limit_err

        filepath, saved, err = _open_school(school_code)
        if err:
            return err
        year_data = saved.get('history', {}).get(annee, {})
        eleves    = year_data.get('eleves', [])

        if target == 'students':
            targeted = [e for e in eleves if e.get('id') in student_ids]
        elif target == 'classe':
            targeted = [e for e in eleves if e.get('classe') == classe]
        elif target == 'section':
            targeted = [e for e in eleves if e.get('section') == section]
        elif target == 'sections':
            targeted = [e for e in eleves if e.get('section') in sections]
        else:
            targeted = eleves

        items = []
        for e in targeted:
            sid = e.get('id')
            if not sid:
                continue
            items.append({
                "student_id": sid, "type": "announcement",
                "title": title, "message": message, "sender": "school",
                "urgent": urgent,
                "extra": {"nom_eleve": f"{e.get('nom','')} {e.get('postNom','')}".strip(),
                          "classe": e.get('classe', '')},
            })
        created = _add_messages_bulk(school_code, items) if items else []
        entries = [e for e, _new in created]

        if entries:
            _run_async(notify_parents_of_messages, school_code, entries)
            notify_school_role(
                school_code, "promoteur",
                "Communiqué envoyé" + (" (URGENT)" if urgent else ""),
                f"\"{title}\" envoyé à {len(entries)} élève(s).",
                data={"type": "announcement", "school_code": school_code},
            )

        return jsonify({
            "message":        "Communiqué envoyé",
            "notified_count": len(entries),
            "batch_id":       entries[0].get("batch_id") if entries else None,
            "urgent":         urgent,
        }), 200
    except Exception as e:
        logger.exception("Erreur send_announcement")
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------------------------
# CÔTÉ PARENT — conversation, envoi, lecture, résumé (badges)
# --------------------------------------------------------------------

@app.route('/parent/get_messages', methods=['GET'])
def parent_get_messages():
    """ANCIENNE route (conservée pour la version web /parent et les
    anciennes versions de l'app) : messages de l'école uniquement,
    du plus récent au plus ancien."""
    try:
        student_id  = request.args.get('student_id', '').strip().upper()
        school_code = request.args.get('school_code', '').strip()
        if not student_id or not school_code:
            return jsonify({"error": "Paramètres manquants"}), 400

        messages_store   = _read_messages_store()
        msg_list         = messages_store.get(school_code.lower(), [])
        student_messages = [
            _public_message(m) for m in _student_messages(msg_list, student_id)
            if _sender_of(m) != 'parent'
        ]
        student_messages.sort(key=lambda m: m.get('created_at', ''), reverse=True)
        unread_count = sum(1 for m in student_messages if not m.get('read'))

        return jsonify({
            "messages":     student_messages,
            "unread_count": unread_count,
        }), 200
    except Exception as e:
        logger.exception("Erreur parent_get_messages")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/mark_message_read', methods=['POST'])
def parent_mark_message_read():
    try:
        data        = request.get_json()
        school_code = (data.get('school_code') or '').strip()
        message_id  = (data.get('message_id') or '').strip()
        if not school_code or not message_id:
            return jsonify({"error": "Données manquantes"}), 400

        found = False
        with _messages_lock():
            messages_store = _load_json(MESSAGES_FILE, {})
            school_key     = school_code.lower()
            msg_list       = messages_store.get(school_key, [])
            for m in msg_list:
                if m.get('id') == message_id:
                    if not m.get('read'):
                        m['read'] = True
                        m['read_at'] = _utc_now_iso()
                        m.setdefault('delivered_at', m['read_at'])
                    found = True
                    break
            if found:
                messages_store[school_key] = msg_list
                _save_json_atomic(MESSAGES_FILE, messages_store)

        if not found:
            return jsonify({"error": "Message introuvable"}), 404
        return jsonify({"message": "Marqué comme lu"}), 200
    except Exception as e:
        logger.exception("Erreur parent_mark_message_read")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/conversation', methods=['GET'])
def parent_conversation():
    """Conversation d'un élève, ORDRE CHRONOLOGIQUE.
      ?after_seq=N   → uniquement les messages plus récents que N (polling)
      ?before_seq=N  → messages plus anciens que N (« charger plus »)
      (rien)         → les `limit` derniers messages
    Retourne aussi parent_read_up_to : plus grand seq d'un message du
    parent déjà lu par l'école (pour afficher les ✓✓ bleus), et
    urgent_unread : nombre de messages urgents non lus.
    Les messages de l'école récupérés ici sont notés « reçus » (delivered_at)."""
    try:
        student_id  = request.args.get('student_id', '').strip().upper()
        school_code = request.args.get('school_code', '').strip()
        if not student_id or not school_code:
            return jsonify({"error": "Paramètres manquants"}), 400
        after_seq  = _int_arg('after_seq')
        before_seq = _int_arg('before_seq')
        limit      = _int_arg('limit', 100, 1, 500)

        store    = _read_messages_store()
        msgs     = _student_messages(store.get(school_code.lower(), []), student_id)
        window, has_more = _slice_conversation(msgs, after_seq, before_seq, limit)

        read_up_to = max((m.get('seq') or 0 for m in msgs
                          if _sender_of(m) == 'parent' and m.get('read')),
                         default=0)
        last_seq   = max((m.get('seq') or 0 for m in msgs), default=0)

        # le téléphone vient de télécharger ces messages → « reçu »
        to_deliver = [m.get('seq') or 0 for m in window
                      if _sender_of(m) != 'parent' and not m.get('delivered_at')]
        if to_deliver:
            try:
                _mark_delivered(school_code, student_id, to_deliver)
            except Exception:
                logger.exception("mark_delivered : échec (non bloquant)")

        return jsonify({
            "messages":           [_public_message(m) for m in window],
            "unread_count":       _unread_for_parent(msgs),
            "urgent_unread":      _urgent_unread_for_parent(msgs),
            "last_seq":           last_seq,
            "has_more_older":     has_more,
            "parent_read_up_to":  read_up_to,
            "server_time":        _utc_now_iso(),
            # ⚡ SYNC PAIEMENTS — version des paiements de l'élève
            "payments_version":   get_payment_version(school_code, student_id),
        }), 200
    except Exception as e:
        logger.exception("Erreur parent_conversation")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/send_message', methods=['POST'])
def parent_send_message():
    """Un parent écrit à l'école au sujet d'un élève. `client_id` (généré
    par l'app) rend l'envoi IDEMPOTENT : si la réponse se perd et que
    l'app réessaie, le message n'est jamais créé en double."""
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        student_id  = (data.get('student_id') or '').strip().upper()
        text        = (data.get('text') or '').strip()
        client_id   = (data.get('client_id') or '').strip()[:80] or None
        sender_name = (data.get('sender_name') or '').strip()[:60]

        if not school_code or not student_id:
            return jsonify({"error": "Paramètres manquants"}), 400
        if not text:
            return jsonify({"error": "Message vide"}), 400
        if len(text) > MAX_MESSAGE_LENGTH:
            return jsonify({"error": f"Message trop long (max {MAX_MESSAGE_LENGTH} caractères)"}), 413

        student = _school_students_map(school_code).get(student_id)
        if student is None:
            return jsonify({"error": "Élève introuvable"}), 404

        # anti-spam : max PARENT_RATE_LIMIT messages / minute / élève
        store   = _read_messages_store()
        recent  = _student_messages(store.get(school_code.lower(), []), student_id)
        cutoff  = (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.timedelta(minutes=1)).isoformat()
        nb_recent = sum(1 for m in recent
                        if _sender_of(m) == 'parent'
                        and (m.get('created_at') or '') >= cutoff
                        and (m.get('created_at') or '').endswith('+00:00'))
        if nb_recent >= PARENT_RATE_LIMIT:
            return jsonify({"error": "Trop de messages, réessayez dans une minute."}), 429

        nom = f"{student.get('nom','')} {student.get('postNom','')}".strip()
        extra = {"nom_eleve": nom, "classe": student.get('classe', '')}
        if sender_name:
            extra["sender_name"] = sender_name
        res = _add_messages_bulk(school_code, [{
            "student_id": student_id, "type": "message", "title": "",
            "message": text, "sender": "parent", "client_id": client_id,
            "extra": extra,
        }])
        entry, created = res[0]

        if created:
            _run_async(_notify_school_of_parent_message, school_code, entry, nom or student_id)

        return jsonify({"message": _public_message(entry),
                        "deduplicated": not created}), 200
    except Exception as e:
        logger.exception("Erreur parent_send_message")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/mark_conversation_read', methods=['POST'])
def parent_mark_conversation_read():
    """Le parent a ouvert la conversation : tous les messages de l'école
    (jusqu'à up_to_seq si fourni) passent à « lu » → le badge disparaît,
    les rappels urgents s'arrêtent, et l'école voit « lu à HH:MM »."""
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        student_id  = (data.get('student_id') or '').strip().upper()
        try:
            up_to = int(data.get('up_to_seq') or 0)
        except (TypeError, ValueError):
            up_to = 0
        if not school_code or not student_id:
            return jsonify({"error": "Données manquantes"}), 400

        marked = 0
        with _messages_lock():
            store      = _load_json(MESSAGES_FILE, {})
            school_key = school_code.lower()
            msg_list   = store.get(school_key, [])
            now_iso    = _utc_now_iso()
            for m in msg_list:
                if ((m.get('student_id') or '').upper() == student_id
                        and _sender_of(m) != 'parent' and not m.get('read')
                        and (up_to <= 0 or (m.get('seq') or 0) <= up_to)):
                    m['read'] = True
                    m['read_at'] = now_iso
                    m.setdefault('delivered_at', now_iso)
                    if m.get('urgent'):
                        m['next_reminder_at'] = None
                    marked += 1
            if marked:
                store[school_key] = msg_list
                _save_json_atomic(MESSAGES_FILE, store)
            remaining = _unread_for_parent(_student_messages(msg_list, student_id))

        return jsonify({"marked": marked, "unread_count": remaining}), 200
    except Exception as e:
        logger.exception("Erreur parent_mark_conversation_read")
        return jsonify({"error": str(e)}), 500


@app.route('/parent/conversations_summary', methods=['POST'])
def parent_conversations_summary():
    """Page d'accueil de l'app : pour CHAQUE enfant suivi → nombre de non-lus
    (badge), nombre d'urgents non lus (pastille rouge), dernier message
    (aperçu) et son horodatage. Un seul appel."""
    try:
        data     = request.get_json(silent=True) or {}
        children = _clean_children(data.get('children'))
        for c in children:
            _parent_opens["note"](c['school_code'], c['student_id'])
        _parent_opens["note_phone"](data.get('phone_id'), children)
        store    = _read_messages_store()
        summaries, total, total_urgent = [], 0, 0
        for c in children:
            msgs = _student_messages(store.get(c['school_code'], []), c['student_id'])
            unread = _unread_for_parent(msgs)
            urgent_unread = _urgent_unread_for_parent(msgs)
            total += unread
            total_urgent += urgent_unread
            ordered = sorted(msgs, key=lambda m: m.get('seq') or 0)
            last = ordered[-1] if ordered else None

            def _brief(m):
                return {
                    "id":         m.get('id', ''),
                    "client_id":  m.get('client_id'),
                    "seq":        m.get('seq') or 0,
                    "type":       m.get('type', 'message'),
                    "title":      m.get('title', ''),
                    "text":       _preview(m.get('message'), 120),
                    "sender":     _sender_of(m),
                    "read":       bool(m.get('read')),
                    "created_at": m.get('created_at', ''),
                }

            summaries.append({
                "school_code":   c['school_code'],
                "student_id":    c['student_id'],
                "unread_count":  unread,
                "urgent_unread": urgent_unread,
                "last_seq":      (last.get('seq') or 0) if last else 0,
                "last_message":  _brief(last) if last else None,
                # ⚡ Les derniers messages (du plus récent au plus ancien) :
                # si le parent a supprimé le dernier message sur son
                # téléphone, l'application affiche le précédent.
                "recent":        [_brief(m) for m in reversed(ordered[-40:])],
            })
        return jsonify({"summaries": summaries, "total_unread": total,
                        "total_urgent_unread": total_urgent}), 200
    except Exception as e:
        logger.exception("Erreur parent_conversations_summary")
        return jsonify({"error": str(e)}), 500


# --------------------------------------------------------------------
# CÔTÉ ÉCOLE — voir les messages des parents, leur répondre, et suivre
# la CONFIRMATION DE LECTURE de tout ce que l'école a envoyé
# (à brancher dans l'application école/promoteur)
# --------------------------------------------------------------------

@app.route('/school/get_conversations', methods=['GET'])
def school_get_conversations():
    """Liste des conversations de l'école (une par élève), la plus récente
    en premier, avec le nombre de messages de parents NON LUS."""
    try:
        school_code = request.args.get('school_code', '').strip()
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        store    = _read_messages_store()
        msg_list = store.get(school_code.lower(), [])
        students = _school_students_map(school_code)

        grouped = {}
        for m in msg_list:
            grouped.setdefault((m.get('student_id') or '').upper(), []).append(m)

        convs, total_unread = [], 0
        for sid, msgs in grouped.items():
            if not sid:
                continue
            last   = max(msgs, key=lambda m: m.get('seq') or 0)
            unread = _unread_for_school(msgs)
            total_unread += unread
            stu = students.get(sid, {})
            nom = (f"{stu.get('nom','')} {stu.get('postNom','')} {stu.get('prenom','')}".strip()
                   or last.get('nom_eleve') or sid)
            convs.append({
                "student_id":    sid,
                "nom_eleve":     nom,
                "classe":        stu.get('classe') or last.get('classe', ''),
                "section":       stu.get('section', ''),
                "unread_count":  unread,
                "has_parent_message": any(_sender_of(m) == 'parent' for m in msgs),
                "last_seq":      last.get('seq') or 0,
                "last_message": {
                    "type":       last.get('type', 'message'),
                    "title":      last.get('title', ''),
                    "text":       _preview(last.get('message'), 120),
                    "sender":     _sender_of(last),
                    "created_at": last.get('created_at', ''),
                },
            })
        convs.sort(key=lambda c: c['last_seq'], reverse=True)
        return jsonify({"conversations": convs, "total_unread": total_unread}), 200
    except Exception as e:
        logger.exception("Erreur school_get_conversations")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_conversation', methods=['GET'])
def school_get_conversation():
    try:
        school_code = request.args.get('school_code', '').strip()
        student_id  = request.args.get('student_id', '').strip().upper()
        if not school_code or not student_id:
            return jsonify({"error": "Paramètres manquants"}), 400
        after_seq  = _int_arg('after_seq')
        before_seq = _int_arg('before_seq')
        limit      = _int_arg('limit', 100, 1, 500)

        store = _read_messages_store()
        msgs  = _student_messages(store.get(school_code.lower(), []), student_id)
        window, has_more = _slice_conversation(msgs, after_seq, before_seq, limit)
        return jsonify({
            "messages":       [_public_message(m) for m in window],
            "unread_count":   _unread_for_school(msgs),
            "last_seq":       max((m.get('seq') or 0 for m in msgs), default=0),
            "has_more_older": has_more,
        }), 200
    except Exception as e:
        logger.exception("Erreur school_get_conversation")
        return jsonify({"error": str(e)}), 500


@app.route('/school/reply_message', methods=['POST'])
def school_reply_message():
    """L'école écrit librement au parent d'un élève (réponse ou message
    spontané). Le parent reçoit une notification push. Avec "urgent": true
    (ex. élève malade), le parent reçoit des rappels vibrants tant qu'il
    n'a pas lu le message."""
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        student_id  = (data.get('student_id') or '').strip().upper()
        text        = (data.get('text') or '').strip()
        client_id   = (data.get('client_id') or '').strip()[:80] or None
        sender_name = (data.get('sender_name') or '').strip()[:60]
        title       = (data.get('title') or "Message de l'école").strip()[:80]
        urgent      = _as_bool(data.get('urgent', False))
        if not school_code or not student_id or not text:
            return jsonify({"error": "Données manquantes"}), 400
        if len(text) > MAX_MESSAGE_LENGTH:
            return jsonify({"error": f"Message trop long (max {MAX_MESSAGE_LENGTH} caractères)"}), 413

        stu = _school_students_map(school_code).get(student_id)
        if stu is None:
            return jsonify({"error": "Élève introuvable"}), 404
        extra = {"nom_eleve": f"{stu.get('nom','')} {stu.get('postNom','')}".strip(),
                 "classe": stu.get('classe', '')}
        if sender_name:
            extra["sender_name"] = sender_name
        res = _add_messages_bulk(school_code, [{
            "student_id": student_id, "type": "message", "title": title,
            "message": text, "sender": "school", "client_id": client_id,
            "extra": extra, "urgent": urgent,
        }])
        entry, created = res[0]
        if created:
            _run_async(notify_parents_of_messages, school_code, [entry])
        return jsonify({"message": _public_message(entry),
                        "deduplicated": not created}), 200
    except Exception as e:
        logger.exception("Erreur school_reply_message")
        return jsonify({"error": str(e)}), 500


@app.route('/school/mark_conversation_read', methods=['POST'])
def school_mark_conversation_read():
    """L'école a ouvert la conversation : les messages du parent passent
    à « lu » (le parent voit alors ✓✓ bleus)."""
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        student_id  = (data.get('student_id') or '').strip().upper()
        if not school_code or not student_id:
            return jsonify({"error": "Données manquantes"}), 400
        marked = 0
        with _messages_lock():
            store      = _load_json(MESSAGES_FILE, {})
            school_key = school_code.lower()
            msg_list   = store.get(school_key, [])
            now_iso    = _utc_now_iso()
            for m in msg_list:
                if ((m.get('student_id') or '').upper() == student_id
                        and _sender_of(m) == 'parent' and not m.get('read')):
                    m['read'] = True
                    m['read_at'] = now_iso
                    marked += 1
            if marked:
                store[school_key] = msg_list
                _save_json_atomic(MESSAGES_FILE, store)
        return jsonify({"marked": marked}), 200
    except Exception as e:
        logger.exception("Erreur school_mark_conversation_read")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_sent_messages', methods=['GET'])
def school_get_sent_messages():
    """⚡ Écran « Messages envoyés » de l'école.
    Liste des ENVOIS de l'école (un communiqué envoyé à 30 élèves = 1 ligne),
    du plus récent au plus ancien, avec pour chacun le nombre de parents qui
    ont LU / pas encore lu.

    Paramètres (tous optionnels sauf school_code) :
      limit=50            nombre d'envois par page (1..200)
      before_seq=N        page suivante : envois dont max_seq < N
      student_id=ID       uniquement les messages envoyés à cet élève
      type=announcement   absence | convocation | announcement | message
      urgent_only=1       uniquement les urgents
      pending_only=1      uniquement ceux qui ont encore des non-lus

    Pour la liste détaillée des parents d'un envoi : /school/get_message_receipts"""
    try:
        school_code = request.args.get('school_code', '').strip()
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        limit        = _int_arg('limit', 50, 1, 200)
        before_seq   = _int_arg('before_seq')
        student_id   = request.args.get('student_id', '').strip().upper()
        type_filter  = request.args.get('type', '').strip()
        urgent_only  = _as_bool(request.args.get('urgent_only', '0'))
        pending_only = _as_bool(request.args.get('pending_only', '0'))

        store    = _read_messages_store()
        msg_list = store.get(school_code.lower(), [])
        students = _school_students_map(school_code)

        sent = [m for m in msg_list if _sender_of(m) != 'parent']
        if student_id:
            sent = [m for m in sent
                    if (m.get('student_id') or '').upper() == student_id]

        stats_read   = sum(1 for m in sent if m.get('read'))
        stats = {
            "sent":          len(sent),
            "read":          stats_read,
            "unread":        len(sent) - stats_read,
            "urgent_unread": sum(1 for m in sent
                                 if m.get('urgent') and not m.get('read')),
        }

        groups = {}
        for m in sent:
            groups.setdefault(m.get('batch_id') or m.get('id'), []).append(m)

        rows = []
        for key, msgs in groups.items():
            msgs.sort(key=lambda m: m.get('seq') or 0)
            first    = msgs[0]
            max_seq  = max((m.get('seq') or 0) for m in msgs)
            m_type   = first.get('type') or 'message'
            urgent   = any(m.get('urgent') for m in msgs)
            total    = len(msgs)
            read_n   = sum(1 for m in msgs if m.get('read'))
            deliv_n  = sum(1 for m in msgs if m.get('delivered_at') or m.get('read'))
            if type_filter and m_type != type_filter:
                continue
            if urgent_only and not urgent:
                continue
            if pending_only and read_n == total:
                continue
            if before_seq and max_seq >= before_seq:
                continue
            rows.append({
                "batch_id":        key,
                "type":            m_type,
                "title":           first.get('title', ''),
                "message":         first.get('message', ''),
                "created_at":      first.get('created_at', ''),
                "max_seq":         max_seq,
                "urgent":          urgent,
                "total":           total,
                "delivered_count": deliv_n,
                "read_count":      read_n,
                "unread_count":    total - read_n,
                "reminders_sent":  max((m.get('reminder_count') or 0) for m in msgs),
                "unread_names":    [_student_label(students, m)
                                    for m in msgs if not m.get('read')][:3],
            })

        rows.sort(key=lambda r: r['max_seq'], reverse=True)
        has_more = len(rows) > limit
        rows = rows[:limit]
        return jsonify({
            "batches":  rows,
            "has_more": has_more,
            "stats":    stats,
        }), 200
    except Exception as e:
        logger.exception("Erreur school_get_sent_messages")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_message_receipts', methods=['GET'])
def school_get_message_receipts():
    """⚡ Détail d'UN envoi : pour chaque élève (donc chaque
    parent) → « lu à 14:32 », « reçu mais pas lu », « pas encore reçu »,
    et le nombre de téléphones enregistrés (0 = ce parent ne peut pas
    recevoir de notification).
    Paramètres : school_code, batch_id (celui renvoyé par get_sent_messages)."""
    try:
        school_code = request.args.get('school_code', '').strip()
        batch_id    = request.args.get('batch_id', '').strip()
        if not school_code or not batch_id:
            return jsonify({"error": "Paramètres manquants"}), 400

        store    = _read_messages_store()
        msg_list = store.get(school_code.lower(), [])
        msgs = [m for m in msg_list
                if _sender_of(m) != 'parent'
                and (m.get('batch_id') == batch_id or m.get('id') == batch_id)]
        if not msgs:
            return jsonify({"error": "Envoi introuvable"}), 404

        students = _school_students_map(school_code)
        devices  = _devices_count_by_student(school_code)

        recipients = []
        for m in msgs:
            sid = (m.get('student_id') or '').upper()
            stu = students.get(sid, {})
            if m.get('read'):
                status = 'read'
            elif m.get('delivered_at'):
                status = 'delivered'
            else:
                status = 'sent'
            recipients.append({
                "message_id":     m.get('id'),
                "student_id":     sid,
                "nom_eleve":      _student_label(students, m),
                "classe":         stu.get('classe') or m.get('classe', ''),
                "section":        stu.get('section', ''),
                "status":         status,      # read | delivered | sent
                "read":           bool(m.get('read')),
                "read_at":        m.get('read_at'),
                "delivered_at":   m.get('delivered_at'),
                "devices":        devices.get(sid, 0),
                "reminder_count": m.get('reminder_count') or 0,
                "reminders_stopped": bool(m.get('reminders_stopped')),
            })
        order = {'sent': 0, 'delivered': 1, 'read': 2}
        recipients.sort(key=lambda r: (order[r['status']], r['nom_eleve']))

        msgs.sort(key=lambda m: m.get('seq') or 0)
        first   = msgs[0]
        read_n  = sum(1 for r in recipients if r['read'])
        return jsonify({
            "batch": {
                "batch_id":     batch_id,
                "type":         first.get('type') or 'message',
                "title":        first.get('title', ''),
                "message":      first.get('message', ''),
                "created_at":   first.get('created_at', ''),
                "urgent":       any(m.get('urgent') for m in msgs),
                "total":        len(recipients),
                "read_count":   read_n,
                "unread_count": len(recipients) - read_n,
                "no_device_count": sum(1 for r in recipients if r['devices'] == 0),
            },
            "recipients": recipients,
        }), 200
    except Exception as e:
        logger.exception("Erreur school_get_message_receipts")
        return jsonify({"error": str(e)}), 500


@app.route('/school/stop_reminders', methods=['POST'])
def school_stop_reminders():
    """⚡ L'école arrête les rappels vibrants d'un message urgent
    (par exemple parce qu'elle a joint le parent par téléphone).
    Corps : school_code + (batch_id OU message_id)."""
    try:
        data        = request.get_json(silent=True) or {}
        school_code = (data.get('school_code') or '').strip()
        batch_id    = (data.get('batch_id') or '').strip()
        message_id  = (data.get('message_id') or '').strip()
        if not school_code or not (batch_id or message_id):
            return jsonify({"error": "Données manquantes"}), 400

        stopped = 0
        with _messages_lock():
            store      = _load_json(MESSAGES_FILE, {})
            school_key = school_code.lower()
            msg_list   = store.get(school_key, [])
            for m in msg_list:
                if _sender_of(m) == 'parent' or not m.get('urgent'):
                    continue
                hit = ((batch_id and m.get('batch_id') == batch_id)
                       or (message_id and m.get('id') == message_id))
                if hit and not m.get('read') and not m.get('reminders_stopped'):
                    m['reminders_stopped'] = True
                    m['next_reminder_at'] = None
                    stopped += 1
            if stopped:
                store[school_key] = msg_list
                _save_json_atomic(MESSAGES_FILE, store)
        return jsonify({"stopped": stopped}), 200
    except Exception as e:
        logger.exception("Erreur school_stop_reminders")
        return jsonify({"error": str(e)}), 500


@app.route('/school/emergency_call', methods=['POST'])
def school_emergency_call():
    """⚡ RÉSERVÉ — Appel vocal automatique au parent en cas d'urgence.
    PAS ENCORE ACTIF : il faut (1) un service d'appel payant (Twilio,
    Africa's Talking…) et (2) le numéro de téléphone du parent, que
    l'application ne stocke pas aujourd'hui. En attendant, utilisez
    /school/reply_message avec "urgent": true (notification + vibration
    répétée jusqu'à la lecture)."""
    return jsonify({
        "available": False,
        "error": ("Appel vocal non configuré : service d'appel et numéro "
                  "du parent requis. Utilisez un message urgent en attendant."),
    }), 501


@app.route('/admin/test_parent_push', methods=['POST'])
def admin_test_parent_push():
    """Outil de diagnostic : envoie une notification de test aux téléphones
    enregistrés pour un élève. Corps : admin_password, school_code, student_id,
    urgent (optionnel : true pour tester la vibration forte)."""
    try:
        data = request.get_json(silent=True) or {}
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401
        school_code = (data.get('school_code') or '').strip()
        student_id  = (data.get('student_id') or '').strip().upper()
        urgent      = _as_bool(data.get('urgent', False))
        devices = _load_json(PARENT_DEVICES_FILE, {})
        nb = sum(1 for d in devices.values()
                 for c in d.get('children', [])
                 if c.get('school_code', '').lower() == school_code.lower()
                 and c.get('student_id', '').upper() == student_id)
        if not _firebase_ready():
            return jsonify({"error": "Firebase non initialisé (FIREBASE_SERVICE_ACCOUNT)",
                            "devices_for_student": nb}), 503
        if nb == 0:
            return jsonify({"error": "Aucun téléphone enregistré pour cet élève. "
                                     "Ouvrez l'app parent (avec internet) puis réessayez.",
                            "devices_for_student": 0}), 404
        fake = {"id": "test", "type": "announcement", "student_id": student_id,
                "title": "Test de notification",
                "urgent": urgent,
                "message": "Si vous lisez ceci, les notifications fonctionnent ✅"}
        notify_parents_of_messages(school_code, [fake])
        return jsonify({"message": "Notification de test envoyée",
                        "urgent": urgent,
                        "devices_for_student": nb}), 200
    except Exception as e:
        logger.exception("Erreur admin_test_parent_push")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/purge_oversized_messages', methods=['POST'])
def admin_purge_oversized_messages():
    """Supprime de la messagerie les messages beaucoup trop longs (ceux qui
    font planter le serveur). Corps : admin_password et, en option,
    max_chars (par défaut 10000 caractères). Les numéros de messages
    restent cohérents : les applications ne ratent aucun message futur."""
    try:
        data = request.get_json(silent=True) or {}
        if not _pw_equal(ADMIN_PASSWORD, data.get('admin_password', '')):
            return jsonify({"error": "Accès refusé"}), 401
        max_chars = None
        if data.get('max_chars') is not None:
            try:
                max_chars = int(data.get('max_chars'))
            except (TypeError, ValueError):
                return jsonify({"error": "max_chars invalide"}), 400
        report = _purge_oversized_messages(max_chars)
        return jsonify({"message": "Nettoyage terminé", **report}), 200
    except Exception as e:
        logger.exception("Erreur admin_purge_oversized_messages")
        return jsonify({"error": str(e)}), 500


try:
    _startup_purge = _purge_oversized_messages()
    if _startup_purge["removed"]:
        logger.warning("🧹 Nettoyage au démarrage : %s", _startup_purge)
except Exception:
    logger.exception("Nettoyage des messages trop longs au démarrage : échec")

_migrate_messages_store()
_ensure_reminder_worker()


# ====================================================================
# ROUTES PROMOTEUR — résumé après sauvegarde + demandes d'approbation
# ====================================================================

@app.route('/school/register_fcm_token', methods=['POST'])
def school_register_fcm_token():
    """Appelée par l'application Flutter (promoteur, ou plus tard toute
    autre app) après avoir récupéré/rafraîchi son token FCM."""
    try:
        data        = request.get_json()
        school_code = (data.get('school_code') or '').strip()
        role        = (data.get('role') or 'promoteur').strip()
        token       = (data.get('token') or '').strip()
        platform    = (data.get('platform') or '').strip()

        if not school_code or not token:
            return jsonify({"error": "Données manquantes"}), 400

        ok = register_fcm_token(school_code, role, token, platform)
        if not ok:
            return jsonify({"error": "Échec de l'enregistrement du token"}), 500

        return jsonify({"message": "Token FCM enregistré"}), 200
    except Exception as e:
        logger.exception("Erreur school_register_fcm_token")
        return jsonify({"error": str(e)}), 500


@app.route('/school/push_promoter_summary', methods=['POST'])
def push_promoter_summary():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        summary     = data.get('summary')
        if not school_code or summary is None:
            return jsonify({"error": "Données manquantes"}), 400
        _store_promoter_summary(school_code, summary)

        return jsonify({"message": "Résumé mis à jour"}), 200
    except Exception as e:
        logger.exception("Erreur push_promoter_summary")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_promoter_summary', methods=['GET'])
def get_promoter_summary():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        store = _load_json(PROMOTER_SUMMARY_FILE, {})
        summary = store.get(school_code.lower())
        return jsonify({"summary": summary}), 200
    except Exception as e:
        logger.exception("Erreur get_promoter_summary")
        return jsonify({"error": str(e)}), 500


def _new_promoter_request_id():
    return f"preq_{datetime.datetime.now().strftime('%Y%m%d%H%M%S%f')}_{os.urandom(3).hex()}"


_PROMOTER_REQUEST_TYPE_LABELS = {
    "reprint": "Demande de réimpression de reçu",
    "modify":  "Demande de modification de paiement",
    "cancel":  "Demande d'annulation de paiement",
}


@app.route('/school/create_promoter_request', methods=['POST'])
def create_promoter_request():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        req_type    = data.get('type')
        if not school_code or req_type not in ('reprint', 'modify', 'cancel'):
            return jsonify({"error": "Données invalides"}), 400

        request_id = _new_promoter_request_id()
        eleve_nom  = data.get('eleve_nom', '')
        mois       = data.get('mois', '')
        entry = {
            "id":              request_id,
            "type":            req_type,
            "eleve_id":        data.get('eleve_id', ''),
            "eleve_nom":       eleve_nom,
            "classe":          data.get('classe', ''),
            "section":         data.get('section', ''),
            "mois":            mois,
            "transaction_id":  data.get('transaction_id', ''),
            "montant_actuel":  data.get('montant_actuel'),
            "nouveau_montant": data.get('nouveau_montant'),
            "status":          "pending",
            "created_at":      datetime.datetime.now().isoformat(),
        }

        school_key = school_code.lower()
        with _DATA_LOCK:
            store        = _load_json(PROMOTER_PENDING_REQUESTS_FILE, {})
            pending_list = store.get(school_key, [])
            pending_list.append(entry)
            store[school_key] = pending_list
            _save_json(PROMOTER_PENDING_REQUESTS_FILE, store)

        logger.info(
            "📨 create_promoter_request : école='%s' type='%s' id='%s'",
            school_code, req_type, request_id,
        )

        title = _PROMOTER_REQUEST_TYPE_LABELS.get(req_type, "Nouvelle demande")
        body_parts = []
        if eleve_nom:
            body_parts.append(eleve_nom)
        if mois:
            body_parts.append(mois)
        if req_type == 'modify' and data.get('nouveau_montant') is not None:
            body_parts.append(f"→ {data.get('nouveau_montant'):.0f} FC")
        body = " — ".join(str(p) for p in body_parts) or "Confirmation requise."

        notify_school_role(
            school_code, "promoteur",
            title,
            body,
            data={
                "type":       "promoter_request",
                "request_id": request_id,
                "request_type": req_type,
                "school_code": school_code,
            },
        )

        return jsonify({"request_id": request_id}), 200
    except Exception as e:
        logger.exception("Erreur create_promoter_request")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_promoter_requests', methods=['GET'])
def get_promoter_requests():
    try:
        school_code = request.args.get('school_code')
        if not school_code:
            return jsonify({"error": "Code manquant"}), 400
        store        = _load_json(PROMOTER_PENDING_REQUESTS_FILE, {})
        pending_list = store.get(school_code.lower(), [])
        pending_list.sort(key=lambda r: r.get('created_at', ''), reverse=True)
        return jsonify({"requests": pending_list, "total": len(pending_list)}), 200
    except Exception as e:
        logger.exception("Erreur get_promoter_requests")
        return jsonify({"error": str(e)}), 500


@app.route('/school/resolve_promoter_request', methods=['POST'])
@_locked
def resolve_promoter_request():
    try:
        data        = request.get_json()
        school_code = data.get('school_code')
        request_id  = data.get('request_id')
        action      = data.get('action')
        if not school_code or not request_id or action not in ('approve', 'reject'):
            return jsonify({"error": "Données invalides"}), 400

        school_key    = school_code.lower()
        pending_store = _load_json(PROMOTER_PENDING_REQUESTS_FILE, {})
        pending_list  = pending_store.get(school_key, [])

        target = next((r for r in pending_list if r.get('id') == request_id), None)
        if target is None:
            return jsonify({"error": "Demande introuvable"}), 404

        pending_list = [r for r in pending_list if r.get('id') != request_id]
        pending_store[school_key] = pending_list
        _save_json(PROMOTER_PENDING_REQUESTS_FILE, pending_store)

        target['status']      = 'approved' if action == 'approve' else 'rejected'
        target['resolved_at'] = datetime.datetime.now().isoformat()

        resolved_store  = _load_json(PROMOTER_RESOLVED_REQUESTS_FILE, {})
        resolved_school = resolved_store.get(school_key, {})
        resolved_school[request_id] = target
        resolved_store[school_key] = resolved_school
        _save_json(PROMOTER_RESOLVED_REQUESTS_FILE, resolved_store)

        logger.info(
            "✅ resolve_promoter_request : école='%s' id='%s' action='%s'",
            school_code, request_id, action,
        )
        return jsonify({"message": "Demande résolue", "status": target['status']}), 200
    except Exception as e:
        logger.exception("Erreur resolve_promoter_request")
        return jsonify({"error": str(e)}), 500


@app.route('/school/get_request_status', methods=['GET'])
def get_request_status():
    try:
        school_code = request.args.get('school_code')
        request_id  = request.args.get('request_id')
        if not school_code or not request_id:
            return jsonify({"error": "Données manquantes"}), 400

        school_key = school_code.lower()

        resolved_store = _load_json(PROMOTER_RESOLVED_REQUESTS_FILE, {})
        resolved = resolved_store.get(school_key, {}).get(request_id)
        if resolved is not None:
            return jsonify(resolved), 200

        pending_store = _load_json(PROMOTER_PENDING_REQUESTS_FILE, {})
        pending_list  = pending_store.get(school_key, [])
        pending = next((r for r in pending_list if r.get('id') == request_id), None)
        if pending is not None:
            return jsonify(pending), 200

        return jsonify({"error": "Demande introuvable"}), 404
    except Exception as e:
        logger.exception("Erreur get_request_status")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/health', methods=['GET'])
def admin_health():
    try:
        fichiers_ecoles = [
            f for f in os.listdir(DATA_DIR)
            if f.endswith('.json') and f not in SYSTEM_FILES
        ]
        details = []
        for fname in fichiers_ecoles:
            fpath = os.path.join(DATA_DIR, fname)
            try:
                d = _read_school_json(fpath)
                if d is None:
                    raise ValueError("illisible")
                nb_eleves = sum(
                    len(yd.get('eleves', []))
                    for yd in d.get('history', {}).values()
                )
                details.append({
                    "school_code": fname.replace('.json', '').upper(),
                    "school_name": d.get('config', {}).get('schoolName', ''),
                    "nb_eleves":   nb_eleves,
                    "revision":    _school_revision(d),
                    "nb_versions_historique": len(_list_snapshots(fpath)),
                })
            except Exception:
                details.append({"school_code": fname, "error": "fichier corrompu"})

        urgent_pending = 0
        try:
            msg_store = _read_messages_store()
            urgent_pending = sum(
                1 for lst in msg_store.values() for m in lst
                if m.get('urgent') and not m.get('read')
                and _sender_of(m) != 'parent')
        except Exception:
            pass

        messages_file_mb = None
        try:
            if os.path.exists(MESSAGES_FILE):
                messages_file_mb = round(
                    os.path.getsize(MESSAGES_FILE) / (1024 * 1024), 3)
        except Exception:
            pass

        return jsonify({
            "server_time":     datetime.datetime.now().isoformat(),
            "data_dir":        os.path.abspath(DATA_DIR),
            "nb_ecoles":       len(details),
            "ecoles":          details,
            "subscription_mode": "TEST (1 minute)" if SUBSCRIPTION_TEST_MODE else "PRODUCTION (30 jours)",
            "firebase_ready":  _firebase_ready(),
            "parent_devices":  len(_load_json(PARENT_DEVICES_FILE, {})),
            "urgent_unread_messages": urgent_pending,
            "messages_file_mb": messages_file_mb,
            "reminder_worker_running": _reminder_state["pid"] == os.getpid(),
            "strict_auth":     STRICT_AUTH,
            "require_base_revision": REQUIRE_BASE_REVISION,
            "guard_ratio":     GUARD_RATIO,
            "max_snapshots":   MAX_SNAPSHOTS,
            "admin_password_from_env": bool(os.environ.get("ADMIN_PASSWORD")),
            "voice_calls":     _voice_calls["health"](),
        }), 200
    except Exception as e:
        logger.exception("Erreur admin_health")
        return jsonify({"error": str(e)}), 500


# ====================================================================
# ROUTES ADMIN — lister et télécharger TOUS les fichiers .json du
# disque persistant (y compris les fichiers système), protégé par
# ADMIN_PASSWORD. Utilisées par le script Mac de sauvegarde locale.
# ====================================================================

@app.route('/admin/list_data_files', methods=['POST'])
def admin_list_data_files():
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401
        files = sorted(f for f in os.listdir(DATA_DIR) if f.endswith('.json'))
        return jsonify({"files": files, "total": len(files)}), 200
    except Exception as e:
        logger.exception("Erreur admin_list_data_files")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/download_data_file', methods=['POST'])
def admin_download_data_file():
    try:
        data = request.get_json()
        if data.get('admin_password') != ADMIN_PASSWORD:
            return jsonify({"error": "Accès refusé"}), 401

        filename = data.get('filename', '')
        safe_name = os.path.basename(filename)
        if not safe_name.endswith('.json') or safe_name != filename:
            return jsonify({"error": "Nom de fichier invalide"}), 400

        filepath = os.path.join(DATA_DIR, safe_name)
        if not os.path.exists(filepath):
            return jsonify({"error": "Fichier introuvable"}), 404

        with open(filepath, 'r', encoding='utf-8') as f:
            content = json.load(f)

        return jsonify({"filename": safe_name, "content": content}), 200
    except Exception as e:
        logger.exception("Erreur admin_download_data_file")
        return jsonify({"error": str(e)}), 500


# ⚡ SYNC PAIEMENTS — route /school/sync_student_payments
register_payment_sync(app, {
    "add_messages_bulk":  _add_messages_bulk,
    "run_async":          _run_async,
    "notify_parents":     notify_parents_of_messages,
    "get_all_ids_except": _get_all_ids_except,
    # ⚡ correction de la synchronisation : même verrou, même chemin, même
    # lecture / écriture (révision + instantané) que /backup.
    "data_lock":          _DATA_LOCK,
    "school_path":        _school_path,
    "valid_school_code":  _valid_school_code,
    "read_school":        _read_school_json,
    "commit_school":      _commit_school,
    "pw_equal":           _pw_equal,
})


# 📞 APPELS AUDIO — routes /calls/*, /school/call/*, /parent/call/*
def _school_display_name(school_code):
    try:
        d = _read_school_json(_school_path(school_code))
        return ((d or {}).get('config') or {}).get('schoolName', '') or ''
    except Exception:
        return ''


_voice_calls = register_voice_calls(app, {
    "data_dir":                     DATA_DIR,
    "lock_cls":                     _ReentrantFileLock,
    "load_json":                    _load_json,
    "save_json_atomic":             _save_json_atomic,
    "valid_school_code":            _valid_school_code,
    "school_students_map":          _school_students_map,
    "school_name":                  _school_display_name,
    "parent_devices":               lambda: _load_json(PARENT_DEVICES_FILE, {}),
    "firebase_ready":               _firebase_ready,
    "is_dead_token_error":          _is_dead_token_error,
    "remove_invalid_parent_tokens": _remove_invalid_parent_tokens,
    "add_messages_bulk":            _add_messages_bulk,
    "notify_parents":               notify_parents_of_messages,
    "run_async":                    _run_async,
})

# ✍️ « écrit… » — routes /chat/typing (POST : je tape ; GET : l'autre tape ?)
register_chat_typing(app, {
    "data_dir":          DATA_DIR,
    "lock_cls":          _ReentrantFileLock,
    "load_json":         _load_json,
    "save_json_atomic":  _save_json_atomic,
    "valid_school_code": _valid_school_code,
})

# 🔐 Appareils de confiance + confirmation par chiffre — routes /auth/*,
# /admin/auth/*, page /admin/securite, contrôle X-Device-Token.
_device_auth = register_device_auth(app, {
    "data_dir":          DATA_DIR,
    "lock_cls":          _ReentrantFileLock,
    "load_json":         _load_json,
    "save_json_atomic":  _save_json_atomic,
    "valid_school_code": _valid_school_code,
    "school_path":       _school_path,
    "read_school_json":  _read_school_json,
    "pw_equal":          _pw_equal,
    "firebase_ready":    _firebase_ready,
    "admin_password":    ADMIN_PASSWORD,
})

# ⛔ Coupure de l'accès à la gestion par l'administrateur EduPay —
# routes /school/access_status, /admin/set_access_cut, /admin/list_access_cuts
# et refus des routes de gestion d'une école coupée.
_access_cut = register_access_cut(app, {
    "data_dir":          DATA_DIR,
    "lock_cls":          _ReentrantFileLock,
    "load_json":         _load_json,
    "save_json_atomic":  _save_json_atomic,
    "find_school_entry": _find_school_entry,
    "admin_ok":          lambda pwd: _pw_equal(pwd, ADMIN_PASSWORD),
})

# 📢 Annonces de l'administrateur EduPay aux écoles (boîte de dialogue à
# lire obligatoirement dans l'application de l'école, voir announcements.py).
_announcements = register_announcements(app, {
    "data_dir":          DATA_DIR,
    "lock_cls":          _ReentrantFileLock,
    "load_json":         _load_json,
    "save_json_atomic":  _save_json_atomic,
    "find_school_entry": _find_school_entry,
    "list_school_codes": lambda: [
        sc for sc, s in (_load_json(SCHOOLS_FILE, {}) or {}).items()
        if isinstance(s, dict) and s.get('activated', False)],
    "admin_ok":          lambda pwd: _pw_equal(pwd, ADMIN_PASSWORD),
})

# 📝 Examens : application des enseignants ⇄ page « Examens » de l'école
# (données dans DATA_DIR/exams/, voir exams.py).
_exams = register_exams(app, {
    "data_dir":          DATA_DIR,
    "lock_cls":          _ReentrantFileLock,
    "load_json":         _load_json,
    "save_json_atomic":  _save_json_atomic,
    "valid_school_code": _valid_school_code,
    "school_path":       _school_path,
})

# 📱 Ouvertures de l'application des parents par jour (voir parent_opens.py).
def _parent_opens_school_info(code):
    """(nom de l'école, {ID élève: (nom complet, classe)}) — année en cours."""
    _, data, err = _open_school(code)
    if err or not isinstance(data, dict):
        return code.upper(), {}
    year = data.get('history', {}).get(data.get('currentYear', ''), {}) or {}
    eleves = {}
    for e in year.get('eleves', []) or []:
        if not isinstance(e, dict):
            continue
        nom = ' '.join(p for p in (str(e.get(k) or '').strip()
                                   for k in ('nom', 'postNom', 'prenom')) if p)
        eleves[str(e.get('id', '')).upper()] = (
            nom, str(e.get('classe') or ''))
    nom_ecole = (data.get('config', {}) or {}).get('schoolName') or code.upper()
    return nom_ecole, eleves


_parent_opens = register_parent_opens(app, {
    "data_dir":         DATA_DIR,
    "lock_cls":         _ReentrantFileLock,
    "load_json":        _load_json,
    "save_json_atomic": _save_json_atomic,
    "school_exists":    lambda sc: os.path.exists(_school_path(sc)),
    "school_info":      _parent_opens_school_info,
    "list_schools":     lambda: [
        (sc.lower(), (s.get('school_name') or sc))
        for sc, s in (_load_json(SCHOOLS_FILE, {}) or {}).items()
        if isinstance(s, dict) and s.get('activated', False)],
    "admin_ok":         lambda pwd: _pw_equal(pwd, ADMIN_PASSWORD),
})

# ====================================================================
# 🗑️ SUPPRESSION DÉFINITIVE D'UNE ÉCOLE (administrateur EduPay)
# --------------------------------------------------------------------
# POST /admin/delete_school
#   {admin_password, school_code, confirm_code (= school_code),
#    dry_run (vrai par défaut), allow_recent (faux par défaut)}
# - dry_run vrai : RIEN n'est modifié, la route dit seulement ce qui
#   serait supprimé.
# - Refus si l'école a sauvegardé il y a moins de 7 jours (une école en
#   service), sauf allow_recent vrai.
# - Ordre : le code est d'abord inscrit dans deleted_schools.json (plus
#   aucune route ne l'accepte, un ancien ordinateur ne peut plus la
#   recréer), puis le fichier, son historique et ses traces sont effacés.
# - Chaque fichier partagé est modifié sous SON verrou habituel, un verrou
#   à la fois : les autres écoles ne sont jamais touchées.
# ====================================================================

_DELETE_RECENT_DAYS = 7


def _strip_school_from_store(store, code_up):
    """Retire d'un fichier partagé tout ce qui appartient à l'école.
    Retourne le nombre d'éléments retirés (0 = fichier inchangé)."""
    removed = 0
    if isinstance(store, dict):
        for k in list(store.keys()):
            v = store[k]
            if str(k).strip().upper() == code_up:
                del store[k]
                removed += 1
            elif isinstance(v, dict) and \
                    str(v.get('school_code') or '').strip().upper() == code_up:
                del store[k]
                removed += 1
    elif isinstance(store, list):
        keep = [x for x in store if not (
            isinstance(x, dict) and
            str(x.get('school_code') or '').strip().upper() == code_up)]
        removed = len(store) - len(keep)
        store[:] = keep
    return removed


def _school_last_activity(fpath):
    """Date de la dernière sauvegarde envoyée par l'école (_saved_at) ;
    à défaut, date du fichier."""
    try:
        d = _read_school_json(fpath) or {}
        sa = d.get('_saved_at')
        if sa:
            return datetime.datetime.fromisoformat(str(sa)[:26])
    except Exception:
        pass
    try:
        return datetime.datetime.fromtimestamp(os.path.getmtime(fpath))
    except OSError:
        return None


@app.route('/admin/delete_school', methods=['POST'])
def admin_delete_school():
    try:
        data = request.get_json(silent=True) or {}
        if not _pw_equal(data.get('admin_password'), ADMIN_PASSWORD):
            return jsonify({"error": "Accès refusé"}), 401

        code = (data.get('school_code') or '').strip()
        code_up = code.upper()
        if not code or not _SCHOOL_CODE_RE.match(code) or \
                f"{code.lower()}.json" in SYSTEM_FILES:
            return jsonify({"error": "Code école invalide"}), 400
        if (data.get('confirm_code') or '').strip().upper() != code_up:
            return jsonify({"error": "confirm_code doit être égal au code "
                                     "de l'école"}), 400
        dry_run = _as_bool(data.get('dry_run', True))
        allow_recent = _as_bool(data.get('allow_recent', False))

        fpath = os.path.join(DATA_DIR, f"{code.lower()}.json")
        bdir = _backup_dir_for(fpath)
        exams_dir = os.path.join(DATA_DIR, "exams")
        report = {"school_code": code_up, "dry_run": dry_run,
                  "deja_supprimee": code_up in _deleted_school_codes(),
                  "fichier_ecole": os.path.exists(fpath),
                  "versions_historique": len(_list_snapshots(fpath)),
                  "fichiers": {}}

        schools = _load_json(SCHOOLS_FILE, {})
        in_registry = any(str(k).strip().upper() == code_up for k in schools)
        report["dans_registre"] = in_registry
        if not report["fichier_ecole"] and not in_registry \
                and not report["deja_supprimee"]:
            return jsonify({"error": "École introuvable", **report}), 404

        last = _school_last_activity(fpath) if report["fichier_ecole"] else None
        report["derniere_activite"] = last.isoformat() if last else None
        if last and not allow_recent and \
                (datetime.datetime.now() - last).days < _DELETE_RECENT_DAYS:
            return jsonify({
                "error": f"Cette école a été active il y a moins de "
                         f"{_DELETE_RECENT_DAYS} jours : suppression refusée.",
                "code": "ECOLE_RECENTE", **report}), 409

        def _purge(lock, files, extra=None):
            with lock:
                for path in files:
                    if not os.path.exists(path):
                        continue
                    store = _load_json(path, None)
                    if store is None:
                        continue
                    n = _strip_school_from_store(store, code_up)
                    if extra:
                        n += extra(os.path.basename(path), store)
                    if n:
                        report["fichiers"][os.path.basename(path)] = n
                        if not dry_run:
                            _save_json_atomic(path, store)

        # 1) Registre, fichier, historique et fichiers sous _DATA_LOCK
        with _DATA_LOCK:
            if not dry_run:
                tomb = _load_json(DELETED_SCHOOLS_FILE, {})
                tomb.setdefault(code_up, {
                    "deleted_at": datetime.datetime.now().isoformat(),
                    "school_name": (schools.get(code_up) or {}).get(
                        'school_name', ''),
                    "ip": request.remote_addr,
                })
                _save_json_atomic(DELETED_SCHOOLS_FILE, tomb)
                if code_up not in _deleted_school_codes():
                    raise RuntimeError("liste des écoles supprimées non relue")
                if os.path.exists(fpath):
                    os.remove(fpath)
                if os.path.isdir(bdir):
                    shutil.rmtree(bdir)
            _purge(_DATA_LOCK, [
                SCHOOLS_FILE, KEYS_FILE, IDS_FILE, PENDING_FILE,
                MOBILE_PAYMENTS_FILE, PENDING_REGISTRATIONS_FILE,
                PENDING_AUTRES_FRAIS_FILE, ATTENDANCE_FILE,
                SUBSCRIPTION_KEYS_FILE, PROMOTER_SUMMARY_FILE,
                PROMOTER_PENDING_REQUESTS_FILE,
                PROMOTER_RESOLVED_REQUESTS_FILE, FCM_TOKENS_FILE,
            ])

        # 2) Messagerie et téléphones des parents (verrou de la messagerie)
        def _parent_children(name, store):
            if name != os.path.basename(PARENT_DEVICES_FILE):
                return 0
            n = 0
            for dev in store.values():
                if isinstance(dev, dict) and isinstance(dev.get('children'), list):
                    before = len(dev['children'])
                    dev['children'] = [
                        c for c in dev['children'] if not (
                            isinstance(c, dict) and
                            str(c.get('school_code') or '').strip().upper()
                            == code_up)]
                    n += before - len(dev['children'])
            return n
        _purge(_MSG_LOCK, [MESSAGES_FILE, MESSAGES_SEQ_FLOOR_FILE,
                           PARENT_DEVICES_FILE], _parent_children)

        # 3) Versions des paiements (verrou du module payment_sync)
        import payment_sync as _ps
        with _ps._locked(_ps._VERSIONS_LOCK_FILE):
            _purge(threading.RLock(), [_ps.PAYMENT_VERSIONS_FILE])

        # 4) Appareils de confiance, coupures d'accès, enseignants
        _purge(_ReentrantFileLock(os.path.join(DATA_DIR, "device_auth.lock")),
               [os.path.join(DATA_DIR, "device_auth.json")])
        _purge(_ReentrantFileLock(os.path.join(DATA_DIR, "access_cuts.lock")),
               [os.path.join(DATA_DIR, "access_cuts.json")])
        if os.path.isdir(exams_dir):
            exams_lock = _ReentrantFileLock(os.path.join(exams_dir, "exams.lock"))
            _purge(exams_lock, [os.path.join(exams_dir, "teachers.json")])
            school_exams = os.path.join(exams_dir, code.lower())
            if os.path.isdir(school_exams):
                report["fichiers"]["exams/" + code.lower()] = 1
                if not dry_run:
                    with exams_lock:
                        shutil.rmtree(school_exams)

        if not dry_run:
            logger.warning("🗑️ École supprimée définitivement : %s — %s",
                           code_up, report)
        return jsonify({"ok": True, **report}), 200
    except Exception as e:
        logger.exception("Erreur admin_delete_school")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/list_deleted_schools', methods=['POST'])
def admin_list_deleted_schools():
    data = request.get_json(silent=True) or {}
    if not _pw_equal(data.get('admin_password'), ADMIN_PASSWORD):
        return jsonify({"error": "Accès refusé"}), 401
    return jsonify({"deleted": _load_json(DELETED_SCHOOLS_FILE, {})}), 200


_sync_orphan_schools()


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=10000)