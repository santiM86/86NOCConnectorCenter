import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P0.2 prova allarme (b) + dead man's switch (c). Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_alert_guard_p02.py"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402
import alert_engine as ae  # noqa: E402
import telegram_notifier  # noqa: E402

SENT, PINGS, EMAILS = [], [], []


async def ok_tg(db_, text, chat_id=None, token=None, **k):
    SENT.append(text)
    return {"success": True, "message_id": 1, "chat_id": "x"}


async def ko_tg(db_, text, chat_id=None, token=None, **k):
    SENT.append(text)
    return {"success": False, "error": "bot bloccato"}


async def leftovers():
    return (await db.alerts.count_documents({"client_id": "argus-chain-test"}),
            await db.managed_devices.count_documents({"client_id": "argus-chain-test"}))


async def main():
    import alert_chain_test as act
    import engine_heartbeat as hb
    from deps import notification_service

    async def fake_email(**k):
        EMAILS.append(k)
        return {"email": {"success": True}}
    notification_service.send_notification = fake_email
    orig_cfg = await db.alert_engine_config.find_one({"_id": "global"})
    await db.alert_engine_config.update_one({"_id": "global"}, {"$set": {
        "channels": ["telegram"], "telegram_enabled": True, "telegram_chat_id": "x", "telegram_bot_token": "t",
        "telegram_quiet_enabled": False}}, upsert=True)
    ok = 0
    try:
        # b1. catena funzionante: messaggio partito, alert e device di test cancellati, nessun alert di sistema
        telegram_notifier.send_telegram_text = ok_tg
        run = await act.run_chain_test(db, trigger="test")
        assert run["ok"] and run["steps"] == ["dispositivo_test", "correlazione", "filtro", "telegram"], run
        assert any("PROVA ALLARME" in t for t in SENT), SENT
        assert await leftovers() == (0, 0)
        assert not await db.alerts.find_one({"source_type": "alert_chain_test_failed", "created_at": {"$gte": run["started_at"]}})
        ok += 1
        print("b1. prova allarme: catena completa, Telegram partito, test ripulito OK")

        # b2. Telegram che fallisce: la prova lo scopre, alert di sistema + email agli admin
        telegram_notifier.send_telegram_text = ko_tg
        run = await act.run_chain_test(db, trigger="test")
        assert not run["ok"] and run["failed_step"] == "telegram", run
        sysal = await db.alerts.find_one({"source_type": "alert_chain_test_failed", "created_at": {"$gte": run["started_at"]}})
        assert sysal and sysal["severity"] == "critical"
        assert EMAILS and EMAILS[-1]["recipients"], EMAILS
        assert await leftovers() == (0, 0)
        ok += 1
        print("b2. Telegram KO → prova fallita, alert di sistema critico + email admin OK")

        # b3. Telegram disattivato in configurazione: la prova fallisce (non finge successo)
        await db.alert_engine_config.update_one({"_id": "global"}, {"$set": {"telegram_enabled": False}})
        run = await act.run_chain_test(db, trigger="test")
        assert not run["ok"] and run["failed_step"] == "telegram", run
        await db.alert_engine_config.update_one({"_id": "global"}, {"$set": {"telegram_enabled": True}})
        ok += 1
        print("b3. Telegram disattivato → la prova fallisce OK")

        # c. dead man's switch
        telegram_notifier.send_telegram_text = ok_tg
        os.environ["HEALTHCHECK_PING_URL"] = "https://hc.example/abc"

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url):
                PINGS.append(url)
        import httpx
        httpx.AsyncClient = FakeClient
        now = datetime.now(timezone.utc)
        await db.engine_heartbeats.delete_many({})
        await db.managed_agents.insert_one({"id": "hb-test-agent", "client_id": "hb-test", "last_heartbeat_at": now.isoformat()})
        hb._last_write.clear()
        for n in hb.LOOPS:
            await hb.beat(db, n)
        SENT.clear()
        assert await hb.check_tick(db, now) == [] and SENT == [] and PINGS[-1] == "https://hc.example/abc"
        ok += 1
        print("c1. loop che battono → nessun messaggio, ping esterno OK")

        later = now + timedelta(minutes=11)
        await db.managed_agents.update_one({"id": "hb-test-agent"}, {"$set": {"last_heartbeat_at": later.isoformat()}})
        assert set(await hb.check_tick(db, later)) == set(hb.LOOPS)
        assert len(SENT) == 1 and "motore alert fermo" in SENT[0] and PINGS[-1].endswith("/fail"), (SENT, PINGS)
        await hb.check_tick(db, later + timedelta(minutes=5))
        assert len(SENT) == 1, "messaggio 'fermo' ripetuto a ogni controllo"
        ok += 1
        print("c2. nessun battito da 10 min → UN messaggio 'motore alert fermo' + ping /fail OK")

        for n in hb.LOOPS:
            await db.engine_heartbeats.update_one({"_id": n}, {"$set": {"at": (later + timedelta(minutes=6)).isoformat()}})
        assert await hb.check_tick(db, later + timedelta(minutes=7)) == []
        assert len(SENT) == 2 and "ripartito" in SENT[1]
        ok += 1
        print("c3. loop ripartiti → messaggio 'ripartito' OK")

        await db.managed_agents.delete_many({"id": "hb-test-agent"})
        await db.engine_heartbeats.delete_many({"_id": "agent_poll"})
        assert "agent_poll" not in await hb.stale_loops(db, later + timedelta(minutes=7))
        os.environ["HEALTHCHECK_PING_URL"] = ""
        n = len(PINGS)
        await hb.check_tick(db, later + timedelta(minutes=8))
        assert len(PINGS) == n
        ok += 1
        print("c4. nessun Agent collegato → poll Agent non controllato; URL vuoto → nessun ping OK")
    finally:
        await db.alerts.delete_many({"source_type": "alert_chain_test_failed", "client_id": None, "title": "ARGUS: prova allarme FALLITA"})
        await db.alert_chain_tests.delete_many({"trigger": "test"})
        await db.managed_agents.delete_many({"id": "hb-test-agent"})
        await db.engine_heartbeats.delete_many({})
        if orig_cfg:
            await db.alert_engine_config.replace_one({"_id": "global"}, orig_cfg)
        else:
            await db.alert_engine_config.delete_one({"_id": "global"})
    print(f"PASS {ok}/7")


asyncio.run(main())
