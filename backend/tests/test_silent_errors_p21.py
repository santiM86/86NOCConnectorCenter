import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P2.1 errori silenziosi con contatore. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_silent_errors_p21.py"""
import ast
import asyncio
import os
import sys

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CHAIN_FILES = ["alert_engine.py", "alert_filter.py", "liveness_resolver.py", "connector_watchdog.py",
               "hardware_alerts.py", "routes/alerts.py"]


class BoomColl:
    async def update_many(self, *a, **k):
        raise RuntimeError("mongo giu")


class BoomDb:
    alerts = BoomColl()


async def main():
    import silent_errors as se
    import alert_filter
    ok = 0
    await db.silent_errors.delete_many({"site": {"$regex": "^alert_filter\\.touch_alert$"}})
    se.reset()

    # 1. un errore inghiottito sulla catena alert viene contato (non sparisce piu')
    await alert_filter.touch_alert(BoomDb(), {"id": "x"})
    await alert_filter.touch_alert(BoomDb(), {"id": "x"})
    snap = se.snapshot()
    assert snap.get("alert_filter.touch_alert", {}).get("count") == 2, snap
    assert "mongo giu" in snap["alert_filter.touch_alert"]["last_error"], snap
    ok += 1
    print("1. touch_alert con Mongo giu': contatore 2 + ultimo errore OK")

    # 2. flush su Mongo + riepilogo 24h nello stato Alert Guard
    await se.flush(db)
    assert se.snapshot() == {}, "dopo il flush il buffer deve essere vuoto"
    import engine_heartbeat as hb
    st = await hb.status(db)
    rows = {r["site"]: r for r in st["silent_errors"]}
    assert rows.get("alert_filter.touch_alert", {}).get("count_24h") == 2, st["silent_errors"]
    ok += 1
    print("2. flush su Mongo e stato Alert Guard: count_24h=2 OK")

    # 3. nessun 'except Exception: pass' muto rimasto sui file della catena alert
    left = []
    for p in CHAIN_FILES:
        t = ast.parse(open(os.path.join(f"{_ROOT}/backend", p)).read())
        for n in ast.walk(t):
            if isinstance(n, ast.ExceptHandler):
                broad = n.type is None or (isinstance(n.type, ast.Name) and n.type.id in ("Exception", "BaseException"))
                if broad and all(isinstance(b, (ast.Pass, ast.Continue)) for b in n.body):
                    left.append(f"{p}:{n.lineno}")
    assert not left, f"except muti rimasti: {left}"
    ok += 1
    print("3. nessun except muto sulla catena alert OK")

    await db.silent_errors.delete_many({"site": "alert_filter.touch_alert"})
    print(f"PASS {ok}/3")


asyncio.run(main())
