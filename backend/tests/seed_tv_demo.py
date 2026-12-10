import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""Dati demo per screenshot TV (P1.23): N clienti di test con problemi misti.
Uso: cd /app/backend && set -a && . ./.env && set +a && python tests/seed_tv_demo.py 6   |   ... --clean"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

P = "tvdemo-"
NAMES = ["Galvan Spa", "Europizzi", "Bocchi MariaLuisa", "Studio Bozzetto", "Metaljumbo", "Creativo Srl",
         "Zitac", "Farmacia Centrale", "Ottica Rossi", "Hotel Lago", "Panificio Bianchi", "Edil Nord",
         "Studio Legale Verdi", "Autofficina Neri", "Comune di Prova", "Scuola Media", "Clinica Sole",
         "Trasporti Est", "Caseificio Valle", "Banca Locale"]


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


async def clean():
    for c in ("clients", "managed_devices", "device_poll_status", "alerts", "managed_agents", "wan_probe_results", "wan_targets"):
        key = "id" if c == "clients" else "client_id"
        await db[c].delete_many({key: {"$regex": f"^{P}"}})


async def seed(n):
    await clean()
    for i in range(n):
        cid = f"{P}{i:02d}"
        await db.clients.insert_one({"id": cid, "name": NAMES[i % len(NAMES)] + ("" if i < len(NAMES) else f" {i}")})
        kind = i % 4 if i < 20 else (0 if i % 3 == 0 else 3 if i % 3 == 1 else 2)
        if kind != 1:  # sonda online
            await db.managed_agents.insert_one({"agent_id": f"{cid}-ag", "client_id": cid, "role": "master",
                                                "connected": True, "last_heartbeat_at": iso(seconds=10)})
        for k in range(3):
            ip = f"10.99.{i}.{k + 1}"
            down = (kind in (0, 3) and k == 0)
            await db.managed_devices.insert_one({"id": f"{cid}-d{k}", "client_id": cid, "ip": ip, "is_vital": True,
                                                 "name": ["SRV-DC01", "NAS-BACKUP", "FW-PERIMETRO"][k], "device_type": "server"})
            await db.device_poll_status.insert_one({"client_id": cid, "device_ip": ip, "reachable": not down,
                                                    "last_ping_at": iso(hours=3) if kind == 1 else iso(seconds=15),
                                                    "last_poll": iso(hours=3) if kind == 1 else iso(seconds=15),
                                                    "unreachable_since": iso(hours=2, minutes=15) if down else None,
                                                    "consecutive_failures": 40 if down else 0, "monitor_type": "ping",
                                                    "source": "agent_v4"})
        if kind == 2:
            await db.wan_targets.insert_one({"id": f"{cid}-wan", "client_id": cid, "label": "Fibra", "enabled": True})
            await db.wan_probe_results.insert_one({"client_id": cid, "target_id": f"{cid}-wan", "label": "Fibra", "public_ip": f"203.0.113.{i}",
                                                   "status": "offline", "checked_at": iso(seconds=30)})
        sev = "critical" if kind == 0 else "high"
        await db.alerts.insert_one({"id": f"{cid}-a1", "client_id": cid, "severity": sev, "status": "active",
                                    "source_type": "vendor_raid_degraded", "title": "RAID degradato",
                                    "device_name": "Hardware Manufacturer/Dell Inc.", "device_ip": f"10.99.{i}.2",
                                    "created_at": iso(minutes=47)})
        await db.alerts.insert_one({"id": f"{cid}-a2", "client_id": cid, "severity": "high", "status": "active",
                                    "source_type": "mac_follow_ip_update", "title": "VITALE IP cambiato",
                                    "device_name": "SRV-DC01", "device_ip": f"10.99.{i}.1", "created_at": iso(minutes=5)})
    print(f"seed {n} clienti demo")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "6"
    asyncio.run(clean() if arg == "--clean" else seed(int(arg)))
