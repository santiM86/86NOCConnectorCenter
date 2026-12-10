"""BLOCCO 1a stato pubblico per il controllo esterno (UptimeRobot): niente dati sensibili.
ok=false (HTTP 503) se MongoDB non risponde o l'Alert Engine non batte da piu' di ENGINE_MAX_AGE_S.
Nei primi ENGINE_MAX_AGE_S dall'avvio il motore e' "in partenza" e conta come ok (niente rollback del deploy)."""
import asyncio
import time
from datetime import datetime, timezone

import deploy_status

ENGINE_MAX_AGE_S = 300
_BOOT = time.monotonic()


async def compute(db) -> dict:
    db_ok = False
    try:
        await asyncio.wait_for(db.command("ping"), timeout=3)
        db_ok = True
    except Exception:  # noqa: BLE001
        pass
    age = None
    if db_ok:
        try:
            d = await asyncio.wait_for(db.engine_heartbeats.find_one({"_id": "alert_engine"}, {"at": 1}), timeout=3)
            if d and d.get("at"):
                age = int((datetime.now(timezone.utc) - datetime.fromisoformat(d["at"])).total_seconds())
        except Exception:  # noqa: BLE001
            pass
    starting = time.monotonic() - _BOOT < ENGINE_MAX_AGE_S
    engine_ok = db_ok and ((age is not None and age <= ENGINE_MAX_AGE_S) or starting)
    return {"ok": db_ok and engine_ok, "version": (deploy_status.BOOT_COMMIT or "")[:7] or None,
            "db_ok": db_ok, "engine_ok": engine_ok, "engine_last_tick_age_s": age,
            **({"engine_starting": True} if starting and (age is None or age > ENGINE_MAX_AGE_S) else {})}
