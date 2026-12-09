"""P3.0-D ping dell'agent salvato anche se il record e' stato scritto da un altro agent (prima E11000 e ping perso).
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_ping_poll_p30d.py"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402

CID, IP = "test-p30d", "10.30.0.4"


class Conn:
    client_id, agent_id, hostname, agent_version, role = CID, "agent-nuovo", "SONDA-NUOVA", "4.0", "master"


async def main():
    from routes import agent_ws as aw
    ok = 0
    await db.device_poll_status.delete_many({"client_id": CID})
    try:
        await db.device_poll_status.insert_one({"client_id": CID, "device_ip": IP, "agent_id": "agent-vecchio",
                                                "ping_reachable": False, "last_ping_at": "2026-01-01T00:00:00+00:00"})
        await aw._bridge_ping_poll(Conn(), {"target": IP, "reachable": True, "rtt_ms": 1.0, "loss_pct": 0, "ts": time.time()})
        d = await db.device_poll_status.find_one({"client_id": CID, "device_ip": IP}, {"_id": 0})
        assert d["ping_reachable"] is True and d["last_ping_at"] > "2026-01-02", f"ping perso: {d}"
        assert d["agent_id"] == "agent-nuovo"
        ok += 1
        print("1. agent reinstallato (agent_id diverso): ping salvato, record passa al nuovo agent OK")
        assert await db.device_poll_status.count_documents({"client_id": CID, "device_ip": IP}) == 1
        ok += 1
        print("2. un solo record per (cliente, IP) OK")
        src = open(os.path.join(os.path.dirname(aw.__file__), "agent_ws.py")).read()
        assert '{"client_id": client_id, "device_ip": ip, "agent_id": agent_id}' not in src, "force ping usa ancora agent_id nel filtro"
        ok += 1
        print("3. anche il ping forzato non filtra per agent_id OK")
    finally:
        await db.device_poll_status.delete_many({"client_id": CID})
    print(f"PASS {ok}/3")


asyncio.run(main())
