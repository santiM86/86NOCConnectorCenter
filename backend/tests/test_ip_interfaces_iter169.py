import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""Test interfacce IP multiple / protezione IP principale. Esegui: cd /app/backend && python tests/test_ip_interfaces_iter169.py"""
import asyncio
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, f"{_ROOT}/backend")
import ip_interfaces  # noqa: E402
from database import db  # noqa: E402
from mac_follow import apply_mac_follow  # noqa: E402

CID = f"test-ipif-{uuid.uuid4().hex[:6]}"


def now():
    return datetime.now(timezone.utc).isoformat()


async def _cfg():
    return {"move_confirm_checks": 3, "check_interval_min": 0, "alive_window_min": 15}


async def alerts(**q):
    return await db.alerts.find({"client_id": CID, **q}, {"_id": 0}).to_list(50)


async def main():
    ip_interfaces.get_settings = _cfg
    ok = 0
    try:
        # 1. Stesso MAC su due IP entrambi attivi (nello stesso batch) → interfaccia aggiuntiva, nessun alert, IP invariato
        await db.managed_devices.insert_one({"id": f"{CID}-srv", "client_id": CID, "ip": "10.20.0.5", "ip_address": "10.20.0.5",
                                             "mac": "00:50:56:11:22:33", "name": "SRV-2NIC", "device_type": "server"})
        ch = await apply_mac_follow(CID, [{"ip": "10.20.0.5", "mac": "00:50:56:11:22:33"}, {"ip": "10.30.0.9", "mac": "00:50:56:11:22:33"}], "test")
        md = await db.managed_devices.find_one({"id": f"{CID}-srv"}, {"_id": 0})
        assert ch == [] and md["ip"] == "10.20.0.5", md
        assert [s["ip"] for s in md["secondary_ips"]] == ["10.30.0.9"], md
        assert not await alerts(), await alerts()
        # 1b. batch successivo vede solo il secondo IP, il vecchio risponde ancora al ping → nessuno spostamento/alert
        await db.device_status_state.insert_one({"client_id": CID, "device_ip": "10.20.0.5", "reachable": True, "last_seen_up_at": now()})
        for _ in range(4):
            assert await apply_mac_follow(CID, [{"ip": "10.30.0.9", "mac": "00:50:56:11:22:33"}], "test") == []
        md = await db.managed_devices.find_one({"id": f"{CID}-srv"}, {"_id": 0})
        assert md["ip"] == "10.20.0.5" and len(md["secondary_ips"]) == 1 and not await alerts()
        ok += 1
        print("1. stesso MAC su due IP attivi → interfaccia aggiuntiva, nessun alert, IP principale invariato OK")

        # 2. Vero cambio DHCP di un PC: vecchio IP muto per 3 controlli → spostamento + alert con stato vecchio IP
        await db.managed_devices.insert_one({"id": f"{CID}-pc", "client_id": CID, "ip": "192.168.24.40", "ip_address": "192.168.24.40",
                                             "mac": "3c:52:82:aa:bb:cc", "name": "PC-UFFICIO", "device_type": "workstation"})
        await db.device_credentials.insert_one({"client_id": CID, "device_ip": "192.168.24.40", "id": f"{CID}-cr"})
        for i in range(2):
            assert await apply_mac_follow(CID, [{"ip": "192.168.24.77", "mac": "3c:52:82:aa:bb:cc"}], "test") == []
            pc = await db.managed_devices.find_one({"id": f"{CID}-pc"}, {"_id": 0})
            assert pc["ip"] == "192.168.24.40" and pc["ip_move_pending"]["misses"] == i + 1, pc
        ch = await apply_mac_follow(CID, [{"ip": "192.168.24.77", "mac": "3c:52:82:aa:bb:cc"}], "test")
        pc = await db.managed_devices.find_one({"id": f"{CID}-pc"}, {"_id": 0})
        assert len(ch) == 1 and pc["ip"] == "192.168.24.77" and "ip_move_pending" not in pc, pc
        assert await db.device_credentials.count_documents({"client_id": CID, "device_ip": "192.168.24.77"}) == 1
        al = (await alerts(source_type="mac_follow_ip_update"))[0]
        assert "non risponde da 3 controlli consecutivi" in al["message"] and "prenotazione DHCP" in al["message"], al
        ok += 1
        print("2. vero cambio DHCP (vecchio IP muto 3 controlli) → spostamento + alert 'vecchio IP non risponde' OK")

        # 3. Switch con IP statico di management + IP DHCP (caso CRV) → statico resta principale, alert INFO
        await db.managed_devices.insert_one({"id": f"{CID}-sw", "client_id": CID, "ip": "10.10.10.13", "ip_address": "10.10.10.13",
                                             "mac": "d0:bf:9c:d5:af:c0", "name": "HPE-2920", "device_type": "switch", "is_vital": True})
        for _ in range(5):
            assert await apply_mac_follow(CID, [{"ip": "192.168.24.109", "mac": "D0:BF:9C:D5:AF:C0"}], "test") == []
        sw = await db.managed_devices.find_one({"id": f"{CID}-sw"}, {"_id": 0})
        assert sw["ip"] == "10.10.10.13" and [s["ip"] for s in sw["secondary_ips"]] == ["192.168.24.109"], sw
        assert not await alerts(source_type="mac_follow_ip_update", device_name="HPE-2920")
        info = await alerts(source_type="new_interface")
        assert len(info) == 1 and info[0]["severity"] == "info" and info[0]["action"]["ip"] == "192.168.24.109", info
        ok += 1
        print("3. switch IP statico + IP DHCP → statico resta principale, 1 solo alert INFO 'Nuova interfaccia' OK")

        # 4. Conferma manuale: promote → principale cambia, il vecchio diventa interfaccia aggiuntiva, alert INFO chiuso
        from routes.ip_interfaces import PromoteIn, promote_interface
        await promote_interface(f"{CID}-sw", PromoteIn(ip="192.168.24.109"), {"role": "admin"})
        sw = await db.managed_devices.find_one({"id": f"{CID}-sw"}, {"_id": 0})
        assert sw["ip"] == "192.168.24.109" and [s["ip"] for s in sw["secondary_ips"]] == ["10.10.10.13"], sw
        assert (await alerts(source_type="new_interface"))[0]["status"] == "resolved"
        ok += 1
        print("4. conferma manuale 'Rendi principale' OK")

        # 5. Riparazione CRV: dry-run non cambia nulla, apply riporta 10.10.10.13 statico + 192.168.24.109 VLAN 1 DHCP
        from routes.ip_interfaces import RepairIn, ip_repair
        admin = {"role": "admin", "email": "t@t"}
        plan = await ip_repair(RepairIn(mac="D0-BF-9C-D5-AF-C0", client_id=CID, primary_ip="10.10.10.13", secondary_ip="192.168.24.109",
                                        secondary_vlan="1", secondary_mode="dhcp", dry_run=True), admin)
        assert plan["current_primary_ip"] == "192.168.24.109" and plan["dry_run"] and "applied" not in plan, plan
        assert (await db.managed_devices.find_one({"id": f"{CID}-sw"}))["ip"] == "192.168.24.109"
        res = await ip_repair(RepairIn(mac="D0-BF-9C-D5-AF-C0", client_id=CID, primary_ip="10.10.10.13", secondary_ip="192.168.24.109",
                                       secondary_vlan="1", secondary_mode="dhcp", dry_run=False), admin)
        sw = await db.managed_devices.find_one({"id": f"{CID}-sw"}, {"_id": 0})
        assert res["applied"] and sw["ip"] == "10.10.10.13" and sw["ip_static"] is True, sw
        s2 = [s for s in sw["secondary_ips"] if s["ip"] == "192.168.24.109"][0]
        assert s2["vlan"] == "1" and s2["mode"] == "dhcp" and "10.10.10.13" not in [s["ip"] for s in sw["secondary_ips"]], sw
        ok += 1
        print("5. riparazione CRV: dry-run senza modifiche, poi ripristino 10.10.10.13 + interfaccia VLAN1 DHCP OK")
    finally:
        for c in ("managed_devices", "device_credentials", "alerts", "device_status_state", "discovered_endpoints", "devices"):
            await db[c].delete_many({"client_id": CID})
    print(f"PASS {ok}/5")


asyncio.run(main())
