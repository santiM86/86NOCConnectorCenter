"""P2.1 Errori silenziosi con contatore: ogni except che prima faceva `pass` chiama note(site, e).

note() e' sincrono e non solleva mai: conta in memoria, logga (1 volta ogni 5 min per site).
flush(db) scrive i conteggi in buckets orari su `silent_errors` (scade dopo 8 giorni).
"""
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List

logger = logging.getLogger("silent_errors")

_LOG_EVERY_S = 300
_buf: Dict[str, dict] = {}
_last_log: Dict[str, float] = {}


def note(site: str, exc: BaseException) -> None:
    try:
        msg = f"{type(exc).__name__}: {exc}"[:300]
        now = datetime.now(timezone.utc).isoformat()
        e = _buf.setdefault(site, {"count": 0})
        e["count"] += 1
        e["last_error"], e["last_at"] = msg, now
        m = time.monotonic()
        if m - _last_log.get(site, -1e9) >= _LOG_EVERY_S:
            _last_log[site] = m
            logger.warning("[silent] %s: %s", site, msg)
    except Exception:  # noqa: BLE001
        logger.exception("silent_errors.note failed")


def snapshot() -> Dict[str, dict]:
    return {k: dict(v) for k, v in _buf.items()}


def reset() -> None:
    _buf.clear()


async def flush(db) -> None:
    if not _buf:
        return
    items = list(_buf.items())
    _buf.clear()
    now = datetime.now(timezone.utc)
    hour = now.strftime("%Y%m%d%H")
    for site, e in items:
        try:
            await db.silent_errors.update_one(
                {"_id": f"{site}|{hour}"},
                {"$inc": {"count": e["count"]},
                 "$set": {"site": site, "hour": hour, "last_error": e["last_error"], "last_at": e["last_at"],
                          "expire_at": now + timedelta(days=8)}},
                upsert=True)
        except Exception as ex:  # noqa: BLE001
            logger.warning("silent_errors flush %s failed: %s", site, ex)


async def summary(db, hours: int = 24) -> List[dict]:
    """Conteggi per site nelle ultime `hours` ore (include il buffer non ancora scritto)."""
    await flush(db)
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y%m%d%H")
    pipe = [{"$match": {"hour": {"$gte": since}}}, {"$sort": {"last_at": 1}},
            {"$group": {"_id": "$site", "count_24h": {"$sum": "$count"},
                        "last_error": {"$last": "$last_error"}, "last_at": {"$last": "$last_at"}}},
            {"$sort": {"count_24h": -1}}, {"$limit": 50}]
    return [{"site": d["_id"], "count_24h": d["count_24h"], "last_error": d["last_error"], "last_at": d["last_at"]}
            async for d in db.silent_errors.aggregate(pipe)]


async def ensure_indexes(db) -> None:
    await db.silent_errors.create_index("expire_at", expireAfterSeconds=0)
    await db.silent_errors.create_index("hour")
