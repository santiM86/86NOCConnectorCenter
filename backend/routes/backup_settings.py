"""BLOCCO 0-bis Impostazioni > Backup (solo admin; export chiave vault solo superadmin + 2FA).
Credenziali della destinazione e password di cifratura: cifrate con security.py, mai restituite."""
import asyncio
import base64
import json
import os
import re
import secrets as _secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from motor.motor_asyncio import AsyncIOMotorClient

import db_backup as bk
from audit import AuditAction
from database import db
from deps import audit_logger, get_current_user

router = APIRouter(prefix="/api/admin/backup", tags=["backup-settings"])
_TIME_RX = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_COLL_RX = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_tasks: set = set()


def _admin(u: dict) -> None:
    if u.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Solo admin")


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = None
    if not isinstance(b, dict):
        raise HTTPException(status_code=400, detail="Richiesta non valida")
    return b


async def _audit(u: dict, details: dict) -> None:
    await audit_logger.log(AuditAction.SYSTEM_SETTINGS_CHANGE, user_id=u.get("id"), user_email=u.get("email"),
                           ip_address=u.get("_request_ip"), resource_type="backup_settings", details=details)


def _public(st: dict) -> dict:
    """Impostazioni senza segreti: per ogni segreto solo 'configurato si'/no'."""
    c = bk.cfg()
    dest = st.get("dest") or {}
    sec_names = bk.DEST_TYPES.get(dest.get("type"), {}).get("secrets", [])
    return {
        "enabled": bool(st.get("enabled")), "time": st.get("time") or "02:30",
        "keep_daily": st.get("keep_daily", c["keep_daily"]), "keep_weekly": st.get("keep_weekly", c["keep_weekly"]),
        "exclude": st.get("exclude", c["exclude"]), "exclude_default": bk.EXCLUDE_DEFAULT,
        "dir": st.get("dir") or str(c["dir"]),
        "dest": {**{k: v for k, v in dest.items()}, "secrets_set": {s: bool(st.get("dest_secrets_enc")) for s in sec_names}} if dest else None,
        "crypt": bool(st.get("crypt")), "crypt_password_set": bool(st.get("crypt_password_enc")),
        "dest_types": {k: {"fields": v["fields"], "secrets": v["secrets"]} for k, v in bk.DEST_TYPES.items()},
        "updated_by": st.get("updated_by"), "updated_at": st.get("updated_at"),
    }


PROJECT_DIR = Path(__file__).resolve().parent.parent.parent
_SYSTEM = ("/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/run", "/sbin", "/sys",
           "/usr", "/var", "/var/lib", "/var/log", "/tmp", "/home", "/opt", "/srv", "/mnt", "/media")


def _check_dir(d: str) -> str:
    """Cartella dedicata ai backup: no percorsi di sistema, no la home o il progetto stessi (ok <progetto>/backups).
    chmod 700 SOLO se la cartella viene creata ora: mai sui permessi di una cartella esistente."""
    if not d.startswith("/") or ".." in d.split("/") or len(d) > 200:
        raise HTTPException(status_code=422, detail="Cartella non valida (percorso assoluto)")
    p = Path(d).resolve()
    home = Path.home().resolve()
    forbidden = {Path(x) for x in _SYSTEM} | {home, PROJECT_DIR, PROJECT_DIR / "backend", PROJECT_DIR / "frontend"}
    inside_code = PROJECT_DIR in p.parents and p != PROJECT_DIR / "backups" and PROJECT_DIR / "backups" not in p.parents
    if p in forbidden or len(p.parts) < 3 or inside_code:
        raise HTTPException(status_code=422, detail="Cartella non ammessa: usare una cartella dedicata ai backup (es. <progetto>/backups)")
    try:
        if not p.exists():
            p.mkdir(parents=True)
            os.chmod(p, 0o700)
        elif not p.is_dir() or not os.access(p, os.W_OK):
            raise HTTPException(status_code=422, detail="Cartella esistente non scrivibile")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"Cartella non utilizzabile: {type(e).__name__}")
    return str(p)


@router.get("/settings")
async def get_settings(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    return {**_public(await bk.load_settings(db)), "tools": await asyncio.to_thread(bk.tool_versions)}


@router.put("/settings")
async def save_settings(request: Request, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    b = await _body(request)
    upd: dict = {}
    if "enabled" in b:
        upd["enabled"] = bool(b["enabled"])
    if "time" in b:
        if not _TIME_RX.match(str(b["time"])):
            raise HTTPException(status_code=422, detail="Orario non valido (HH:MM)")
        upd["time"] = b["time"]
    for k, lo, hi in (("keep_daily", 1, 60), ("keep_weekly", 0, 52)):
        if k in b:
            try:
                v = int(b[k])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"{k} non valido")
            if not lo <= v <= hi:
                raise HTTPException(status_code=422, detail=f"{k} fuori intervallo ({lo}-{hi})")
            upd[k] = v
    if "exclude" in b:
        ex = [str(x).strip() for x in (b["exclude"] or []) if str(x).strip()]
        if any(not _COLL_RX.match(x) for x in ex) or {"users", "clients", "alerts", "vault_credentials"} & set(ex):
            raise HTTPException(status_code=422, detail="Collezioni escluse non valide (le principali non si possono escludere)")
        upd["exclude"] = ex
    if "dir" in b:
        upd["dir"] = _check_dir(str(b["dir"]).strip())
    upd.update(updated_by=current_user.get("email"), updated_at=datetime.now(timezone.utc).isoformat())
    await db.ops_settings.update_one({"_id": "backup"}, {"$set": upd}, upsert=True)
    await _audit(current_user, {"action": "backup_settings_saved", **{k: v for k, v in upd.items() if k != "updated_by"}})
    return _public(await bk.load_settings(db))


@router.put("/destination")
async def save_destination(request: Request, current_user: dict = Depends(get_current_user)):
    """Destinazione rclone + cifratura. Un segreto lasciato vuoto mantiene quello gia' salvato."""
    _admin(current_user)
    from security import security_manager
    b = await _body(request)
    t = b.get("type")
    if t not in bk.DEST_TYPES:
        raise HTTPException(status_code=422, detail="Tipo destinazione non supportato (b2, s3, sftp, webdav)")
    spec = bk.DEST_TYPES[t]
    st = await bk.load_settings(db)
    dest = {"type": t, "path": str(b.get("path") or "").strip()[:200]}
    for f in spec["fields"]:
        v = str(b.get(f) or "").strip()
        if len(v) > 300 or any(c in v for c in "\n\r"):
            raise HTTPException(status_code=422, detail=f"Campo {f} non valido")
        dest[f] = v
    old = {}
    if st.get("dest_secrets_enc") and (st.get("dest") or {}).get("type") == t:
        old = json.loads(security_manager.decrypt_credential(st["dest_secrets_enc"]))
    sec = {f: (str(b.get(f) or "").strip() or old.get(f, "")) for f in spec["secrets"]}
    upd = {"dest": dest, "dest_secrets_enc": security_manager.encrypt_credential(json.dumps(sec)),
           "crypt": bool(b.get("crypt")), "updated_by": current_user.get("email"),
           "updated_at": datetime.now(timezone.utc).isoformat()}
    if b.get("crypt_password"):
        if len(str(b["crypt_password"])) < 12:
            raise HTTPException(status_code=422, detail="Password di cifratura: almeno 12 caratteri")
        upd["crypt_password_enc"] = security_manager.encrypt_credential(str(b["crypt_password"]))
    if upd["crypt"] and not (upd.get("crypt_password_enc") or st.get("crypt_password_enc")):
        raise HTTPException(status_code=422, detail="Per cifrare i backup serve una password")
    await db.ops_settings.update_one({"_id": "backup"}, {"$set": upd}, upsert=True)
    await _audit(current_user, {"action": "backup_destination_saved", "type": t, "crypt": upd["crypt"]})
    return _public(await bk.load_settings(db))


@router.delete("/destination")
async def delete_destination(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    await db.ops_settings.update_one({"_id": "backup"}, {"$unset": {"dest": "", "dest_secrets_enc": "", "crypt": "", "crypt_password_enc": ""}})
    await _audit(current_user, {"action": "backup_destination_removed"})
    return _public(await bk.load_settings(db))


def _probe(c: dict) -> tuple:
    """Scrive, elenca e cancella un file di prova sulla destinazione."""
    import tempfile
    env = c["rclone_env"]
    name = f"argus-test-{_secrets.token_hex(4)}.txt"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("prova ARGUS")
    try:
        r = bk._run(bk._rclone(c, "copyto", f.name, f"{c['remote']}/{name}"), 120, env)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout).strip()[-300:]
        r = bk._run(bk._rclone(c, "lsf", f"{c['remote']}/"), 120, env)
        found = name in r.stdout.split()
        bk._run(bk._rclone(c, "deletefile", f"{c['remote']}/{name}"), 120, env)
        return found, "scrittura, lettura e cancellazione riuscite" if found else "file di prova non trovato"
    finally:
        os.unlink(f.name)


@router.post("/destination/test")
async def test_destination(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    c = await bk.load_cfg(db)
    if not c["rclone_env"]:
        raise HTTPException(status_code=400, detail="Nessuna destinazione configurata")
    if not bk.tool("rclone"):
        raise HTTPException(status_code=400, detail="rclone non installato (lo installa il prossimo deploy)")
    ok, msg = await asyncio.to_thread(_probe, c)
    await _audit(current_user, {"action": "backup_destination_test", "ok": ok})
    return {"ok": ok, "message": msg}


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


@router.post("/run")
async def run_now(request: Request, current_user: dict = Depends(get_current_user)):
    """Esegui backup ora / Prova ripristino ora (in background; esito in pagina e su Telegram)."""
    _admin(current_user)
    kind = (await _body(request)).get("kind")
    if kind not in ("backup", "restore_test"):
        raise HTTPException(status_code=422, detail="kind: backup o restore_test")
    if not await bk.acquire_run(db, kind):
        raise HTTPException(status_code=409, detail="Un backup o una prova di ripristino e' gia' in corso")
    client = AsyncIOMotorClient(os.environ["MONGO_URL"]) if kind == "restore_test" else None
    _spawn(bk.run_acquired(db, kind, client))
    await _audit(current_user, {"action": f"{kind}_started"})
    return {"ok": True, "message": "Avviato: l'esito compare in Stato sistema e su Telegram"}


def _vault_material() -> dict:
    from security import _V2_SALT_PATH
    out = {"ENCRYPTION_KEY": os.environ["ENCRYPTION_KEY"], "created_at": datetime.now(timezone.utc).isoformat()}
    if _V2_SALT_PATH.exists():
        out["encryption_salt_bin_b64"] = base64.b64encode(_V2_SALT_PATH.read_bytes()).decode()
    return out


def encrypt_export(material: dict, passphrase: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    salt, nonce = os.urandom(16), os.urandom(12)
    key = Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(passphrase.encode())
    ct = AESGCM(key).encrypt(nonce, json.dumps(material).encode(), b"argus-vault-key-v1")
    b64 = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return {"format": "argus-vault-key-v1", "kdf": "scrypt-n32768-r8-p1", "cipher": "AES-256-GCM",
            "salt": b64(salt), "nonce": b64(nonce), "ciphertext": b64(ct)}


def decrypt_export(blob: dict, passphrase: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    d = lambda k: base64.b64decode(blob[k])  # noqa: E731
    key = Scrypt(salt=d("salt"), length=32, n=2 ** 15, r=8, p=1).derive(passphrase.encode())
    return json.loads(AESGCM(key).decrypt(d("nonce"), d("ciphertext"), b"argus-vault-key-v1"))


@router.post("/vault-key-export")
async def vault_key_export(request: Request, current_user: dict = Depends(get_current_user)):
    """Chiave del vault cifrata con una passphrase scelta: solo superadmin, con codice 2FA, registrato in audit."""
    if current_user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Solo superadmin")
    from security import security_manager
    b = await _body(request)
    pp, code = str(b.get("passphrase") or ""), str(b.get("code") or "").strip()
    if len(pp) < 16:
        raise HTTPException(status_code=422, detail="Passphrase: almeno 16 caratteri")
    u = await db.users.find_one({"id": current_user.get("id")}, {"totp_secret": 1})
    if not (u and u.get("totp_secret") and security_manager.verify_totp(u["totp_secret"], code)):
        await _audit(current_user, {"action": "vault_key_export_denied"})
        raise HTTPException(status_code=403, detail="Codice 2FA non valido")
    blob = await asyncio.to_thread(encrypt_export, _vault_material(), pp)
    await _audit(current_user, {"action": "vault_key_exported"})
    return blob
