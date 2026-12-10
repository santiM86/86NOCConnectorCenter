import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P2.1b Datto: datto_last_seen in epoch ms deve rispettare la finestra 30 min.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_datto_fresh_p21.py"""
import asyncio
import sys
import time

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CID = "p21-datto-test"


async def main():
    import liveness_resolver as lr
    ok = 0
    now_ms = int(time.time() * 1000)
    await db.datto_devices.delete_many({"client_id": CID})
    try:
        await db.datto_devices.insert_many([
            {"client_id": CID, "uid": "old", "ip": "10.99.0.1", "online": True, "datto_last_seen": now_ms - 2 * 3600 * 1000},
            {"client_id": CID, "uid": "new", "ip": "10.99.0.2", "online": True, "datto_last_seen": now_ms - 60 * 1000},
        ])
        ev = await lr.build_positive_evidence(db)
        assert (CID, "old") not in ev.datto_uid, "Datto visto 2 ore fa conta ancora come online"
        assert (CID, "10.99.0.1") not in ev.datto_ip
        ok += 1
        print("1. Datto visto 2h fa (epoch ms): NON e' prova online OK")
        assert (CID, "new") in ev.datto_uid and (CID, "10.99.0.2") in ev.datto_ip
        ok += 1
        print("2. Datto visto 1 min fa (epoch ms): prova online OK")
        assert lr.datto_fresh(now_ms - 2 * 3600 * 1000) is False
        assert lr.datto_fresh(now_ms - 60 * 1000) is True
        assert lr.datto_fresh("2000-01-01T00:00:00Z") is False
        assert lr.datto_fresh(None) is True
        ok += 1
        print("3. datto_fresh: epoch ms/ISO/assente OK")
        # 4. pagina cliente (/api/devices) usa la stessa regola
        src = open(f"{_ROOT}/backend/routes/devices.py").read()
        assert "datto_fresh(" in src, "routes/devices.py non usa datto_fresh"
        ok += 1
        print("4. lista dispositivi usa la stessa regola OK")
    finally:
        await db.datto_devices.delete_many({"client_id": CID})
    print(f"PASS {ok}/4")


asyncio.run(main())
