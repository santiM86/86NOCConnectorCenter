"""P3.0-B2 indici: le query frequenti su managed_agents, vital_offline_state e alert backup VM non scansionano tutta la collezione."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402


def stages(plan):
    out = [plan.get("stage")]
    for k in ("inputStage", "queryPlan"):
        if k in plan:
            out += stages(plan[k])
    for p in plan.get("inputStages", []):
        out += stages(p)
    return out


async def check(coll, q):
    ex = await db.command("explain", {"find": coll, "filter": q}, verbosity="queryPlanner")
    st = stages(ex["queryPlanner"]["winningPlan"])
    return "COLLSCAN" not in st, st


async def main():
    cases = [
        ("managed_agents", {"agent_id": "x"}),
        ("managed_agents", {"client_id": "x", "role": "master"}),
        ("managed_agents", {"last_heartbeat_at": {"$gte": "2026"}}),
        ("vital_offline_state", {"client_id": {"$in": ["x"]}}),
        ("vital_offline_state", {"client_id": "x", "ip": "1.1.1.1"}),
        ("alerts", {"source_type": "backup", "status": {"$in": ["active", "acknowledged"]},
                    "vm_customer": {"$in": ["x"]}, "vm_key": {"$nin": ["k"]}}),
    ]
    ok = 0
    for coll, q in cases:
        good, st = await check(coll, q)
        print(("OK  " if good else "NO  ") + coll, list(q), st)
        ok += good
    assert ok == len(cases), f"{len(cases) - ok} query senza indice"
    print(f"PASS {ok}/{len(cases)}")


asyncio.run(main())
