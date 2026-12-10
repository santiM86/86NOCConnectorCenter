"""P3.0-B0 conservazione: scadenza sui nuovi documenti, pulizia a lotti, TTL inattivo corretto, riepilogo ping."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bson import ObjectId  # noqa: E402

import retention  # noqa: E402
from database import db  # noqa: E402

TAG = "b0-test"
CID = "b0-test-client"


def oid(days_ago):
    return ObjectId.from_datetime(datetime.now(timezone.utc) - timedelta(days=days_ago))


async def main():
    ok = 0
    now = datetime.now(timezone.utc)
    for c, f in (("agent_logs", {"agent_id": TAG}), ("alerts", {"client_id": CID}),
                 ("device_ping_history", {"client_id": CID}), ("device_ping_daily", {"client_id": CID})):
        await db[c].delete_many(f)  # residui di esecuzioni precedenti

    # 1. i nuovi log agent hanno expire_at Date a 14 giorni
    from routes import agent_ws

    class C:
        agent_id = TAG
        client_id = CID
    await agent_ws._on_log(C(), {"level": "error", "msg": "x"})
    d = await db.agent_logs.find_one({"agent_id": TAG})
    exp = d.get("expire_at") if d else None
    assert isinstance(exp, datetime) and 13 <= (exp.replace(tzinfo=timezone.utc) - now).days <= 14, exp
    ok += 1

    # 2. pulizia a lotti: via solo i vecchi senza expire_at
    await db.agent_logs.insert_many([
        {"_id": oid(20), "agent_id": TAG}, {"_id": oid(21), "agent_id": TAG},
        {"_id": oid(5), "agent_id": TAG}, {"_id": oid(30), "agent_id": TAG, "expire_at": now},
    ])
    q = {**retention.legacy_query("agent_logs"), "agent_id": TAG}
    n = await retention.purge_batches(db, "agent_logs", q, batch=1, pause=0)
    left = await db.agent_logs.count_documents({"agent_id": TAG})
    assert n == 2 and left == 3, (n, left)
    ok += 1

    # 3. alert: solo risolti oltre 12 mesi, mai attivi o presi in carico
    old_iso = (now - timedelta(days=400)).isoformat()
    await db.alerts.insert_many([
        {"_id": oid(400), "client_id": CID, "status": "resolved", "resolved_at": old_iso},
        {"_id": oid(401), "client_id": CID, "status": "active"},
        {"_id": oid(402), "client_id": CID, "status": "acknowledged"},
        {"_id": oid(399), "client_id": CID, "status": "resolved", "resolved_at": (now - timedelta(days=10)).isoformat()},
    ])
    n = await retention.purge_batches(db, "alerts", {**retention.resolved_alerts_query(), "client_id": CID}, pause=0)
    st = sorted([a["status"] async for a in db.alerts.find({"client_id": CID})])
    assert n == 1 and st == ["acknowledged", "active", "resolved"], (n, st)
    ok += 1

    # 4. TTL inattivo su campo testo tolto, TTL su expire_at creato
    tc = "b0_test_coll"
    await db[tc].drop()
    await db[tc].create_index("timestamp", expireAfterSeconds=86400)
    retention.INACTIVE_TTL[tc] = "timestamp"
    acts = await retention.fix_indexes(db, tc, apply=True)
    idx = await db[tc].index_information()
    assert "timestamp_1" not in idx and "expire_at_ttl" in idx, (acts, list(idx))
    await db[tc].drop()
    ok += 1

    # 5. riepilogo ping del giorno: uptime, ping medio/max, minuti giu'
    day = (now.astimezone(retention.ROME) - timedelta(days=2)).date().isoformat()
    base = datetime.fromisoformat(day + "T10:00:00").replace(tzinfo=retention.ROME).astimezone(timezone.utc)
    await db.device_ping_history.insert_many([
        {"client_id": CID, "device_ip": "10.9.9.9", "ts": base + timedelta(minutes=i), "up": u, "latency_ms": lat}
        for i, (u, lat) in enumerate([(1, 10.0), (1, 30.0), (0, None), (1, 20.0)])
    ])
    await retention.build_ping_daily(db, day)
    r = await db.device_ping_daily.find_one({"client_id": CID, "device_ip": "10.9.9.9", "day": day})
    assert r and r["uptime_pct"] == 75.0 and r["avg_ms"] == 20.0 and r["max_ms"] == 30.0 and r["down_min"] >= 1, r
    ok += 1

    for c, f in (("agent_logs", {"agent_id": TAG}), ("alerts", {"client_id": CID}),
                 ("device_ping_history", {"client_id": CID}), ("device_ping_daily", {"client_id": CID})):
        await db[c].delete_many(f)
    await db.retention_runs.delete_one({"_id": "ping_daily:" + day})
    print(f"PASS {ok}/5")


asyncio.run(main())
