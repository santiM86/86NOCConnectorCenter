import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P0.3 notify_alert_telegram rispetta l'override del cliente. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_telegram_client_override_p03.py"""
import asyncio
import sys
import uuid

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402
import alert_engine as ae  # noqa: E402
import telegram_notifier  # noqa: E402

CID = f"test-ovr-{uuid.uuid4().hex[:6]}"
SENT = []


async def fake_tg(db_, text, chat_id=None, token=None, **k):
    SENT.append(chat_id)
    return {"success": True, "message_id": 1, "chat_id": chat_id}


def alert(sev, n):
    return {"id": f"{CID}-{n}", "client_id": CID, "client_name": "TEST OVR", "device_ip": f"10.66.0.{n}",
            "device_name": f"DEV{n}", "severity": sev, "source_type": "corr_unreachable", "title": f"T{n}", "message": "m"}


async def main():
    telegram_notifier.send_telegram_text = fake_tg
    orig = await db.alert_engine_config.find_one({"_id": "global"})
    await db.alert_engine_config.update_one({"_id": "global"}, {"$set": {
        "channels": ["telegram"], "telegram_enabled": True, "telegram_chat_id": "GLOBAL", "telegram_bot_token": "t",
        "telegram_min_severity": "critical", "telegram_quiet_enabled": False, "telegram_batch_enabled": False}}, upsert=True)
    ok = 0
    try:
        assert await ae.notify_alert_telegram(db, alert("high", 1)) is False and SENT == []
        ok += 1
        print("1. senza override: high sotto soglia globale 'critical' → non inviato OK")

        await db.alert_engine_config.update_one({"_id": f"client:{CID}"}, {"$set": {
            "override_enabled": True, "telegram_min_severity": "high", "telegram_chat_id": "CLIENTE"}}, upsert=True)
        assert await ae.notify_alert_telegram(db, alert("high", 2)) is True and SENT == ["CLIENTE"], SENT
        ok += 1
        print("2. override cliente soglia 'high' + chat dedicata → inviato alla chat del cliente OK")

        await db.alert_engine_config.update_one({"_id": f"client:{CID}"}, {"$set": {"telegram_enabled": False}})
        assert await ae.notify_alert_telegram(db, alert("critical", 3)) is False and len(SENT) == 1
        await db.alert_engine_config.update_one({"_id": f"client:{CID}"}, {"$set": {"telegram_enabled": True, "channels": ["push"]}})
        assert await ae.notify_alert_telegram(db, alert("critical", 4)) is False and len(SENT) == 1
        ok += 1
        print("3. override cliente Telegram disattivato o canale tolto → non inviato OK")

        # 5. raggruppamento attivo: il messaggio raggruppato va alla chat del cliente
        import telegram_batcher
        from datetime import datetime, timedelta, timezone
        await db.alert_engine_config.update_one({"_id": f"client:{CID}"}, {"$set": {
            "channels": ["telegram"], "telegram_batch_enabled": True}})
        assert await ae.notify_alert_telegram(db, {**alert("high", 7), "source_type": "vendor_ups_battery_low"}) == "batched"
        await db.alerts.insert_one({**alert("high", 7), "source_type": "vendor_ups_battery_low", "status": "active"})
        old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        await db.telegram_outbox.update_many({"client_id": CID}, {"$set": {"queued_at": old}})
        await telegram_batcher.flush_outbox(db)
        assert SENT[-1] == "CLIENTE", SENT
        ok += 1
        print("5. messaggi raggruppati del cliente → chat del cliente OK")

        await db.alert_engine_config.update_one({"_id": f"client:{CID}"}, {"$set": {"override_enabled": False}})
        assert await ae.notify_alert_telegram(db, alert("critical", 5)) is True and SENT[-1] == "GLOBAL"
        assert await ae.notify_alert_telegram(db, alert("high", 6)) is False
        ok += 1
        print("4. override disattivato → torna la configurazione globale OK")
    finally:
        await db.alert_engine_config.delete_one({"_id": f"client:{CID}"})
        await db.telegram_outbox.delete_many({"client_id": CID})
        await db.alerts.delete_many({"client_id": CID})
        await db.telegram_messages.delete_many({"alert_ids": {"$regex": f"^{CID}"}})
        if orig:
            await db.alert_engine_config.replace_one({"_id": "global"}, orig)
        else:
            await db.alert_engine_config.delete_one({"_id": "global"})
    print(f"PASS {ok}/5")


asyncio.run(main())
