import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.25a badge lista dispositivi = stesso calcolo di Salute Vitali/Panoramica/TV.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_devices_parity_p125.py"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CID = f"test-devpar-{uuid.uuid4().hex[:5]}"
ADMIN = {"id": "t", "email": "t@x", "role": "admin"}


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def _st(r):
    return (r.get("ip_address"), r.get("status")) if isinstance(r, dict) else (r.ip_address, r.status)


async def statuses(cid):
    from routes import devices as dv
    return dict(_st(r) for r in await dv.get_devices(__import__('starlette.responses', fromlist=['Response']).Response(), client_id=cid, page=1, size=500, q=None, status=None, device_type=None, vital=None, current_user=ADMIN))


async def vitals(cid):
    from routes import overview as ov
    ov._overview_cache["data"] = None
    v = await ov.get_client_vitals(cid, current_user=ADMIN)
    return {x.get("ip") or x.get("ip_address"): x.get("status") for x in v["vitals"]}


async def main():
    ok = 0
    try:
        await db.clients.insert_one({"id": CID, "name": "TEST PARITA DEVICES"})
        for i, (reach, ts) in enumerate([(True, iso(seconds=20)), (False, iso(seconds=20)), (False, iso(hours=3))]):
            ip = f"10.72.0.{i + 1}"
            await db.managed_devices.insert_one({"id": f"{CID}-{i}", "client_id": CID, "ip": ip, "name": f"VIT{i}",
                                                 "device_type": "server", "is_vital": True})
            await db.device_poll_status.insert_one({"client_id": CID, "device_ip": ip, "reachable": reach,
                                                    "last_ping_at": ts, "last_poll": ts, "monitor_type": "ping"})
        s, v = await statuses(CID), await vitals(CID)
        assert v, "nessun vitale nella Salute Vitali"
        diff = {ip: (s.get(ip), st) for ip, st in v.items() if s.get(ip) != st}
        assert not diff, f"lista dispositivi vs Salute Vitali: {diff}"
        ok += 1
        print("1. cliente di test: badge lista = Salute Vitali", v)

        diffs = []
        async for c in db.clients.find({"id": {"$ne": CID}}, {"_id": 0, "id": 1, "name": 1}):
            v = await vitals(c["id"])
            if not v:
                continue
            s = await statuses(c["id"])
            diffs += [(c["name"], ip, s.get(ip), st) for ip, st in v.items() if s.get(ip) != st]
        assert not diffs, f"clienti reali con badge diversi: {diffs[:10]}"
        ok += 1
        print("2. tutti i clienti: badge vitali identici alla Salute Vitali OK")
    finally:
        await db.clients.delete_one({"id": CID})
        await db.managed_devices.delete_many({"client_id": CID})
        await db.device_poll_status.delete_many({"client_id": CID})
    print(f"PASS {ok}/2")


asyncio.run(main())
