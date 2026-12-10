"""BLOCCO 1a/1c: /api/health pubblico (ok/503, niente dati sensibili) e heartbeat esterno impostabile da pagina (cifrato).
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_health_block1.py"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import engine_heartbeat as eh  # noqa: E402
import health  # noqa: E402
from database import db  # noqa: E402
from routes import system_status as ss  # noqa: E402

URL = "https://hc-ping.com/p32-segreto-0000-1111-2222-abcdef"
ADMIN = {"id": "b1-admin", "email": "b1@test.it", "role": "admin"}
pings: list = []


class Req:
    def __init__(self, b):
        self.b = b

    async def json(self):
        return self.b


class DownDB:
    async def command(self, *a):
        raise RuntimeError("mongo giu'")


async def main():
    ok = 0
    saved_beat = await db.engine_heartbeats.find_one({"_id": "alert_engine"})
    saved_hb = await db.ops_settings.find_one({"_id": "heartbeat"})

    # 1. endpoint pubblico senza login: 200, solo i campi previsti
    async with httpx.AsyncClient() as c:
        r = await c.get("http://127.0.0.1:8001/api/health")
    body = r.json()
    assert r.status_code in (200, 503) and set(body) - {"engine_starting"} == {"ok", "version", "db_ok", "engine_ok", "engine_last_tick_age_s"}, body
    ok += 1
    print(f"1. /api/health pubblico: HTTP {r.status_code} {body} OK")

    # 2. motore fermo da > 5 min (fuori dalla finestra di avvio) -> ok false; DB giu' -> ok false
    health._BOOT = time.monotonic() - 3600
    await db.engine_heartbeats.update_one({"_id": "alert_engine"}, {"$set": {
        "at": (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat()}}, upsert=True)
    h = await health.compute(db)
    assert not h["ok"] and h["db_ok"] and not h["engine_ok"] and h["engine_last_tick_age_s"] >= 420, h
    await db.engine_heartbeats.update_one({"_id": "alert_engine"}, {"$set": {"at": datetime.now(timezone.utc).isoformat()}})
    assert (await health.compute(db))["ok"]
    d = await health.compute(DownDB())
    assert not d["ok"] and not d["db_ok"]
    health._BOOT = time.monotonic()
    await db.engine_heartbeats.update_one({"_id": "alert_engine"}, {"$set": {"at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()}})
    assert (await health.compute(db))["engine_ok"], "nei primi 5 min dall'avvio non deve fallire (deploy)"
    ok += 1
    print("2. motore fermo o DB giu' -> ok:false; appena avviato non fallisce OK")

    # 3. non admin -> 403
    for coro in (ss.system_health({"role": "technician"}), ss.save_heartbeat(Req({"url": URL}), {"role": "client"}),
                 ss.delete_heartbeat({"role": "technician"})):
        try:
            await coro
            raise AssertionError("403 atteso")
        except HTTPException as e:
            assert e.status_code == 403
    ok += 1
    print("3. heartbeat e stato solo admin OK")

    # 4. URL rifiutato non salvato; buono salvato cifrato e mai restituito
    async def fake_ping(url, fail=False):
        pings.append((url, fail))
        return (url == URL), "HTTP 200" if url == URL else "HTTP 404"
    eh.ping_url = fake_ping
    await db.ops_settings.delete_one({"_id": "heartbeat"})
    try:
        await ss.save_heartbeat(Req({"url": "https://hc-ping.com/sbagliato"}), ADMIN)
        raise AssertionError("URL rifiutato salvato")
    except HTTPException as e:
        assert e.status_code == 400
    assert not await db.ops_settings.find_one({"_id": "heartbeat"})
    r = await ss.save_heartbeat(Req({"url": URL}), ADMIN)
    st = await ss.system_health(ADMIN)
    doc = await db.ops_settings.find_one({"_id": "heartbeat"})
    blob = json.dumps([r, st, doc], default=str)
    assert URL not in blob and URL[-6:] in st["heartbeat"]["hint"] and st["heartbeat"]["source"] == "argus"
    ok += 1
    print("4. URL rifiutato non salvato; salvato cifrato, la pagina mostra solo gli ultimi 6 caratteri OK")

    # 5. il leader usa l'URL della pagina: ok -> ping, loop fermi -> /fail
    pings.clear()
    await eh._ping_external([], db)
    await eh._ping_external(["alert_engine"], db)
    assert pings == [(URL, False), (URL, True)], pings
    last = await db.engine_heartbeats.find_one({"_id": "external_ping"})
    assert last["fail_sent"] is True and URL not in json.dumps(last, default=str)
    await ss.delete_heartbeat(ADMIN)
    assert not (await ss.system_health(ADMIN))["heartbeat"]["source"] == "argus"
    ok += 1
    print("5. dead-man switch: ping con l'URL salvato, /fail se il motore e' fermo, rimozione OK")

    if saved_beat:
        await db.engine_heartbeats.replace_one({"_id": "alert_engine"}, saved_beat, upsert=True)
    if saved_hb:
        await db.ops_settings.replace_one({"_id": "heartbeat"}, saved_hb, upsert=True)
    await db.audit_logs.delete_many({"user_email": ADMIN["email"]})
    print(f"PASS {ok}/5")


asyncio.run(main())
