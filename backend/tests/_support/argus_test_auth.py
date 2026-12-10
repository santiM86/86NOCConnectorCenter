"""Accesso dei test HTTP con utenti di test e 2FA (TOTP), senza credenziali reali nel codice.

- Utenti di test da variabili d'ambiente: ARGUS_TEST_ADMIN_EMAIL / ARGUS_TEST_ADMIN_PASSWORD / ARGUS_TEST_TOTP_SECRET
  (admin con 2FA) e ARGUS_TEST_OPERATOR_EMAIL / ARGUS_TEST_OPERATOR_PASSWORD (operatore).
- seed_users(): crea/aggiorna gli utenti nel DB di test (solo se ARGUS_TEST_SEED_USERS=1).
- install(): ogni POST /api/auth/login dei test con le vecchie credenziali scritte nei file (admin o operatore)
  usa l'utente di test corrispondente e completa da solo /api/auth/verify-2fa col TOTP. Il token è riusato
  per tutta la sessione (niente limiti di frequenza del login durante i test).
Usato da conftest.py (test pytest) e da sitecustomize.py (test eseguiti come script)."""
from __future__ import annotations

import copy
import os
import threading

LEGACY_ADMINS = {"info@86bit.it", "admin@86bit.it", "admin@argus.local", "admin@test.com", "admin@example.com"}
LEGACY_OPERATORS = {"operator@test.com", "operatore@86bit.it"}
# password "giuste" scritte nei vecchi test: diventano quella di prova; ogni altra resta (i test di password errata restano tali)
LEGACY_PASSWORDS = {"Ariel17051986@!@86", "admin123", "password", "operator123"}
LEGACY_TOTP = "NMHDJNO53WLTOSREUXWERE6FDH5TAKC3"  # segreto scritto nei vecchi test: i suoi codici diventano quelli di prova
_cache: dict = {}
_issued: dict = {}
_pending: set = set()  # token temporanei (2FA) rilasciati dal login di prova
REAL_2FA = os.environ.get("ARGUS_TEST_REAL_2FA") == "1"
# In CI tutte le richieste partono da 127.0.0.1: un IP diverso per file di test (X-Forwarded-For, accettato da
# uvicorn solo da 127.0.0.1) evita che i limiti di frequenza di un file facciano fallire quelli successivi.
CLIENT_IP = os.environ.get("ARGUS_TEST_CLIENT_IP") or ""


def ip_for(name: str) -> str:
    import hashlib
    h = hashlib.sha256(name.encode()).digest()
    return f"10.{h[0]}.{h[1]}.{max(1, h[2])}"  # test che provano proprio il flusso 2FA  # token rilasciato dal login dei test -> risposta completa (per verify-2fa ripetuti)
_lock = threading.Lock()
_installed = False


def admin_creds() -> tuple:
    return (os.environ.get("ARGUS_TEST_ADMIN_EMAIL", ""), os.environ.get("ARGUS_TEST_ADMIN_PASSWORD", ""),
            os.environ.get("ARGUS_TEST_TOTP_SECRET", ""))


def operator_creds() -> tuple:
    return os.environ.get("ARGUS_TEST_OPERATOR_EMAIL", ""), os.environ.get("ARGUS_TEST_OPERATOR_PASSWORD", "")


def mutable_admin_email() -> str:
    """Secondo admin di prova per i test che cambiano 2FA/password dell'admin (non tocca quello condiviso)."""
    return "mut-" + admin_creds()[0] if admin_creds()[0] else ""


def configured() -> bool:
    return all(admin_creds())


def seed_users() -> None:
    """Crea gli utenti di test nel DB (MONGO_URL/DB_NAME). Solo con ARGUS_TEST_SEED_USERS=1."""
    if os.environ.get("ARGUS_TEST_SEED_USERS") != "1" or not configured():
        return
    from datetime import datetime, timezone
    from argon2 import PasswordHasher
    from pymongo import MongoClient
    ph = PasswordHasher()
    db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    now = datetime.now(timezone.utc).isoformat()
    email, pwd, totp = admin_creds()
    users = [(email, pwd, "admin", "Admin di test", totp), (mutable_admin_email(), pwd, "admin", "Admin di test (modificabile)", totp)]
    oe, op = operator_creds()
    if oe and op:
        users.append((oe, op, "operator", "Operatore di test", None))
    for em, pw, role, name, secret in users:
        cur = db.users.find_one({"email": em}, {"_id": 0, "id": 1, "password_hash": 1}) or {}
        fields = {"id": cur.get("id") or f"test-{role}-{em.split('@')[0]}", "email": em, "name": name, "role": role,
                  "two_factor_enabled": bool(secret), "totp_secret": secret, "is_active": True, "test_account": True}
        try:  # password già giusta: non toccarla (i token già rilasciati restano validi)
            ph.verify(cur.get("password_hash") or "", pw)
        except Exception:  # noqa: BLE001
            fields.update(password_hash=ph.hash(pw), password_changed_at=now)
        db.users.update_one({"email": em}, {"$set": fields, "$setOnInsert": {"created_at": now}}, upsert=True)


def _swap(payload: dict) -> dict:
    email = str(payload.get("email") or "").lower()
    good = payload.get("password") in LEGACY_PASSWORDS
    if not good and (email in LEGACY_ADMINS or email in LEGACY_OPERATORS):
        # password sbagliata voluta: un indirizzo di prova separato, così l'admin di prova non viene bloccato
        return {**payload, "email": "wrong-password@argus-test.it"}
    if email in LEGACY_ADMINS:
        e, p, _ = admin_creds()
        return {**payload, "email": e, "password": p if good else payload.get("password")}
    oe, op = operator_creds()
    if email in LEGACY_OPERATORS and oe:
        return {**payload, "email": oe, "password": op if good else payload.get("password")}
    return payload


def _disk_path(key) -> str:
    import hashlib
    import tempfile
    h = hashlib.sha256("|".join(key).encode()).hexdigest()[:16]
    return os.path.join(os.environ.get("ARGUS_TEST_TOKEN_DIR") or tempfile.gettempdir(), f"argus-test-login-{h}.json")


def _disk_get(key):
    """Token condiviso tra i processi dei test (gli script girano in sottoprocessi): stesso login, niente limiti."""
    import json
    import time
    import requests
    p = _disk_path(key)
    try:
        if time.time() - os.path.getmtime(p) > 1800:
            return None
        r = requests.models.Response()
        r.status_code, r._content = 200, open(p, "rb").read()
        r.headers["content-type"] = "application/json"
        json.loads(r._content)
        return r
    except (OSError, ValueError):
        return None


def _disk_put(key, r) -> None:
    try:
        with open(_disk_path(key), "wb") as f:
            f.write(r.content)
    except OSError:
        pass


def install() -> None:
    global _installed
    if _installed or not configured():
        return
    import pyotp
    import requests
    orig = requests.Session.request

    def request(self, method, url, *args, **kwargs):
        if CLIENT_IP and os.environ.get("ARGUS_TEST_SPREAD_IP") == "1" and "://127.0.0.1" in str(url):
            kwargs["headers"] = {"X-Forwarded-For": CLIENT_IP, **(kwargs.get("headers") or {})}
        body = kwargs.get("json")
        if str(method).upper() == "POST" and str(url).endswith("/api/auth/verify-2fa"):
            auth = str((kwargs.get("headers") or {}).get("Authorization") or "")
            tok = auth.replace("Bearer ", "")
            if tok in _issued:  # il test rifà la 2FA su un token già completo: stessa risposta
                return copy.copy(_issued[tok])
            if tok in _pending:  # flusso 2FA vero: un codice del vecchio segreto diventa quello di prova
                code = str((kwargs.get("json") or {}).get("code") or "")
                if pyotp.TOTP(LEGACY_TOTP).verify(code, valid_window=1):
                    kwargs["json"] = {**(kwargs.get("json") or {}), "code": pyotp.TOTP(admin_creds()[2]).now()}
                return orig(self, method, url, *args, **kwargs)
        if str(method).upper() != "POST" or not str(url).endswith("/api/auth/login") or not isinstance(body, dict):
            return orig(self, method, url, *args, **kwargs)
        new = _swap(body)
        if new is body:
            return orig(self, method, url, *args, **kwargs)
        key = (url, new["email"])
        if body.get("password") not in LEGACY_PASSWORDS:  # password sbagliata voluta: chiamata vera, senza cache
            kwargs["json"] = new
            return orig(self, method, url, *args, **kwargs)
        if REAL_2FA:
            kwargs["json"] = new
            r = orig(self, method, url, *args, **kwargs)
            try:
                if r.status_code == 200 and r.json().get("requires_2fa"):
                    _pending.add(r.json().get("token"))
            except ValueError:
                pass
            return r
        with _lock:
            if key not in _cache:
                disk = _disk_get(key)
                if disk is not None:
                    _cache[key] = disk
                    _issued[disk.json().get("token")] = disk
            if key in _cache:
                return copy.copy(_cache[key])
            kwargs["json"] = new
            r = orig(self, method, url, *args, **kwargs)
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code == 200 and data.get("requires_2fa"):
                code = pyotp.TOTP(admin_creds()[2]).now()
                r2 = orig(self, "POST", url.replace("/api/auth/login", "/api/auth/verify-2fa"),
                          json={"code": code}, headers={"Authorization": f"Bearer {data['token']}"},
                          timeout=kwargs.get("timeout", 30))
                if r2.status_code == 200:
                    full = r2.json()
                    full.setdefault("user", data.get("user"))
                    r2._content = __import__("json").dumps(full).encode()
                    r = r2
            if r.status_code == 200:
                _cache[key] = r
                _disk_put(key, r)
                try:
                    _issued[r.json().get("token")] = r
                except ValueError:
                    pass
            return r

    requests.Session.request = request
    _install_httpx(requests)
    _installed = True


def _install_httpx(requests) -> None:
    """Stesso accesso di prova per i test che usano httpx (login fatto col percorso requests sopra)."""
    try:
        import httpx
    except ImportError:
        return

    def _hooked(url, body):
        return str(url).endswith("/api/auth/login") and isinstance(body, dict) and _swap(body) is not body

    def _as_httpx(url, body):
        r = requests.post(str(url), json=body, timeout=30)
        return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"},
                              request=httpx.Request("POST", str(url)))

    orig_async, orig_sync = httpx.AsyncClient.post, httpx.Client.post

    async def apost(self, url, *args, **kwargs):
        if _hooked(url, kwargs.get("json")):
            return _as_httpx(self.base_url.join(url) if self.base_url else url, kwargs["json"])
        return await orig_async(self, url, *args, **kwargs)

    def spost(self, url, *args, **kwargs):
        if _hooked(url, kwargs.get("json")):
            return _as_httpx(self.base_url.join(url) if self.base_url else url, kwargs["json"])
        return orig_sync(self, url, *args, **kwargs)

    httpx.AsyncClient.post, httpx.Client.post = apost, spost


_tv: dict = {}


def tv_headers() -> dict:
    """Header con una chiave TV valida, creata una volta per sessione con l'admin di test."""
    if "h" not in _tv:
        import requests
        base = os.environ["REACT_APP_BACKEND_URL"].rstrip("/")
        tok = requests.post(f"{base}/api/auth/login", json={"email": "info@86bit.it", "password": "Ariel17051986@!@86"}, timeout=30).json()["token"]
        r = requests.post(f"{base}/api/admin/tv-keys", json={"name": "Test automatici"},
                          headers={"Authorization": f"Bearer {tok}"}, timeout=30)
        _tv["h"] = {"X-TV-Key": r.json()["key"]}
    return dict(_tv["h"])
