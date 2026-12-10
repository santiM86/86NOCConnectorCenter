"""Controllo del controllore (P0.2c): battiti dei loop su MongoDB + dead man's switch + ping esterno opzionale.

I loop scrivono beat(name). Il worker leader ogni 5 min chiama check_tick(): se un loop non batte da
STALE_MINUTES → Telegram 'ARGUS: motore alert fermo' (una volta per episodio) e, al ritorno, 'ripartito'.
Se HEALTHCHECK_PING_URL e' impostato (es. healthchecks.io) lo chiama: <url> se tutto ok, <url>/fail se fermo;
se muore l'intero server il servizio esterno non riceve piu' ping e avvisa da fuori.
"""
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

logger = logging.getLogger("engine_heartbeat")

STALE_MINUTES = 10
LOOPS = {"alert_engine": "motore alert", "vital_watchdog": "watchdog vitali", "agent_poll": "poll Agent"}
_THROTTLE_S = 60
_last_write: Dict[str, float] = {}


async def beat(db, name: str) -> None:
    """Battito di un loop (throttled a 1 scrittura/min per processo)."""
    now_m = time.monotonic()
    if now_m - _last_write.get(name, -1e9) < _THROTTLE_S:
        return
    _last_write[name] = now_m
    import silent_errors
    await silent_errors.flush(db)
    try:
        await db.engine_heartbeats.update_one(
            {"_id": name}, {"$set": {"at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid()}}, upsert=True)
    except Exception as e:  # noqa: BLE001
        logger.debug("heartbeat %s failed: %s", name, e)


def _parse(v) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


async def _agents_alive(db, now: datetime) -> bool:
    """True se almeno un Agent ha mandato heartbeat negli ultimi STALE_MINUTES (allora i poll devono arrivare)."""
    since = (now - timedelta(minutes=STALE_MINUTES)).isoformat()
    return bool(await db.managed_agents.find_one({"last_heartbeat_at": {"$gte": since}}, {"_id": 1}))


async def stale_loops(db, now: Optional[datetime] = None) -> List[str]:
    now = now or datetime.now(timezone.utc)
    beats = {d["_id"]: _parse(d.get("at")) async for d in db.engine_heartbeats.find({"_id": {"$in": list(LOOPS)}})}
    out = []
    for name in LOOPS:
        if name == "agent_poll" and not await _agents_alive(db, now):
            continue  # nessun Agent collegato: lo segnala gia' l'agent watchdog
        at = beats.get(name)
        if not at or (now - at) > timedelta(minutes=STALE_MINUTES):
            out.append(name)
    return out


async def heartbeat_url(db) -> str:
    """BLOCCO 1c: URL heartbeat inserito da Stato sistema (cifrato), altrimenti HEALTHCHECK_PING_URL."""
    try:
        doc = await db.ops_settings.find_one({"_id": "heartbeat"}) or {}
        if doc.get("url_enc"):
            from security import security_manager
            return security_manager.decrypt_credential(doc["url_enc"])
    except Exception as e:  # noqa: BLE001
        logger.warning("heartbeat url non leggibile: %s", type(e).__name__)
    return (os.environ.get("HEALTHCHECK_PING_URL") or "").strip()


async def ping_url(url: str, fail: bool = False) -> tuple:
    """(ok, codice HTTP o errore) senza mai riportare l'URL (contiene il codice segreto del check)."""
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url.rstrip("/") + ("/fail" if fail else ""))
        return 200 <= r.status_code < 300, f"HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__


async def _ping_external(stale: List[str], db=None) -> None:
    url = await heartbeat_url(db) if db is not None else (os.environ.get("HEALTHCHECK_PING_URL") or "").strip()
    if not url:
        return
    ok, info = await ping_url(url, fail=bool(stale))
    if not ok:
        logger.warning("healthcheck ping failed: %s", info)
    if db is not None:
        try:
            await db.engine_heartbeats.update_one({"_id": "external_ping"}, {"$set": {
                "at": datetime.now(timezone.utc).isoformat(), "ok": ok, "info": info, "fail_sent": bool(stale)}}, upsert=True)
        except Exception:  # noqa: BLE001
            pass


async def check_tick(db, now: Optional[datetime] = None) -> List[str]:
    """Dead man's switch: ritorna i loop fermi; notifica solo ai cambi di stato."""
    from telegram_notifier import send_telegram_text
    now = now or datetime.now(timezone.utc)
    await db.engine_heartbeats.update_one({"_id": "leader"}, {"$set": {"at": now.isoformat(), "pid": os.getpid()}},
                                          upsert=True)
    stale = await stale_loops(db, now)
    state = await db.engine_heartbeats.find_one({"_id": "deadman_state"}) or {}
    if stale and not state.get("alerting"):
        names = ", ".join(LOOPS[n] for n in stale)
        res = await send_telegram_text(db, f"⛔ <b>ARGUS: motore alert fermo</b> — nessun battito da oltre "
                                           f"{STALE_MINUTES} min: {names}. Gli alert potrebbero NON arrivare.")
        await db.engine_heartbeats.update_one({"_id": "deadman_state"}, {"$set": {
            "alerting": True, "since": now.isoformat(), "stale": stale, "sent": bool((res or {}).get("success"))}},
            upsert=True)
        logger.critical("[deadman] loop fermi: %s", stale)
    elif not stale and state.get("alerting"):
        await send_telegram_text(db, "✅ <b>ARGUS: motore alert ripartito</b> — tutti i loop battono di nuovo.")
        await db.engine_heartbeats.update_one({"_id": "deadman_state"}, {"$set": {
            "alerting": False, "recovered_at": now.isoformat(), "stale": []}})
    await _ping_external(stale, db)
    return stale


async def status(db) -> dict:
    import silent_errors
    now = datetime.now(timezone.utc)
    beats = {d["_id"]: d async for d in db.engine_heartbeats.find({}, {"pid": 0})}
    return {
        "loops": [{"name": n, "label": lbl, "at": (beats.get(n) or {}).get("at")} for n, lbl in LOOPS.items()],
        "leader_at": (beats.get("leader") or {}).get("at"),
        "stale": await stale_loops(db, now),
        "stale_minutes": STALE_MINUTES,
        "external_ping": bool(await heartbeat_url(db)),
        "email_configured": bool(os.environ.get("SENDGRID_API_KEY") and os.environ.get("SENDER_EMAIL")),
        "silent_errors": await silent_errors.summary(db),
    }
