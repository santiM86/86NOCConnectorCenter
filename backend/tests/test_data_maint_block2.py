"""BLOCCO 2a/2d: duplicati alerts.id corretti senza cancellare (pulsante superadmin + conferma) e indice univoco parziale;
storico ping a 14 giorni solo con 14 giorni di riepilogo, mantenuto al riavvio.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_data_maint_block2.py"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi import HTTPException  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from pymongo.errors import DuplicateKeyError  # noqa: E402

TDB = "argus_block2_test"
SUPER = {"id": "s", "email": "s@x.it", "role": "superadmin"}
ADMIN = {"id": "a", "email": "a@x.it", "role": "admin"}


class Req:
    def __init__(self, b):
        self.b = b

    async def json(self):
        return self.b


async def expect(coro, code):
    try:
        await coro
    except HTTPException as e:
        assert e.status_code == code, (e.status_code, e.detail)
        return
    raise AssertionError(f"atteso {code}")


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(TDB)
    db = client[TDB]
    from routes import system_status as ss, connectivity
    ss.db = db
    connectivity.db = db
    ok = 0
    await db.alerts.create_index("id")  # indice non univoco gia' presente in produzione
    await db.alerts.insert_many([
        {"id": "A", "status": "resolved", "created_at": "2026-12-01"},
        {"id": "A", "status": "active", "created_at": "2026-11-01"},
        {"id": "B", "status": "active", "created_at": "2026-12-01"},
        {"id": "B", "status": "active", "created_at": "2026-12-02"},
        {"id": "C", "status": "active"},
        {"status": "active", "title": "senza id"},
    ])
    await expect(ss.alert_ids_apply(Req({"confirm": "APPLICA"}), ADMIN), 403)
    await expect(ss.alert_ids_apply(Req({}), SUPER), 400)
    res = await ss.alert_ids_apply(Req({"confirm": "APPLICA"}), SUPER)
    assert res == {"duplicates_renamed": 2, "duplicates_closed": 1, "ids_assigned": 1, "unique_index_created": True,
                   "unique_index": "id_unique_str"}, res
    assert await db.alerts.count_documents({}) == 6, "nessun alert deve essere cancellato"
    a = await db.alerts.find_one({"id": "A"})
    b = await db.alerts.find_one({"id": "B"})
    assert a["status"] == "active" and b["created_at"] == "2026-12-02" and b["status"] == "active"
    assert await db.alerts.count_documents({"status": "active"}) == 4  # A, B, C, ex senza id
    ok += 1
    print("1. duplicati: tenuto l'attivo/piu' recente, gli altri rinominati e chiusi, nessun alert cancellato OK")
    try:
        await db.alerts.insert_one({"id": "C", "status": "active"})
        raise AssertionError("indice univoco non attivo")
    except DuplicateKeyError:
        pass
    await db.alerts.insert_many([{"x": 1}, {"x": 2}])  # senza id: ammessi (indice parziale solo su id stringa)
    vi = await ss.verify_alert_ids(ADMIN)
    assert vi["duplicate_ids"] == 0
    ok += 1
    print("2. indice univoco parziale attivo: nuovo duplicato rifiutato, documenti senza id ammessi OK")

    await db.device_ping_history.create_index("ts", expireAfterSeconds=30 * 86400)
    await db.retention_runs.insert_many([{"_id": f"ping_daily:2026-11-{d:02d}"} for d in range(1, 14)])
    await expect(ss.ping_retention_apply(Req({"confirm": "APPLICA"}), SUPER), 409)
    await db.retention_runs.insert_one({"_id": "ping_daily:2026-11-14"})
    r = await ss.ping_retention_apply(Req({"confirm": "APPLICA"}), SUPER)
    assert r["ttl_days"] == 14 and r["daily_days"] == 14
    await connectivity.ensure_index()  # riavvio: non torna a 30
    assert (await ss.ping_retention_status(ADMIN))["ttl_days"] == 14
    ok += 1
    print("3. ping a 14 giorni solo con 14 giorni di riepilogo; resta 14 dopo il riavvio OK")
    await client.drop_database(TDB)
    print(f"PASS {ok}/3")


asyncio.run(main())
