"""P3.0-B conta le query Mongo per funzione (rileva N+1). Dati perf- caricati."""
import asyncio
import collections
import os
import sys

from pymongo import monitoring

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CNT = collections.Counter()


class L(monitoring.CommandListener):
    def started(self, e):
        if e.command_name in ("find", "aggregate", "update", "insert", "delete", "count", "findAndModify", "distinct", "getMore"):
            coll = e.command.get(e.command_name)
            CNT[f"{e.command_name}:{coll}"] += 1

    def succeeded(self, e):
        pass

    def failed(self, e):
        pass


monitoring.register(L())
from database import db  # noqa: E402


async def main():
    import alert_engine as ae
    from routes import overview as ov, tv_dashboard as tv, devices as dv, alerts as al
    from connector_watchdog import ConnectorWatchdog
    cfg = await ae.get_config(db)
    A = {"id": "t", "email": "t", "role": "admin"}
    jobs = [
        ("overview", lambda: ov._compute_clients_overview()),
        ("tv", lambda: tv._compute_tv_dashboard()),
        ("vital_watchdog", lambda: ae.run_vital_watchdog(db, cfg)),
        ("backbone_watchdog", lambda: ae.run_backbone_watchdog(db, cfg)),
        ("check_all_agents", lambda: ConnectorWatchdog(db).check_all_agents()),
        ("devices(all)", lambda: dv.get_devices(__import__('starlette.responses', fromlist=['Response']).Response(), client_id=None, page=1, size=500, q=None, status=None, device_type=None, vital=None, current_user=A)),
        ("devices(client)", lambda: dv.get_devices(__import__('starlette.responses', fromlist=['Response']).Response(), client_id="perf-7", page=1, size=500, q=None, status=None, device_type=None, vital=None, current_user=A)),
        ("alerts(500)", lambda: al.get_alerts(status="active", limit=500, current_user=A)),
    ]
    for name, fn in jobs:
        CNT.clear()
        import time as _t
        t0 = _t.perf_counter()
        await fn()
        ms = (_t.perf_counter() - t0) * 1000
        tot = sum(CNT.values())
        top = ", ".join(f"{k}={v}" for k, v in CNT.most_common(4))
        print(f"{tot:6d} query {ms:7.0f} ms  {name:18s} top: {top}", flush=True)


asyncio.run(main())
