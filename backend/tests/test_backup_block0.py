"""BLOCCO 0 backup MongoDB: dump reale, esclusioni, rotazione 7+4, copia esterna (rclone finto), avvisi Telegram,
errore senza password, prova di ripristino in argus_restore_test poi cancellato, Stato sistema.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_backup_block0.py"""
import asyncio
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import db_backup  # noqa: E402
import telegram_notifier  # noqa: E402

SRC = "argus_bk_src_test"
CHK = "argus_bk_chk_test"
sent: list = []

RCLONE_SHIM = """#!/bin/bash
# rclone finto: 'fake:PERCORSO' -> cartella locale $FAKE_REMOTE_ROOT/PERCORSO
[ -n "$FAKE_RCLONE_FAIL" ] && { echo "boom remoto" >&2; exit 1; }
map() { echo "$FAKE_REMOTE_ROOT/${1#fake:}"; }
cmd=$1; shift
case $cmd in
  copyto) mkdir -p "$(dirname "$(map "$2")")"; cp "$1" "$(map "$2")";;
  lsf) ls -1 "$(map "$1")" 2>/dev/null;;
  deletefile) rm -f "$(map "$1")";;
esac
"""


async def fake_send(_db, text, *a, **k):
    sent.append(text)
    return {"success": True}


async def main():
    url = os.environ["MONGO_URL"]
    client = AsyncIOMotorClient(url)
    src = client[SRC]
    await client.drop_database(SRC)
    await src.users.insert_many([{"id": f"u{i}"} for i in range(3)])
    await src.clients.insert_many([{"id": f"c{i}"} for i in range(2)])
    await src.alerts.insert_many([{"id": f"a{i}"} for i in range(5)])
    await src.ai_cache.insert_many([{"_id": f"k{i}"} for i in range(4)])
    await src.sessions.insert_one({"t": 1})
    tmp = Path(tempfile.mkdtemp(prefix="argus-bk-test-"))
    shim = tmp / "bin"
    shim.mkdir()
    (shim / "rclone").write_text(RCLONE_SHIM)
    (shim / "rclone").chmod((shim / "rclone").stat().st_mode | stat.S_IEXEC)
    os.environ.update(DB_NAME=SRC, BACKUP_DIR=str(tmp / "bk"), FAKE_REMOTE_ROOT=str(tmp / "remote"))
    os.environ.pop("BACKUP_RCLONE_REMOTE", None)
    os.environ.pop("BACKUP_EXCLUDE", None)
    telegram_notifier.send_telegram_text = fake_send
    ok = 0

    # 1. dump reale senza destinazione esterna: riuscito ma con AVVISO (non silenzioso)
    sent.clear()
    r = await db_backup.run_backup(src, now=datetime(2026, 12, 9, 2, 30))
    f = tmp / "bk" / "daily" / r["file"]
    assert r["ok"] and f.exists() and r["size_bytes"] > 0 and "NON configurata" in (r["warning"] or "")
    assert len(sent) == 1 and "riuscito con avviso" in sent[0] and "NON configurata" in sent[0], sent
    assert not list(Path(tempfile.gettempdir()).glob("argus-bk-*.yaml")), "file con l'URI Mongo non cancellato"
    ok += 1
    print(f"1. dump {r['file']} {db_backup.human(r['size_bytes'])}, avviso destinazione mancante su Telegram OK")

    # 2. esclusioni: ai_cache e sessions non sono nel backup, il resto si'
    p = await asyncio.create_subprocess_exec("mongorestore", f"--uri={url}", f"--archive={f}", "--gzip", "--quiet",
                                             f"--nsFrom={SRC}.*", f"--nsTo={CHK}.*")
    await p.wait()
    names = set(await client[CHK].list_collection_names())
    await client.drop_database(CHK)
    assert {"users", "clients", "alerts"} <= names and not ({"ai_cache", "sessions"} & names), names
    ok += 1
    print("2. ai_cache e sessions esclusi, collezioni principali presenti OK")

    # 3. rotazione: 7 giornalieri; la domenica anche settimanale (max 4)
    daily = tmp / "bk" / "daily"
    for d in range(1, 10):
        (daily / f"argus-202611{d:02d}-0230.archive.gz").write_bytes(b"x")
    wk = tmp / "bk" / "weekly"
    wk.mkdir(parents=True, exist_ok=True)
    for d in range(1, 6):
        (wk / f"argus-202610{d:02d}-0230.archive.gz").write_bytes(b"x")
    os.environ["BACKUP_RCLONE_REMOTE"] = "fake:argus/prod"
    os.environ["PATH"] = f"{shim}:{os.environ['PATH']}"
    _real_tool = db_backup.tool
    db_backup.tool = lambda n: str(shim / "rclone") if n == "rclone" else _real_tool(n)
    sent.clear()
    r2 = await db_backup.run_backup(src, now=datetime(2026, 12, 13, 2, 30))  # domenica
    assert len(list(daily.glob("*.archive.gz"))) == 7 and len(list(wk.glob("*.archive.gz"))) == 4
    assert (daily / r2["file"]).exists() and (wk / r2["file"]).exists()
    ok += 1
    print("3. rotazione locale 7 giornalieri + 4 settimanali OK")

    # 4. copia esterna con rclone: file presenti in remoto, nessun avviso
    rem = tmp / "remote" / "argus" / "prod"
    assert r2["remote_ok"] and (rem / "daily" / r2["file"]).exists() and (rem / "weekly" / r2["file"]).exists()
    assert len(sent) == 1 and "✅" in sent[0] and "fake:argus/prod" in sent[0], sent
    for d in range(1, 10):
        (rem / "daily" / f"argus-202610{d:02d}-0230.archive.gz").write_bytes(b"x")
    (rem / "daily" / "altro-file-non-nostro.txt").write_text("x")
    await db_backup.run_backup(src, now=datetime(2026, 12, 14, 2, 30))
    remote_daily = sorted(x.name for x in (rem / "daily").iterdir())
    assert "altro-file-non-nostro.txt" in remote_daily and len([n for n in remote_daily if n.startswith("argus-")]) == 7
    ok += 1
    print("4. copia esterna rclone + rotazione remota (solo i nostri file) OK")

    # 5. copia esterna fallita: backup locale ok ma avviso esplicito
    os.environ["FAKE_RCLONE_FAIL"] = "1"
    sent.clear()
    r3 = await db_backup.run_backup(src, now=datetime(2026, 12, 15, 2, 30))
    os.environ.pop("FAKE_RCLONE_FAIL")
    assert r3["ok"] and r3["remote_ok"] is False and "boom remoto" in r3["warning"] and "⚠️" in sent[0]
    ok += 1
    print("5. copia esterna fallita -> avviso con motivo OK")

    # 6. mongodump fallito: Telegram FALLITO con motivo, senza password
    os.environ["MONGO_URL"] = "mongodb://argus:SegretissimaPW@127.0.0.1:1/?serverSelectionTimeoutMS=300&connectTimeoutMS=300"
    sent.clear()
    r4 = await db_backup.run_backup(src)
    os.environ["MONGO_URL"] = url
    assert not r4["ok"] and "FALLITO" in sent[0] and "SegretissimaPW" not in sent[0] + (r4["error"] or ""), (sent, r4)
    ok += 1
    print("6. dump fallito -> Telegram con motivo, password nascosta OK")

    # 7. prova di ripristino: conteggi uguali, DB temporaneo cancellato
    sent.clear()
    rt = await db_backup.restore_test(src, client)
    users = next(x for x in rt["rows"] if x["coll"] == "users")
    assert rt["ok"] and users == {"coll": "users", "prod": 3, "restored": 3}, rt
    assert db_backup.RESTORE_DB not in await client.list_database_names() and "riuscita" in sent[0]
    ok += 1
    print("7. prova di ripristino: conteggi uguali, argus_restore_test cancellato OK")

    # 8. Stato sistema
    st = await db_backup.status(src)
    assert st["remote_configured"] and not st["stale"] and st["last_ok"]["file"] and st["last_restore_test"]["ok"]
    assert "ai_cache" in st["excluded"]
    ok += 1
    print("8. Stato sistema: ultimo backup, eta', prova di ripristino OK")

    await client.drop_database(SRC)
    shutil.rmtree(tmp)
    print(f"PASS {ok}/8")


asyncio.run(main())
