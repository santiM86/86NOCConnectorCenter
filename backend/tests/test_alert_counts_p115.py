import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.15 conteggi alert senza tetto (1000/10000): endpoint count, Panoramica, TV.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_alert_counts_p115.py"""
import asyncio
import sys
from datetime import datetime, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CID, N = "test-p115", 10050
ADMIN = {"id": "t", "email": "t@x", "role": "admin"}


async def cleanup():
    await db.clients.delete_many({"id": CID})
    await db.alerts.delete_many({"client_id": CID})
    await db.managed_devices.delete_many({"client_id": CID})


async def main():
    from routes import alerts as al, overview as ov, tv_dashboard as tv
    ok = 0
    await cleanup()
    try:
        now = datetime.now(timezone.utc).isoformat()
        await db.clients.insert_one({"id": CID, "name": "TEST P115"})
        await db.managed_devices.insert_one({"id": f"{CID}-d", "client_id": CID, "ip": "10.115.0.1", "name": "SRV-P115",
                                             "is_vital": True, "device_type": "server"})
        await db.alerts.insert_many([{"id": f"{CID}-{i}", "client_id": CID, "status": "active",
                                      "severity": "critical" if i < 50 else "high", "title": "t", "message": "m", "source_type": "test",
                                      "device_name": "SRV-P115", "created_at": now} for i in range(N)])
        c = await al.count_alerts(client_id=CID, status="active", current_user=ADMIN)
        assert c["total"] == N and c["by_severity"].get("critical") == 50, c
        ok += 1
        print(f"1. /api/alerts/count: {c['total']} (50 critici) OK")

        ids = set()
        for sk in range(0, 1000, 100):
            pg = await al.get_alerts(status="active", client_id=CID, sort_by="severity", limit=100, skip=sk, current_user=ADMIN)
            assert len(pg) == 100, len(pg)
            ids |= {a.id for a in pg}
        assert len(ids) == 1000, f"pagine con doppioni: {len(ids)} id unici su 1000"
        ok += 1
        print("2. lista paginata (skip/limit 100) OK")

        ov._overview_cache["data"] = None
        o = await ov._compute_clients_overview()
        oc = next(x for x in o["clients"] if x["id"] == CID)
        assert oc["alerts"]["total"] == N and oc["alerts"]["critical"] == 50, oc["alerts"]
        assert len((oc.get("detail") or {}).get("recent_alerts") or []) == 5
        ok += 1
        print(f"3. Panoramica: {oc['alerts']['total']} alert, niente tetto a 10000 OK")

        tv._tv_cache["data"] = None
        t = await tv._compute_tv_dashboard()
        assert t["global_stats"]["total_alerts"] >= N, t["global_stats"]["total_alerts"]
        ok += 1
        print("4. TV: totale alert senza tetto OK")
    finally:
        await cleanup()
    print(f"PASS {ok}/4")


asyncio.run(main())
