import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.13 cliente senza sonda: dispositivi 'senza dati' (non offline), nessun alert per dispositivo, UN solo alert sonda.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_no_probe_p113.py"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CID, GONE = "test-p113", "test-p113-deleted"
PROBE = ["agent_watchdog", "connector_watchdog"]


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


async def cleanup():
    for c, k in (("clients", "id"), ("managed_devices", "client_id"), ("device_poll_status", "client_id"),
                 ("managed_agents", "client_id"), ("connector_status", "client_id"), ("alerts", "client_id"),
                 ("wan_targets", "client_id"), ("wan_probe_results", "client_id"), ("vital_offline_state", "client_id")):
        await db[c].delete_many({k: {"$in": [CID, GONE]}})


async def main():
    import alert_engine as ae
    from connector_watchdog import ConnectorWatchdog
    from liveness_resolver import resolve_device_statuses
    ok = 0
    await cleanup()
    try:
        await db.clients.insert_one({"id": CID, "name": "TEST P113"})
        await db.managed_agents.insert_one({"agent_id": f"{CID}-ag", "client_id": CID, "role": "master",
                                            "hostname": "SRV-SONDA", "last_heartbeat_at": iso(hours=2)})
        # vecchio Connector v3 dello stesso cliente, anche lui muto
        await db.connector_status.insert_one({"client_id": CID, "hostname": "OLD-V3", "last_seen": iso(hours=3)})
        await db.wan_targets.insert_one({"id": f"{CID}-wan", "client_id": CID, "label": "Fibra", "enabled": True})
        await db.wan_probe_results.insert_one({"client_id": CID, "target_id": f"{CID}-wan", "label": "Fibra",
                                               "status": "online", "checked_at": iso(seconds=20)})
        for i in range(3):
            ip = f"10.113.0.{i + 1}"
            await db.managed_devices.insert_one({"id": f"{CID}-{i}", "client_id": CID, "ip": ip, "name": f"SRV{i}",
                                                 "device_type": "server", "is_vital": True})
            await db.device_poll_status.insert_one({"client_id": CID, "device_ip": ip, "reachable": False,
                                                    "last_ping_at": iso(hours=2), "last_poll": iso(hours=2),
                                                    "unreachable_since": iso(hours=2), "consecutive_failures": 30,
                                                    "monitor_type": "ping", "source": "agent_v4"})
        # alert sonda di un cliente cancellato
        await db.managed_agents.insert_one({"agent_id": f"{GONE}-ag", "client_id": GONE, "role": "master",
                                            "hostname": "X", "last_heartbeat_at": iso(hours=5)})
        await db.alerts.insert_one({"id": f"{GONE}-a", "client_id": GONE, "source_type": "agent_watchdog",
                                    "status": "active", "severity": "critical", "title": "AGENT OFFLINE: x"})

        st = await resolve_device_statuses(db, CID)
        vals = {st.get(CID, f"10.113.0.{i + 1}") for i in range(3)}
        assert vals == {"stale"}, f"dispositivi senza sonda devono essere 'senza dati': {vals}"
        ok += 1
        print("1. sonda giu', WAN su: dispositivi 'senza dati' (non offline) OK")

        cfg = await ae.get_config(db)
        for _ in range(2):
            await ae.run_vital_watchdog(db, cfg)
        dev_alerts = await db.alerts.count_documents({"client_id": CID, "status": "active",
                                                      "source_type": {"$nin": PROBE}})
        assert dev_alerts == 0, f"{dev_alerts} alert per dispositivo con la sonda giu'"
        ok += 1
        print("2. nessun alert per dispositivo mentre la sonda e' giu' OK")

        wd = ConnectorWatchdog(db)
        for _ in range(2):
            await wd.check_all_connectors()
            await wd.check_all_agents()
        probe = await db.alerts.find({"client_id": CID, "status": "active", "source_type": {"$in": PROBE}},
                                     {"_id": 0, "title": 1, "source_type": 1}).to_list(10)
        assert len(probe) == 1 and probe[0]["source_type"] == "agent_watchdog", f"alert sonda: {probe}"
        ok += 1
        print("3. UN solo alert sonda (AGENT OFFLINE), niente doppio CONNETTORE OFFLINE del vecchio v3 OK")

        gone = await db.alerts.count_documents({"client_id": GONE, "status": "active"})
        assert gone == 0, "alert sonda di un cliente cancellato ancora attivo"
        ok += 1
        print("4. cliente cancellato: alert sonda chiuso OK")
    finally:
        await cleanup()
    print(f"PASS {ok}/4")


asyncio.run(main())
