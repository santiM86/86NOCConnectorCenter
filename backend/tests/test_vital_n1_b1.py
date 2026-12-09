"""P3.0-B1 ciclo vitali: niente query per ogni dispositivo (N+1); stesso esito sugli alert."""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import alert_engine  # noqa: E402
from database import db  # noqa: E402

PFX = "b1-test-"
N_CLI, N_DEV = 10, 30


class Coll:
    def __init__(self, c, calls):
        self._c, self._calls = c, calls

    def __getattr__(self, name):
        attr = getattr(self._c, name)
        if callable(attr) and name in {"find", "find_one", "update_one", "update_many", "insert_one",
                                       "delete_one", "delete_many", "count_documents", "aggregate"}:
            def wrap(*a, **k):
                self._calls[self._c.name] = self._calls.get(self._c.name, 0) + 1
                return attr(*a, **k)
            return wrap
        return attr


class DB:
    def __init__(self, d):
        self._d, self.calls = d, {}

    def __getattr__(self, name):
        return Coll(getattr(self._d, name), self.calls)

    def __getitem__(self, name):
        return Coll(self._d[name], self.calls)


async def seed():
    now = datetime.now(timezone.utc).isoformat()
    mds, polls = [], []
    for c in range(N_CLI):
        cid = f"{PFX}{c}"
        await db.clients.insert_one({"id": cid, "name": cid})
        for d in range(N_DEV):
            ip = f"10.{200 + c}.0.{d + 1}"
            mds.append({"client_id": cid, "ip": ip, "name": f"srv{d}", "device_type": "server", "is_vital": True})
            polls.append({"client_id": cid, "device_ip": ip, "reachable": True, "last_ping_at": now, "last_poll": now})
    await db.managed_devices.insert_many(mds)
    await db.device_poll_status.insert_many(polls)
    # uno con alert corr_ attivo da chiudere (dispositivo tornato normale)
    await db.alerts.insert_one({"id": PFX + "a1", "client_id": f"{PFX}0", "device_ip": "10.200.0.1",
                                "source_type": "corr_datto_agent_down", "status": "active", "created_at": now})


async def cleanup():
    for c in ("clients", "alerts"):
        await db[c].delete_many({"$or": [{"id": {"$regex": "^" + PFX}}, {"client_id": {"$regex": "^" + PFX}}]})
    for c in ("managed_devices", "device_poll_status", "vital_offline_state", "fusion_shadow"):
        await db[c].delete_many({"client_id": {"$regex": "^" + PFX}})


async def main():
    await cleanup()
    await seed()
    cfg = await alert_engine.get_config(db)
    targets = await db.managed_devices.count_documents(
        {"$or": [{"is_vital": True}, {"device_type": {"$in": ["server"]}}, {"hyperv_alert_on_off": True}]})
    cdb = DB(db)
    t0 = time.perf_counter()
    await alert_engine.run_vital_watchdog(cdb, cfg)
    ms = (time.perf_counter() - t0) * 1000
    total = sum(cdb.calls.values())
    top = sorted(cdb.calls.items(), key=lambda x: -x[1])[:5]
    print(f"dispositivi={targets} query={total} tempo={ms:.0f}ms top={top}")
    ok = 0
    # 1. le query non crescono con il numero di dispositivi del test (300)
    assert total < 150, f"N+1: {total} query per {targets} dispositivi"
    ok += 1
    # 2. l'alert corr_ del dispositivo tornato normale viene comunque chiuso
    a = await db.alerts.find_one({"id": PFX + "a1"})
    assert a["status"] == "resolved" and a.get("resolution_reason") == "recovered", a
    ok += 1
    await cleanup()
    print(f"PASS {ok}/2")


asyncio.run(main())
