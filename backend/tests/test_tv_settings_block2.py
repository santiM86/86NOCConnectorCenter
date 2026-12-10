"""BLOCCO 2: soglie TV da Impostazioni › Schermi TV (solo admin, limiti, audit) usate dalla dashboard.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_tv_settings_block2.py"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi import HTTPException  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

TDB = "argus_tv_settings_test"
ADMIN = {"id": "u1", "email": "a@x.it", "role": "admin"}


async def expect(code, coro):
    try:
        await coro
    except HTTPException as e:
        assert e.status_code == code, (e.status_code, e.detail)
        return e.detail
    raise AssertionError(f"atteso {code}")


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(TDB)
    db = client[TDB]
    from routes import tv_dashboard as tv
    from deps import audit_logger
    tv.db = db
    audit_logger.db = db
    s = await tv.read_tv_settings(current_user=ADMIN)
    assert s == tv.TV_SETTINGS_DEFAULT
    await expect(403, tv.read_tv_settings(current_user={"role": "operator"}))
    await expect(403, tv.write_tv_settings({"refresh_sec": 10}, current_user={"role": "viewer"}))
    print("1. valori predefiniti; solo admin OK")
    assert "da 3 a 60" in await expect(400, tv.write_tv_settings({"refresh_sec": 2}, current_user=ADMIN))
    await expect(400, tv.write_tv_settings({"feed_min_severity": "low"}, current_user=ADMIN))
    await expect(400, tv.write_tv_settings({"refresh_sec": 4.7}, current_user=ADMIN))
    await expect(400, tv.write_tv_settings({"refresh_sec": True}, current_user=ADMIN))
    s = await tv.write_tv_settings({"refresh_sec": 10, "connector_offline_min": 15, "feed_min_severity": "critical"}, current_user=ADMIN)
    assert s["refresh_sec"] == 10 and s["connector_offline_min"] == 15 and s["popup_sec"] == 30
    assert await db.audit_logs.count_documents({"resource_type": "tv_settings"}) == 1
    print("2. limiti controllati, salvataggio parziale, audit OK")
    assert tv._tv_alert_included("high", "x", "y", "high") and not tv._tv_alert_included("high", "x", "y", "critical")
    assert tv._tv_alert_included("critical", "x", "y", "critical")
    print("3. gravità minima del feed applicata OK")
    await client.drop_database(TDB)
    print("PASS 3/3")


asyncio.run(main())
