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
from database import db  # noqa: E402

APPLY = "--apply" in sys.argv
KEY = {"c": "$customer_name", "h": "$host_name", "v": "$vm_name"}


async def jobs():
    total = await db.vmbackup_jobs.count_documents({"source": "hornetsecurity-vm"})
    keep, drop_ids = 0, []
    async for g in db.vmbackup_jobs.aggregate([
            {"$match": {"source": "hornetsecurity-vm"}}, {"$sort": {"captured_at": -1}},
            {"$group": {"_id": KEY, "ids": {"$push": "$_id"}}}], allowDiskUse=True):
        keep += 1
        drop_ids.extend(g["ids"][1:])
    print(f"vmbackup_jobs: {total} documenti, {keep} VM -> da togliere {len(drop_ids)}")
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    days = 0
    async for g in db.vmbackup_jobs.aggregate([
            {"$match": {"source": "hornetsecurity-vm", "captured_at": {"$gte": since}}}, {"$sort": {"captured_at": -1}},
            {"$group": {"_id": {**KEY, "d": {"$substrBytes": ["$captured_at", 0, 10]}}, "doc": {"$first": "$$ROOT"}}}],
            allowDiskUse=True):
        days += 1
        if APPLY:
            d = {k: v for k, v in g["doc"].items() if k != "_id"}
            key = f"{d.get('customer_name')}|{d.get('host_name') or ''}|{d.get('vm_name')}"
            day = g["_id"]["d"]
            exp = datetime.fromisoformat(day + "T00:00:00+00:00") + timedelta(days=30)
            await db.vmbackup_history.update_one({"_id": f"{key}|{day}"}, {"$setOnInsert": {
                **d, "vm_key": key, "day": day, "expire_at": exp}}, upsert=True)
    print(f"storico giornaliero (30 gg) da conservare: {days} righe VM/giorno")
    if APPLY:
        for k in range(0, len(drop_ids), 5000):
            await db.vmbackup_jobs.delete_many({"_id": {"$in": drop_ids[k:k + 5000]}})
        print(f"  tolti {len(drop_ids)} documenti, restano {await db.vmbackup_jobs.count_documents({'source': 'hornetsecurity-vm'})}")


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
