"""P1.27 pulizia una-tantum backup VM. Da lanciare A MANO.
  Prova (conta, non modifica nulla):
    cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && venv/bin/python scripts/cleanup_vmbackup_p127.py
  Esegui davvero:
    cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && venv/bin/python scripts/cleanup_vmbackup_p127.py --apply
1) vmbackup_jobs: tiene solo l'ultimo record per (customer, host, nome VM); prima copia lo storico giornaliero
   degli ultimi 30 giorni in vmbackup_history (scade da solo). 2) alert backup VM vecchio formato (legati al vm_id)
   attivi: li chiude (resolved, resolution_reason=superseded_p127, nessuna cancellazione) e riemette UN alert
   stabile per le VM il cui ultimo esito e' KO."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

# Client dedicato senza timeout sui socket: le aggregazioni su milioni di righe durano minuti
# (con il client dell'app andava in "NetworkTimeout: timed out").
_client = AsyncIOMotorClient(os.environ["MONGO_URL"], socketTimeoutMS=None, serverSelectionTimeoutMS=30000)
db = _client[os.environ["DB_NAME"]]

APPLY = "--apply" in sys.argv
SRC = "hornetsecurity-vm"


async def jobs():
    """Lavora un customer alla volta, usando gli indici esistenti, senza liste giganti di _id in memoria."""
    total = await db.vmbackup_jobs.estimated_document_count()
    customers = [c for c in await db.vmbackup_jobs.distinct("customer_name", {"source": SRC}) if c]
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    vms = to_drop = days = removed = 0
    for i, cn in enumerate(sorted(customers), 1):
        groups = [g async for g in db.vmbackup_jobs.aggregate([
            {"$match": {"source": SRC, "customer_name": cn}},
            {"$group": {"_id": {"h": "$host_name", "v": "$vm_name"},
                        "last": {"$max": "$captured_at"}, "n": {"$sum": 1}}}], allowDiskUse=True)]
        c_drop = sum(g["n"] - 1 for g in groups)
        vms += len(groups)
        to_drop += c_drop
        # storico giornaliero (ultimi 30 giorni): l'ultima lettura di ogni VM per ogni giorno
        async for g in db.vmbackup_jobs.aggregate([
                {"$match": {"source": SRC, "customer_name": cn, "captured_at": {"$gte": since}}},
                {"$sort": {"captured_at": -1}},
                {"$group": {"_id": {"h": "$host_name", "v": "$vm_name", "d": {"$substrBytes": ["$captured_at", 0, 10]}},
                            "doc": {"$first": "$$ROOT"}}}], allowDiskUse=True):
            days += 1
            if APPLY:
                d = {k: v for k, v in g["doc"].items() if k != "_id"}
                key = f"{cn}|{d.get('host_name') or ''}|{d.get('vm_name')}"
                day = g["_id"]["d"]
                exp = datetime.fromisoformat(day + "T00:00:00+00:00") + timedelta(days=30)
                await db.vmbackup_history.update_one({"_id": f"{key}|{day}"}, {"$setOnInsert": {
                    **d, "vm_key": key, "day": day, "expire_at": exp}}, upsert=True)
        if APPLY and c_drop:
            for g in groups:
                if g["n"] <= 1:
                    continue
                q = {"source": SRC, "customer_name": cn, "host_name": g["_id"]["h"], "vm_name": g["_id"]["v"]}
                r = await db.vmbackup_jobs.delete_many({**q, "captured_at": {"$lt": g["last"]}})
                removed += r.deleted_count
                # stessa data ripetuta: tiene solo il documento piu' recente
                rest = [d["_id"] async for d in db.vmbackup_jobs.find(q, {"_id": 1}).sort("_id", -1)]
                if len(rest) > 1:
                    r = await db.vmbackup_jobs.delete_many({"_id": {"$in": rest[1:]}})
                    removed += r.deleted_count
        print(f"  [{i}/{len(customers)}] {cn}: {len(groups)} VM, {c_drop} righe in piu'", flush=True)
    print(f"vmbackup_jobs: circa {total} documenti, {vms} VM -> da togliere {to_drop}")
    print(f"storico giornaliero (30 gg) da conservare: {days} righe VM/giorno")
    if APPLY:
        print(f"  tolti {removed} documenti, restano {await db.vmbackup_jobs.count_documents({'source': SRC})}")


async def alerts():
    from routes.hornetsecurity_vmbackup import _sync_vm_alerts_for_client
    from backup_aggregation import current_vm_jobs
    q = {"source_type": "backup", "id": {"$regex": "^vmbackup-"}, "status": {"$in": ["active", "acknowledged"]},
         "vm_key": {"$exists": False}}
    old = await db.alerts.count_documents(q)
    vms = len(await db.alerts.distinct("device_name", q))
    clients = await db.clients.find({"hornetsecurity_vm_customers": {"$exists": True, "$ne": []}},
                                    {"_id": 0, "id": 1, "hornetsecurity_vm_customers": 1}).to_list(None)
    customers = set()
    for c in clients:
        for it in c.get("hornetsecurity_vm_customers") or []:
            customers.add(it if isinstance(it, str) else (it or {}).get("customer"))
    ko = sum(1 for v in await current_vm_jobs(db, customers - {None, ""}) if v.get("alert_severity"))
    print(f"alert backup VM vecchio formato attivi: {old} su {vms} VM -> da chiudere {old}; "
          f"VM con ultimo esito KO (riceveranno 1 alert stabile): {ko}")
    if APPLY:
        now = datetime.now(timezone.utc).isoformat()
        r = await db.alerts.update_many(q, {"$set": {"status": "resolved", "resolved_at": now,
                                                     "resolution_reason": "superseded_p127",
                                                     "resolution_note": "P1.27: alert legato al vm_id, sostituito da chiave stabile"}})
        n = 0
        for c in clients:
            n += await _sync_vm_alerts_for_client(c["id"], c.get("hornetsecurity_vm_customers") or [])
        print(f"  chiusi {r.modified_count}, riemessi {n} alert stabili")


async def main():
    print("MODALITA':", "ESECUZIONE" if APPLY else "PROVA (nessuna modifica)")
    await jobs()
    await alerts()


asyncio.run(main())
