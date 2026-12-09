"""P3.0-B0 conservazione dati storici: scadenza (expire_at Date + TTL), pulizia a lotti, riepilogo ping giornaliero."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from bson import ObjectId

logger = logging.getLogger(__name__)

ROME = ZoneInfo("Europe/Rome")
# collezione -> giorni da tenere (ordine: dalla piu' piccola alla piu' grande)
RETENTION_DAYS = {
    "audit_logs": 365,
    "wan_probe_history": 35,
    "agent_logs": 14,
    "sys_metrics_history": 14,
}
ALERTS_RESOLVED_DAYS = 365
PING_DAILY_DAYS = 365
# TTL creato in automatico all'avvio solo sotto questa soglia; sopra lo crea lo script serale.
AUTO_INDEX_MAX_DOCS = 200_000
# TTL vecchi su campi salvati come testo: non hanno mai cancellato nulla.
INACTIVE_TTL = {"audit_logs": "timestamp", "wan_probe_history": "timestamp"}


def expire_at(coll: str) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS[coll])


def _has_expire_ttl(indexes: dict) -> bool:
    return any(list(i["key"])[0][0] == "expire_at" and "expireAfterSeconds" in i for i in indexes.values())


async def fix_indexes(db, coll: str, apply: bool) -> list:
    """Toglie il TTL inattivo sul campo testo e crea il TTL su expire_at. Ritorna le azioni."""
    actions = []
    idx = await db[coll].index_information()
    old = INACTIVE_TTL.get(coll)
    for name, i in idx.items():
        if old and list(i["key"]) == [(old, 1)] and "expireAfterSeconds" in i:
            actions.append(f"togli TTL inattivo {name}")
            if apply:
                await db[coll].drop_index(name)
    if not _has_expire_ttl(idx):
        actions.append("crea TTL expire_at")
        if apply:
            await db[coll].create_index("expire_at", expireAfterSeconds=0, sparse=True, name="expire_at_ttl")
    return actions


async def ensure_indexes(db) -> None:
    """Avvio: TTL solo su collezioni piccole/nuove; le grandi le gestisce lo script serale."""
    for coll in RETENTION_DAYS:
        try:
            if await db[coll].estimated_document_count() <= AUTO_INDEX_MAX_DOCS:
                await fix_indexes(db, coll, apply=True)
        except Exception as e:
            logger.warning("retention: indici %s non creati: %s", coll, e)
    await db.device_ping_daily.create_index([("client_id", 1), ("device_ip", 1), ("day", 1)], unique=True)
    await db.device_ping_daily.create_index("expire_at", expireAfterSeconds=0)
    await db.ai_cache.create_index("expire_at", expireAfterSeconds=0)


def legacy_query(coll: str, now: datetime = None) -> dict:
    """Documenti vecchi senza expire_at: l'_id (ObjectId) contiene la data di inserimento."""
    now = now or datetime.now(timezone.utc)
    cut = ObjectId.from_datetime(now - timedelta(days=RETENTION_DAYS[coll]))
    return {"_id": {"$lt": cut}, "expire_at": {"$exists": False}}


def resolved_alerts_query(now: datetime = None) -> dict:
    """Solo alert risolti da piu' di 12 mesi: mai gli attivi o presi in carico."""
    now = now or datetime.now(timezone.utc)
    cut = now - timedelta(days=ALERTS_RESOLVED_DAYS)
    return {"status": "resolved", "_id": {"$lt": ObjectId.from_datetime(cut)},
            "resolved_at": {"$lt": cut.isoformat()}}


async def purge_batches(db, coll: str, query: dict, batch: int = 5000, max_docs: int = 500_000,
                        pause: float = 0.5) -> int:
    """Cancella a lotti (per _id), con pausa tra un lotto e l'altro e un massimo per esecuzione."""
    deleted = 0
    while deleted < max_docs:
        n = min(batch, max_docs - deleted)
        ids = [d["_id"] async for d in db[coll].find(query, {"_id": 1}).sort("_id", 1).limit(n)]
        if not ids:
            break
        res = await db[coll].delete_many({"_id": {"$in": ids}})
        deleted += res.deleted_count
        if len(ids) < n:
            break
        await asyncio.sleep(pause)
    return deleted


async def build_ping_daily(db, day: str) -> int:
    """Riepilogo di un giorno (ora italiana) per dispositivo: uptime %, ping medio/max, minuti giu'."""
    start = datetime.fromisoformat(day).replace(tzinfo=ROME)
    end = start + timedelta(days=1)
    pipeline = [
        {"$match": {"ts": {"$gte": start.astimezone(timezone.utc), "$lt": end.astimezone(timezone.utc)}}},
        {"$group": {
            "_id": {"c": "$client_id", "ip": "$device_ip"},
            "samples": {"$sum": 1},
            "up": {"$sum": "$up"},
            "avg_ms": {"$avg": {"$cond": [{"$eq": ["$up", 1]}, "$latency_ms", None]}},
            "max_ms": {"$max": {"$cond": [{"$eq": ["$up", 1]}, "$latency_ms", None]}},
            "first": {"$min": "$ts"},
            "last": {"$max": "$ts"},
        }},
    ]
    exp = end.astimezone(timezone.utc) + timedelta(days=PING_DAILY_DAYS)
    n = 0
    async for g in db.device_ping_history.aggregate(pipeline, allowDiskUse=True):
        samples = g["samples"]
        span_min = (g["last"] - g["first"]).total_seconds() / 60 + (1440 / samples if samples else 0)
        span_min = min(span_min, 1440)
        uptime = g["up"] / samples * 100 if samples else None
        await db.device_ping_daily.update_one(
            {"client_id": g["_id"]["c"], "device_ip": g["_id"]["ip"], "day": day},
            {"$set": {
                "samples": samples,
                "uptime_pct": round(uptime, 2) if uptime is not None else None,
                "avg_ms": round(g["avg_ms"], 1) if g["avg_ms"] is not None else None,
                "max_ms": round(g["max_ms"], 1) if g["max_ms"] is not None else None,
                "down_min": round((1 - g["up"] / samples) * span_min) if samples else 0,
                "expire_at": exp,
            }},
            upsert=True,
        )
        n += 1
    await db.retention_runs.update_one({"_id": "ping_daily:" + day},
                                       {"$set": {"devices": n, "at": datetime.now(timezone.utc)}}, upsert=True)
    return n


async def nightly(db, now: datetime = None, max_days: int = 5) -> dict:
    """Ogni sera: riepiloghi ping dei giorni chiusi mancanti (ultimi 30) + alert risolti oltre 12 mesi."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ROME).date()
    done = {d["_id"] async for d in db.retention_runs.find({"_id": {"$regex": "^ping_daily:"}}, {"_id": 1})}
    days = []
    for back in range(1, 31):
        day = (today - timedelta(days=back)).isoformat()
        if "ping_daily:" + day not in done:
            days.append(day)
        if len(days) >= max_days:
            break
    for day in days:
        await build_ping_daily(db, day)
    alerts = await purge_batches(db, "alerts", resolved_alerts_query(now), max_docs=50_000)
    return {"ping_days": days, "alerts_deleted": alerts}


async def nightly_loop(db) -> None:
    """Gira dalle 21 alle 23 ora italiana, una volta al giorno."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            local = now.astimezone(ROME)
            key = "nightly:" + local.date().isoformat()
            if 21 <= local.hour < 23 and not await db.retention_runs.find_one({"_id": key}):
                res = await nightly(db, now)
                await db.retention_runs.update_one({"_id": key}, {"$set": {**res, "at": now}}, upsert=True)
                logger.info("retention serale: %s", res)
        except Exception as e:
            logger.warning("retention serale fallita: %s", e)
        await asyncio.sleep(600)
