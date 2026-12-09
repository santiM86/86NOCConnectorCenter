"""P3.0-C lista alert = conteggio: alert con campi di tipo inatteso convertiti, non scartati.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_alerts_list_p30c.py"""
import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402

CID = "test-p30c"
A = {"id": "t", "email": "t@x", "role": "admin"}


async def main():
    from routes import alerts as al
    ok = 0
    await db.alerts.delete_many({"client_id": CID})
    base = {"client_id": CID, "status": "active", "severity": "medium", "source_type": "port_new_vm", "title": "t",
            "message": "m", "created_at": "2026-12-09T10:00:00+00:00"}
    try:
        await db.alerts.insert_many([
            {**base, "id": "c1", "raw_data": {"idx": 3, "port_name": "Gi1/0/3"}},
            {**base, "id": "c2", "acknowledged_at": datetime.now(timezone.utc), "status": "active"},
            {**base, "id": "c3", "device_ip": 167772161, "resolution_note": ["x"]},
        ])
        lst = await al.get_alerts(status="active", client_id=CID, sort_by="severity", limit=100, current_user=A)
        cnt = await al.count_alerts(client_id=CID, status="active", current_user=A)
        assert len(lst) == cnt["total"] == 3, (len(lst), cnt)
        ok += 1
        print("1. lista = conteggio (3/3), nessun alert scartato OK")
        c1 = next(x for x in lst if x.id == "c1")
        assert '"port_name": "Gi1/0/3"' in c1.raw_data
        ok += 1
        print("2. raw_data oggetto mostrato come JSON OK")
        src = open(os.path.join(os.path.dirname(os.path.dirname(al.__file__)), "../frontend/src/pages/ClientOverviewPage.js")).read()
        assert "Errore nel caricamento alert: " in src, "il messaggio non mostra il motivo dell'errore"
        ok += 1
        print("3. 'Carica altri' mostra il motivo dell'errore OK")
    finally:
        await db.alerts.delete_many({"client_id": CID})
    print(f"PASS {ok}/3")


asyncio.run(main())
