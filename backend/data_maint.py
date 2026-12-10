"""BLOCCO 2a/2d manutenzione dati da pagina (Stato sistema), mai cancellazioni di alert.
2a: alert con lo stesso id -> si tiene un documento (attivo, poi preso in carico, poi il piu' recente); gli altri
    ricevono un id nuovo "<id>~dup~<_id>" e, se attivi, vengono chiusi come duplicati. Alert senza id -> id nuovo.
    Poi indice UNIVOCO parziale su alerts.id (solo id stringa).
2d: device_ping_history da 30 a 14 giorni (collMod del TTL) solo se device_ping_daily copre almeno 14 giorni."""
import uuid
from datetime import datetime, timezone

UNIQUE_NAME = "id_unique_str"
_RANK = {"active": 0, "acknowledged": 1}


async def alert_ids_apply(db) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    fixed_dup = closed = no_id = 0
    async for g in db.alerts.aggregate([
        {"$match": {"id": {"$type": "string", "$ne": ""}}},
        {"$group": {"_id": "$id", "n": {"$sum": 1}, "docs": {"$push": {"_id": "$_id", "st": "$status", "c": "$created_at"}}}},
        {"$match": {"n": {"$gt": 1}}}], allowDiskUse=True):
        docs = sorted(g["docs"], key=lambda d: str(d.get("c") or ""), reverse=True)
        docs = sorted(docs, key=lambda d: _RANK.get(d.get("st"), 2))  # stabile: per stato, poi piu' recente
        for d in docs[1:]:
            upd = {"id": f"{g['_id']}~dup~{d['_id']}", "duplicate_of": g["_id"]}
            if d.get("st") in ("active", "acknowledged"):
                upd.update(status="resolved", resolved_at=now, resolution_reason="duplicate_id")
                closed += 1
            await db.alerts.update_one({"_id": d["_id"]}, {"$set": upd})
            fixed_dup += 1
    async for d in db.alerts.find({"$or": [{"id": None}, {"id": {"$exists": False}}, {"id": ""}]}, {"_id": 1}):
        await db.alerts.update_one({"_id": d["_id"]}, {"$set": {"id": str(uuid.uuid4())}})
        no_id += 1
    idx = await db.alerts.index_information()
    created = False
    if UNIQUE_NAME not in idx:
        await db.alerts.create_index("id", name=UNIQUE_NAME, unique=True, partialFilterExpression={"id": {"$type": "string"}})
        created = True
    return {"duplicates_renamed": fixed_dup, "duplicates_closed": closed, "ids_assigned": no_id, "unique_index_created": created,
            "unique_index": UNIQUE_NAME}


async def ping_daily_days(db) -> int:
    return await db.retention_runs.count_documents({"_id": {"$regex": "^ping_daily:"}})


async def ping_ttl_days(db) -> int:
    for i in (await db.device_ping_history.index_information()).values():
        if list(i["key"]) == [("ts", 1)] and "expireAfterSeconds" in i:
            return int(i["expireAfterSeconds"] // 86400)
    return 0


async def ping_retention_apply(db, days: int = 14) -> dict:
    have = await ping_daily_days(db)
    if have < days:
        raise ValueError(f"Riepilogo giornaliero ping: {have} giorni su {days} necessari")
    await db.command("collMod", "device_ping_history", index={"keyPattern": {"ts": 1}, "expireAfterSeconds": days * 86400})
    await db.ops_settings.update_one({"_id": "ping_retention"}, {"$set": {"days": days, "at": datetime.now(timezone.utc).isoformat()}}, upsert=True)
    return {"ttl_days": await ping_ttl_days(db), "daily_days": have}
