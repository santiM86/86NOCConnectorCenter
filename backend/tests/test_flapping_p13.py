import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.3 flapping: N cicli OK prima di risolvere, riapertura entro 15 min senza Telegram. Esegui: cd /app/backend && python tests/test_flapping_p13.py"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
import alert_engine as ae  # noqa: E402
from database import db  # noqa: E402

CID = f"test-flap-{uuid.uuid4().hex[:6]}"
IP = "10.67.0.10"
SENT = {"alert": 0, "recovery": 0}


async def _fake_dispatch(db_, cfg, alert):
    SENT["alert"] += 1


async def _fake_recovery(db_, cfg, rec):
    SENT["recovery"] += 1


async def poll(reachable, ts=None):
    ts = ts or datetime.now(timezone.utc).isoformat()
    await db.device_poll_status.update_one({"client_id": CID, "device_ip": IP},
        {"$set": {"reachable": reachable, "monitor_type": "ping", "last_ping_at": ts, "last_poll": ts}}, upsert=True)
    await db.managed_devices.update_one({"id": f"{CID}-srv"}, {"$set": {"consecutive_ping_failures": 0 if reachable else 5}})
    return ts


async def active():
    return await db.alerts.find({"client_id": CID, "device_ip": IP, "status": "active"}, {"_id": 0}).to_list(10)


async def main():
    ae._dispatch_notification = _fake_dispatch
    ae._emit_recovery_notice = _fake_recovery
    cfg = await ae.get_config(db)
    ok = 0
    try:
        await db.clients.insert_one({"id": CID, "name": "TEST FLAP"})
        await db.managed_devices.insert_one({"id": f"{CID}-srv", "client_id": CID, "ip": IP, "ip_address": IP,
                                             "name": "SRV-FLAP", "device_type": "server", "is_vital": True})
        await poll(False)
        await ae.run_vital_watchdog(db, cfg)
        a = await active()
        assert len(a) == 1 and SENT["alert"] == 1, (a, SENT)
        aid = a[0]["id"]
        ok += 1
        print("1. device giu' → un alert e un Telegram OK")

        # 2. torna su: resta attivo per 2 cicli OK, si risolve al 3°; lo stesso poll ripetuto non conta
        ts = await poll(True)
        await ae.run_vital_watchdog(db, cfg)
        await ae.run_vital_watchdog(db, cfg)
        assert [x["id"] for x in await active()] == [aid], "1 poll OK (ripetuto) non deve risolvere"
        await poll(True)
        await ae.run_vital_watchdog(db, cfg)
        assert [x["id"] for x in await active()] == [aid] and SENT["recovery"] == 0, "2 cicli OK non bastano"
        await poll(True)
        await ae.run_vital_watchdog(db, cfg)
        assert await active() == [] and SENT["recovery"] == 1, SENT
        assert ts
        ok += 1
        print("2. risolto solo al 3° ciclo OK consecutivo (poll ripetuto non conta) OK")

        # 3. ricade entro 15 min → riapre lo STESSO alert, nessun nuovo Telegram
        await poll(False)
        await ae.run_vital_watchdog(db, cfg)
        a = await active()
        assert [x["id"] for x in a] == [aid], a
        assert a[0].get("reopened_count") == 1 and a[0].get("resolved_at") is None, a[0]
        assert SENT["alert"] == 1, SENT
        assert await db.alerts.count_documents({"client_id": CID, "device_ip": IP, "source_type": {"$regex": "^corr_"}}) == 1
        ok += 1
        print("3. ricaduta entro 15 min → stesso alert riaperto, nessun Telegram OK")

        # 4. OK, OK, giu', OK: il contatore riparte; poi 3 OK → risolto senza secondo messaggio di rientro
        await poll(True); await ae.run_vital_watchdog(db, cfg)
        await poll(True); await ae.run_vital_watchdog(db, cfg)
        await poll(False); await ae.run_vital_watchdog(db, cfg)
        await poll(True); await ae.run_vital_watchdog(db, cfg)
        await poll(True); await ae.run_vital_watchdog(db, cfg)
        assert [x["id"] for x in await active()] == [aid], "contatore OK non azzerato dal down"
        await poll(True); await ae.run_vital_watchdog(db, cfg)
        assert await active() == [] and SENT["recovery"] == 1 and SENT["alert"] == 1, SENT
        ok += 1
        print("4. down interrompe i cicli OK; rientro dopo flapping senza secondo Telegram OK")

        # 5. ricaduta OLTRE la finestra → nuovo alert con Telegram normale
        old = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        await db.vital_offline_state.update_one({"client_id": CID, "ip": IP}, {"$set": {"recovered_at": old}})
        await poll(False)
        await ae.run_vital_watchdog(db, cfg)
        a = await active()
        assert len(a) == 1 and a[0]["id"] != aid and SENT["alert"] == 2, (a, SENT)
        assert ae.DEFAULT_CONFIG.get("recovery_ok_cycles") == 3 and ae.DEFAULT_CONFIG.get("reopen_window_minutes") == 15
        ok += 1
        print("5. ricaduta dopo 15 min → nuovo alert con Telegram OK")

        # 6. il messaggio Telegram di un alert rientrato resta finche' la finestra di riapertura non scade
        import telegram_batcher
        import telegram_notifier
        deleted = []

        async def _fake_delete(db_, chat_id, message_id, token=None):
            deleted.append(message_id)
            return True
        telegram_notifier.delete_telegram_message = _fake_delete
        mid = f"{CID}-msg"
        sent = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        await db.telegram_messages.insert_one({"id": mid, "chat_id": "x", "message_id": mid, "sent_at": sent,
                                               "deleted": False, "kind": "alert", "alert_ids": [aid]})
        await db.alerts.update_one({"id": aid}, {"$set": {"resolved_at": (datetime.now(timezone.utc) - timedelta(minutes=12)).isoformat()}})
        await telegram_batcher.autodelete_resolved(db)
        assert mid not in deleted, "cancellato prima della fine della finestra di riapertura"
        await db.alerts.update_one({"id": aid}, {"$set": {"resolved_at": (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()}})
        await telegram_batcher.autodelete_resolved(db)
        # dal BLOCCO T (predefinito "solo le risposte") la scheda principale resta anche dopo la finestra
        assert mid not in deleted
        ok += 1
        print("6. messaggio Telegram tenuto 15 min dopo il rientro, poi cancellato OK")
    finally:
        await db.telegram_messages.delete_many({"id": f"{CID}-msg"})
        for c in ("managed_devices", "device_poll_status", "alerts", "vital_offline_state"):
            await db[c].delete_many({"client_id": CID})
        await db.clients.delete_many({"id": CID})
    print(f"PASS {ok}/6")


asyncio.run(main())
