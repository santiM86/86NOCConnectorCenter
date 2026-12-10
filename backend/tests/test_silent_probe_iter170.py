import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""Controllo silenzioso del vecchio IP: mai avvisi offline durante la verifica. Esegui: cd /app/backend && python tests/test_silent_probe_iter170.py"""
import asyncio
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, f"{_ROOT}/backend")
import ip_interfaces  # noqa: E402
from database import db  # noqa: E402

CID = f"test-probe-{uuid.uuid4().hex[:6]}"
OLD, NEW, MAC = "10.66.0.20", "10.66.0.80", "3c:52:82:11:22:33"


def now():
    return datetime.now(timezone.utc).isoformat()


class FakeConn:
    client_id, agent_id = CID, "fake-agent"

    def __init__(self):
        self.sent = []

    async def send_command(self, cmd, payload, timeout=8.0):
        self.sent.append((cmd, payload))


async def _cfg():
    return {"move_confirm_checks": 3, "check_interval_min": 0, "alive_window_min": 15}


async def offline_alerts():
    return await db.alerts.count_documents({"client_id": CID, "device_ip": OLD,
                                            "source_type": {"$regex": "^(corr_|connector_offline|vital_device_offline|device_offline)"}})


async def snapshot():
    st = await db.device_status_state.find_one({"client_id": CID, "device_ip": OLD}, {"_id": 0})
    ps = await db.device_poll_status.find_one({"client_id": CID, "device_ip": OLD}, {"_id": 0})
    md = await db.managed_devices.find_one({"id": f"{CID}-srv"}, {"_id": 0, "consecutive_ping_failures": 1, "status": 1})
    return st, ps, md


async def main():
    ip_interfaces.get_settings = _cfg
    import telegram_notifier

    async def _no_tg(*a, **k):
        return {"success": False, "error": "test"}
    telegram_notifier.send_telegram_text = _no_tg  # nessun messaggio reale durante il test
    from routes import agent_ws
    fake = FakeConn()
    orig_list = agent_ws.REGISTRY.list
    agent_ws.REGISTRY.list = lambda: [fake]
    import alert_engine as ae
    ok = 0
    try:
        await db.clients.insert_one({"id": CID, "name": "TEST PROBE"})
        await db.managed_devices.insert_one({"id": f"{CID}-srv", "client_id": CID, "ip": OLD, "ip_address": OLD, "mac": MAC,
                                             "name": "SRV-PROBE", "device_type": "server", "is_vital": True,
                                             "consecutive_ping_failures": 5})
        await db.device_poll_status.insert_one({"client_id": CID, "device_ip": OLD, "reachable": False, "monitor_type": "ping",
                                                "last_ping_at": now(), "last_poll": now()})

        # 1. Il controllo del vecchio IP e' silenzioso: scan /32 via Agent (purpose=ip_probe), nessuna scrittura sul monitoraggio
        before = await snapshot()
        from mac_follow import apply_mac_follow
        assert await apply_mac_follow(CID, [{"ip": NEW, "mac": MAC}], "test") == []
        assert fake.sent and fake.sent[0][0] == "lan_scan" and fake.sent[0][1]["cidr"] == f"{OLD}/32", fake.sent
        run = await db.lan_scan_runs.find_one({"client_id": CID, "purpose": "ip_probe"}, {"_id": 0})
        assert run and run["probe"]["ip"] == OLD
        from routes.lan_scanner import bridge_lan_scan_event, list_scans
        await bridge_lan_scan_event("lan_scan_done", {"scan_id": run["scan_id"]})
        pr = await db.ip_probes.find_one({"client_id": CID, "ip": OLD}, {"_id": 0})
        assert pr["alive"] is False, pr
        assert await snapshot() == before, "il controllo silenzioso ha modificato lo stato di monitoraggio"
        assert await offline_alerts() == 0 and await db.alerts.count_documents({"client_id": CID}) == 0
        assert all(s.purpose != "ip_probe" for s in await list_scans(client_id=CID, _user={}) if hasattr(s, "purpose"))
        assert not [s for s in await list_scans(client_id=CID, _user={}) if s.scan_id == run["scan_id"]]
        ok += 1
        print("1. controllo silenzioso: scan /32 separato, nessuna modifica a ping/poll/stato, nessun avviso, nascosto dagli scan LAN OK")

        # 2. Durante la verifica (vecchio IP muto, MAC visto su altro IP) il watchdog NON manda avvisi offline
        assert await ip_interfaces.move_verification_pending(CID, OLD)
        cfg = await ae.get_config(db)
        for _ in range(2):
            await ae.run_vital_watchdog(db, cfg)
        assert await offline_alerts() == 0, await db.alerts.find({"client_id": CID}, {"_id": 0}).to_list(5)
        ok += 1
        print("2. verifica in corso → nessun avviso offline dal watchdog OK")

        # 3. Il vecchio IP risponde al controllo silenzioso → interfaccia aggiuntiva, niente spostamento, niente avvisi
        await db.ip_probes.update_one({"client_id": CID, "ip": OLD}, {"$set": {"requested_at": "2000-01-01T00:00:00+00:00"}})
        assert await apply_mac_follow(CID, [{"ip": NEW, "mac": MAC}], "test") == []
        run2 = await db.lan_scan_runs.find_one({"client_id": CID, "purpose": "ip_probe", "scan_id": {"$ne": run["scan_id"]}}, {"_id": 0})
        await bridge_lan_scan_event("lan_scan_result", {"scan_id": run2["scan_id"], "result": {"ip": OLD, "mac": MAC.upper(), "status": "alive"}})
        assert (await db.ip_probes.find_one({"client_id": CID, "ip": OLD}))["alive"] is True
        assert await apply_mac_follow(CID, [{"ip": NEW, "mac": MAC}], "test") == []
        md = await db.managed_devices.find_one({"id": f"{CID}-srv"}, {"_id": 0})
        assert md["ip"] == OLD and "ip_move_pending" not in md and [s["ip"] for s in md["secondary_ips"]] == [NEW], md
        assert await db.alerts.count_documents({"client_id": CID}) == 0
        ok += 1
        print("3. vecchio IP vivo al controllo silenzioso → interfaccia aggiuntiva, nessun avviso OK")

        # 4. Senza verifica in corso valgono le regole normali di sempre: il watchdog manda l'avviso offline
        assert not await ip_interfaces.move_verification_pending(CID, OLD)
        await db.ip_probes.delete_many({"client_id": CID})
        await ae.run_vital_watchdog(db, cfg)
        assert await offline_alerts() >= 1, "le regole normali dovrebbero ancora generare l'avviso offline"
        ok += 1
        print("4. nessuna verifica in corso → avviso offline con le regole normali OK")
    finally:
        agent_ws.REGISTRY.list = orig_list
        for c in ("managed_devices", "device_poll_status", "device_status_state", "alerts", "lan_scan_runs", "ip_probes",
                  "vital_offline_state", "clients"):
            await db[c].delete_many({"client_id": CID} if c != "clients" else {"id": CID})
    print(f"PASS {ok}/4")


asyncio.run(main())
