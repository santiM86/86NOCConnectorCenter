"""P3.0-B misura tempi API con dati realistici temporanei (prefisso perf-). SOLO anteprima.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/perf_p30.py [seed|run|clean]"""
import asyncio
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402

P, NC, ND, NA = "perf-", 100, 40, 60000
COLLS = ("clients", "managed_devices", "device_poll_status", "managed_agents", "wan_targets", "wan_probe_results", "alerts")


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


async def clean():
    for c in COLLS:
        k = "id" if c == "clients" else "client_id"
        await db[c].delete_many({k: {"$regex": f"^{P}"}})


async def seed():
    await clean()
    rnd = random.Random(1)
    await db.clients.insert_many([{"id": f"{P}{i}", "name": f"PERF CLIENTE {i:03d}"} for i in range(NC)])
    md, ps = [], []
    for i in range(NC):
        cid = f"{P}{i}"
        for j in range(ND):
            ip = f"10.{200 + i // 50}.{i % 50}.{j + 1}"
            md.append({"id": f"{cid}-{j}", "client_id": cid, "ip": ip, "name": f"DEV{i}-{j}", "is_vital": j < 10,
                       "device_type": "server" if j < 10 else "workstation", "mac": f"02:00:00:{i:02x}:00:{j:02x}"})
            ok = rnd.random() > 0.1
            ps.append({"client_id": cid, "device_ip": ip, "reachable": ok, "last_ping_at": iso(seconds=30),
                       "last_poll": iso(seconds=30), "monitor_type": "ping", "source": "agent_v4",
                       "cpu_usage": rnd.randint(1, 90), "interfaces": [{"idx": k, "name": f"port{k}", "oper": "up"} for k in range(24)]})
    await db.managed_devices.insert_many(md)
    await db.device_poll_status.insert_many(ps)
    await db.managed_agents.insert_many([{"agent_id": f"{P}{i}-ag", "client_id": f"{P}{i}", "role": "master",
                                          "hostname": f"SONDA{i}", "last_heartbeat_at": iso(seconds=20)} for i in range(NC)])
    await db.wan_targets.insert_many([{"id": f"{P}{i}-w", "client_id": f"{P}{i}", "label": "Fibra", "enabled": True} for i in range(NC)])
    await db.wan_probe_results.insert_many([{"client_id": f"{P}{i}", "target_id": f"{P}{i}-w", "label": "Fibra",
                                             "status": "online", "checked_at": iso(seconds=30)} for i in range(NC)])
    sev = ["critical", "high", "medium", "low"]
    for b in range(0, NA + 100000, 10000):
        await db.alerts.insert_many([{
            "id": f"{P}a{k}", "client_id": f"{P}{k % NC}", "status": "active" if k < NA else "resolved",
            "severity": sev[k % 4], "source_type": ["vital_watchdog", "backup", "snmp_trap", "datto"][k % 4],
            "title": f"Alert {k}", "message": "m", "device_name": f"DEV{k % NC}-{k % ND}", "device_ip": "",
            "created_at": iso(minutes=k % 20000), "resolved_at": iso(minutes=1) if k >= NA else None}
            for k in range(b, min(b + 10000, NA + 100000))])
    print(f"seed: {NC} clienti, {NC * ND} dispositivi, {NA} alert attivi + 100000 risolti")


async def run():
    api = "http://localhost:8001/api"
    async with httpx.AsyncClient(timeout=90) as h:
        r = await h.post(f"{api}/auth/login", json={"email": "info@86bit.it", "password": "Ariel17051986@!@86"})
        tok = r.json()["token"]
        import pyotp
        r = await h.post(f"{api}/auth/verify-2fa", headers={"Authorization": f"Bearer {tok}"},
                         json={"code": pyotp.TOTP("NMHDJNO53WLTOSREUXWERE6FDH5TAKC3").now()})
        tok = r.json().get("token") or r.json().get("access_token")
        hd = {"Authorization": f"Bearer {tok}"}
        cid = f"{P}7"
        paths = [
            "overview/clients?refresh=true", "overview/clients", f"overview/clients/{cid}/vitals",
            f"devices?client_id={cid}", "devices", f"alerts?client_id={cid}&status=active&sort_by=severity&limit=100",
            f"alerts/count?client_id={cid}&status=active", "alerts?status=active&limit=500", "alerts/count?status=active",
            "alerts?status=active&sort_by=severity&limit=500", f"clients/{cid}", f"clients/{cid}/devices/diagnose-offline",
            f"clients/{cid}/agents-coverage", f"connectors/scan-health/{cid}", f"clients/{cid}/ilo-health",
            f"printers/{cid}", f"backup/dashboard/{cid}", f"clients/{cid}/backup/vmbackup/status", "connector/status",
            "tv/dashboard?refresh=true", "external-monitor/status", "mobile/dashboard",
        ]
        res = []
        for p in paths:
            ts = []
            code = None
            n = 0
            for _ in range(3):
                t = time.perf_counter()
                try:
                    rr = await h.get(f"{api}/{p}", headers=hd)
                    code, n = rr.status_code, len(rr.content)
                except Exception as e:  # noqa: BLE001
                    code = type(e).__name__
                ts.append(time.perf_counter() - t)
            res.append((max(ts), sorted(ts)[1], p, code, n))
            print(f"  ... {sorted(ts)[1] * 1000:8.0f} ms {code} /api/{p}", flush=True)
        for mx, med, p, code, n in sorted(res, reverse=True):
            print(f"{med * 1000:8.0f} ms (max {mx * 1000:6.0f})  {code}  {n / 1024:7.0f} KB  /api/{p}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    asyncio.run({"seed": seed, "run": run, "clean": clean}[cmd]())
