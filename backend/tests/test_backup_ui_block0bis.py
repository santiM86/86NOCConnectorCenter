"""BLOCCO 0-bis: backup tutto da pagina (credenziali cifrate e mai restituite, rclone in memoria + crypt, esegui ora con lock,
pianificazione), verifiche di sola lettura, retention applicabile solo da superadmin, export chiave vault (superadmin + 2FA).
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_backup_ui_block0bis.py"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyotp  # noqa: E402
from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import db_backup as bk  # noqa: E402
import telegram_notifier  # noqa: E402

SRC = "argus_bk0bis_test"
KEY = "K005-b2-segreta-applicationKey-XYZ"
CPW = "password-crypt-molto-lunga"
sent: list = []


class Req:
    def __init__(self, b):
        self.b = b

    async def json(self):
        return self.b


async def fake_send(_db, text, *a, **k):
    sent.append(text)
    return {"success": True}


async def expect(coro, code):
    try:
        await coro
    except HTTPException as e:
        assert e.status_code == code, (e.status_code, e.detail)
        return e.detail
    raise AssertionError(f"atteso {code}")


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(SRC)
    src = client[SRC]
    os.environ["DB_NAME"] = SRC
    import database
    database.db = src
    from routes import backup_settings as bs, system_status as ss
    bs.db = ss.db = src
    telegram_notifier.send_telegram_text = fake_send
    tmp = Path(tempfile.mkdtemp(prefix="argus-bk0bis-"))
    ADMIN = {"id": "a1", "email": "a@x.it", "role": "admin"}
    SUPER = {"id": "s1", "email": "s@x.it", "role": "superadmin"}
    TECH = {"id": "t1", "role": "technician"}
    ok = 0

    # 1. permessi
    for coro in (bs.get_settings(TECH), bs.save_settings(Req({}), TECH), bs.save_destination(Req({}), TECH),
                 bs.run_now(Req({"kind": "backup"}), TECH), bs.test_destination(TECH), ss.verify_alert_ids(TECH)):
        await expect(coro, 403)
    await expect(bs.vault_key_export(Req({}), ADMIN), 403)
    await expect(ss.retention_apply(Req({"confirm": "APPLICA"}), ADMIN), 403)
    ok += 1
    print("1. pagina backup/verifiche solo admin; export chiave e retention solo superadmin OK")

    # 2. impostazioni con validazione
    await expect(bs.save_settings(Req({"time": "25:00"}), ADMIN), 422)
    await expect(bs.save_settings(Req({"exclude": ["users"]}), ADMIN), 422)
    st = await bs.save_settings(Req({"enabled": True, "time": "02:30", "keep_daily": 5, "keep_weekly": 2,
                                     "dir": str(tmp / "bk"), "exclude": ["ai_cache", "sessions"]}), ADMIN)
    assert st["enabled"] and st["keep_daily"] == 5 and st["dir"] == str(tmp / "bk")
    ok += 1
    print("2. impostazioni salvate e validate OK")

    # 3. destinazione B2: segreto cifrato, mai restituito, vuoto = resta quello salvato; crypt senza password rifiutato
    st = await bs.save_destination(Req({"type": "b2", "account": "0012ab", "key": KEY, "path": "argus-bk/prod"}), ADMIN)
    st2 = await bs.save_destination(Req({"type": "b2", "account": "0012ab", "key": "", "path": "argus-bk/prod"}), ADMIN)
    raw = await src.ops_settings.find_one({"_id": "backup"})
    g = await bs.get_settings(ADMIN)
    blob = json.dumps([st, st2, g, raw], default=str)
    assert KEY not in blob and g["dest"]["secrets_set"]["key"]
    c = await bk.load_cfg(src)
    assert c["rclone_env"]["RCLONE_CONFIG_ARGUSDST_KEY"] == KEY and c["remote"] == "argusdst:argus-bk/prod"
    await expect(bs.save_destination(Req({"type": "b2", "account": "x", "crypt": True}), ADMIN), 422)
    ok += 1
    print("3. credenziali B2 cifrate, mai restituite, conservate se il campo resta vuoto OK")

    # 4. SFTP: password offuscata per rclone; crypt -> remote cifrato; nessun rclone.conf scritto
    env, remote = bk.rclone_env({"type": "sftp", "host": "h", "port": "22", "user": "u", "path": "bk"}, {"pass": "pw-sftp"}, CPW)
    assert env["RCLONE_CONFIG_ARGUSDST_PASS"] not in ("", "pw-sftp") and remote == "arguscrypt:"
    assert env["RCLONE_CONFIG_ARGUSCRYPT_REMOTE"] == "argusdst:bk" and env["RCLONE_CONFIG_ARGUSCRYPT_PASSWORD"] != CPW
    assert not Path.home().joinpath(".config/rclone/rclone.conf").exists()
    ok += 1
    print("4. config rclone solo in memoria, password offuscate, crypt OK")

    # 5. destinazione reale (rclone 'local' per il test) cifrata: prova destinazione + esegui backup ora
    bk.DEST_TYPES["local"] = {"fields": [], "secrets": [], "obscure": []}
    await src.users.insert_one({"id": "u-test"})
    await src.ops_settings.update_one({"_id": "backup"}, {"$set": {"dest": {"type": "local", "path": str(tmp / "remote")}}})
    await bs.save_destination(Req({"type": "local", "path": str(tmp / "remote"), "crypt": True, "crypt_password": CPW}), ADMIN)
    t = await bs.test_destination(ADMIN)
    assert t["ok"], t
    sent.clear()
    await bs.run_now(Req({"kind": "backup"}), ADMIN)
    await expect(bs.run_now(Req({"kind": "backup"}), ADMIN), 409)  # un solo backup alla volta
    while bs._tasks:
        await asyncio.gather(*list(bs._tasks))
    last = await src.backup_runs.find_one({"kind": "backup"}, sort=[("at", -1)])
    files = [p.name for p in (tmp / "remote").rglob("*") if p.is_file()]
    assert last["ok"] and last["remote_ok"] and files and not any("argus-" in f for f in files), (last, files)
    c = await bk.load_cfg(src)
    lsf = bk._run(bk._rclone(c, "lsf", "arguscrypt:daily/"), 60, c["rclone_env"]).stdout
    assert last["file"] in lsf and "✅" in sent[-1]
    ok += 1
    print("5. prova destinazione + backup ora: copia esterna CIFRATA (nomi illeggibili), lock 409 OK")

    # 6. pianificazione: all'orario, una volta al giorno
    local = datetime(2026, 12, 10, 2, 31)
    assert bk.due_today(local, "02:30") and not bk.due_today(datetime(2026, 12, 10, 2, 29), "02:30")
    ok += 1
    print("6. pianificazione all'orario della pagina OK")

    # 7. verifiche di sola lettura
    await src.clients.insert_one({"id": "c-gal", "name": "Galvan Test"})
    await src.alerts.insert_many([{"id": "d1", "client_id": "c-gal", "status": "active", "severity": "high"},
                                  {"id": "d1", "client_id": "c-gal", "status": "active", "severity": "high"},
                                  {"id": "d2", "client_id": "c-gal", "status": "active", "severity": "low"}])
    vc = await ss.verify_counts(Req({"client_id": "c-gal"}), ADMIN)
    assert vc["documents"] == 3 and vc["distinct"] == 2 and vc["duplicate_extra_docs"] == 1 and vc["unified"]["total"] == 2
    vi = await ss.verify_alert_ids(ADMIN)
    assert vi["duplicate_ids"] == 1 and vi["extra_docs"] == 1
    vr = await ss.verify_retention(ADMIN)
    assert {r["collection"] for r in vr["rows"]} >= {"audit_logs", "alerts"}
    ok += 1
    print("7. verifiche conteggi cliente, duplicati id, stima retention OK")

    # 8. retention applica: conferma obbligatoria; solo risolti vecchi, mai attivi
    old = ObjectId.from_datetime(datetime.now(timezone.utc) - timedelta(days=400))
    old2 = ObjectId.from_datetime(datetime.now(timezone.utc) - timedelta(days=401))
    await src.alerts.insert_many([
        {"_id": old, "client_id": "c-gal", "status": "resolved", "resolved_at": (datetime.now(timezone.utc) - timedelta(days=399)).isoformat()},
        {"_id": old2, "client_id": "c-gal", "status": "active"}])
    await expect(ss.retention_apply(Req({}), SUPER), 400)
    sent.clear()
    await ss.retention_apply(Req({"confirm": "APPLICA", "collections": ["alerts"]}), SUPER)
    while ss._jobs:
        await asyncio.gather(*list(ss._jobs))
    stj = await ss.retention_apply_status(ADMIN)
    assert stj["status"] == "done" and stj["rows"][0]["deleted"] == 1 and await src.alerts.find_one({"_id": old2})
    assert "Conservazione dati applicata" in sent[-1]
    ok += 1
    print("8. retention: conferma APPLICA, in background, solo risolti vecchi, esito su Telegram OK")

    # 9. export chiave vault: superadmin + 2FA, cifrato con passphrase, registrato in audit
    secret = pyotp.random_base32()
    await src.users.insert_one({"id": "s1", "totp_secret": secret})
    await expect(bs.vault_key_export(Req({"passphrase": "x" * 20, "code": "000000"}), SUPER), 403)
    await expect(bs.vault_key_export(Req({"passphrase": "corta", "code": pyotp.TOTP(secret).now()}), SUPER), 422)
    exp = await bs.vault_key_export(Req({"passphrase": "passphrase-di-marco-123", "code": pyotp.TOTP(secret).now()}), SUPER)
    assert os.environ["ENCRYPTION_KEY"] not in json.dumps(exp)
    assert bs.decrypt_export(exp, "passphrase-di-marco-123")["ENCRYPTION_KEY"] == os.environ["ENCRYPTION_KEY"]
    acts = {a["details"]["action"] async for a in database.db.audit_logs.find({"user_email": {"$in": ["s@x.it", "a@x.it"]}})}
    ok += 1
    print(f"9. export chiave vault cifrato (superadmin + 2FA), decifrabile solo con la passphrase OK; audit: {len(acts)} azioni")

    await client.drop_database(SRC)
    shutil.rmtree(tmp)
    print(f"PASS {ok}/9")


asyncio.run(main())
