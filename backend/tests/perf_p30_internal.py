"""P3.0-B tempi delle funzioni interne e dei cicli in background (dati perf- gia' caricati con perf_p30.py seed)."""
import asyncio
import os
import sys
import time
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402


class _Conn:
    client_id, agent_id, hostname = "perf-7", "perf-7-ag", "SONDA7"
    agent_version, role = "4.0", "master"


async def main():
    import alert_engine as ae
    from connector_watchdog import ConnectorWatchdog
    from routes import overview as ov, tv_dashboard as tv
    from liveness_resolver import resolve_device_statuses
    from backup_aggregation import build_backup_by_client
    import alert_hygiene as hy
    from routes import agent_ws as aw
    cfg = await ae.get_config(db)
    wd = ConnectorWatchdog(db)
    eng = ae.AlertEngine(db) if hasattr(ae, "AlertEngine") else None
    ping = {"target": "10.200.7.3", "reachable": True, "rtt_ms": 1.2, "loss_pct": 0, "ts": time.time()}
    jobs = [
        ("overview _compute_clients_overview", lambda: ov._compute_clients_overview()),
        ("tv _compute_tv_dashboard", lambda: tv._compute_tv_dashboard()),
        ("resolve_device_statuses (tutti)", lambda: resolve_device_statuses(db)),
        ("build_backup_by_client", lambda: build_backup_by_client(db)),
        ("ciclo alert engine run_once (intervallo 20s)", lambda: eng.run_once()),
        ("  run_vital_watchdog", lambda: ae.run_vital_watchdog(db, cfg)),
        ("  run_site_blackout_watchdog", lambda: ae.run_site_blackout_watchdog(db, cfg)),
        ("  run_backbone_watchdog", lambda: ae.run_backbone_watchdog(db, cfg)),
        ("  run_new_device_watchdog", lambda: ae.run_new_device_watchdog(db, cfg)),
        ("connector watchdog check_all_agents (60s)", lambda: wd.check_all_agents()),
        ("connector watchdog check_all_connectors (60s)", lambda: wd.check_all_connectors()),
        ("hygiene resolve_recovered_device_alerts", lambda: hy.resolve_recovered_device_alerts(db)),
        ("hygiene resolve_unconfirmed_alerts", lambda: hy.resolve_unconfirmed_alerts(db)),
        ("agent_ws _bridge_ping_poll (1 device)", lambda: aw._bridge_ping_poll(_Conn(), dict(ping))),
    ]
    tracemalloc.start()
    for name, fn in jobs:
        t = time.perf_counter()
        try:
            await fn()
            err = ""
        except Exception as e:  # noqa: BLE001
            err = f" ERR {type(e).__name__}: {str(e)[:80]}"
        cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        print(f"{(time.perf_counter() - t) * 1000:9.0f} ms  picco mem {peak / 1e6:6.1f} MB  {name}{err}", flush=True)


asyncio.run(main())
