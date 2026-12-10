import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.22 TV: nessun troncamento silenzioso + liveness allineata. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_tv_reliability_p122.py"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

TAG = f"test-tv122-{uuid.uuid4().hex[:5]}"


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


async def main():
    import alert_engine as ae
    import liveness_resolver as lr
    from routes import tv_dashboard as tv
    ok = 0
    # c. stessa scelta del record di poll del motore alert, e la TV non usa piu' liveness.py
    recs = [{"client_id": "c", "device_ip": "1.1.1.1", "reachable": False, "last_ping_at": iso(seconds=5)},
            {"client_id": "c", "device_ip": "1.1.1.1", "reachable": True, "last_ping_at": iso(minutes=3)},
            {"client_id": "c", "device_ip": "1.1.1.2", "reachable": False, "last_ping_at": iso(seconds=1),
             "last_seen_at": iso(days=9)},
            {"client_id": "c", "device_ip": "1.1.1.2", "reachable": False, "last_ping_at": iso(minutes=9),
             "last_seen_at": iso(seconds=1)}]
    out = {d["device_ip"]: d for d in lr.dedup_poll_records(recs)}
    for ip in ("1.1.1.1", "1.1.1.2"):
        assert out[ip] is await ae._best_poll_record([r for r in recs if r["device_ip"] == ip]), ip
    assert not os.path.exists(f"{_ROOT}/backend/liveness.py") and "from liveness import" not in open(tv.__file__).read()
    ok += 1
    print("c. TV e motore alert scelgono lo stesso record di poll (fonte unica liveness_resolver) OK")

    try:
        # b1. oltre 100 clienti: nessuno sparisce
        await db.clients.insert_many([{"id": f"{TAG}-c{i}", "name": f"{TAG} cliente {i:03d}"} for i in range(110)])
        # b2. 600 alert high recenti di UN cliente non devono nascondere l'alert high piu' vecchio di un altro
        await db.alerts.insert_many([{"id": f"{TAG}-h{i}", "client_id": f"{TAG}-c0", "severity": "high", "status": "active",
                                      "source_type": "corr_unreachable", "title": f"{TAG} rumore {i}", "device_ip": f"10.9.{i // 250}.{i % 250}",
                                      "created_at": iso(seconds=i)} for i in range(600)])
        await db.alerts.insert_one({"id": f"{TAG}-old", "client_id": f"{TAG}-c1", "severity": "high", "status": "active",
                                    "source_type": "corr_unreachable", "title": f"{TAG} SERVER GIU", "device_ip": "10.8.0.1",
                                    "created_at": iso(hours=5)})
        tv._tv_cache["data"] = None
        data = await tv._compute_tv_dashboard()
        names = {c.get("name") for c in data["clients"]}
        assert sum(1 for n in names if n and n.startswith(TAG)) == 110, "clienti oltre i 100 spariti"
        ok += 1
        print("b1. 110 clienti di test tutti presenti sulla TV OK")
        c1 = next(c for c in data["clients"] if c.get("id") == f"{TAG}-c1" or c.get("client_id") == f"{TAG}-c1")
        blob = str(c1)
        assert f"{TAG} SERVER GIU" in blob, "alert high del cliente 1 sparito dietro i 600 del cliente 0"
        ok += 1
        print("b2. alert high di un cliente non nascosto da 600 alert piu' recenti di un altro OK")
    finally:
        await db.clients.delete_many({"id": {"$regex": f"^{TAG}"}})
        await db.alerts.delete_many({"id": {"$regex": f"^{TAG}"}})
    print(f"PASS {ok}/3")


asyncio.run(main())
