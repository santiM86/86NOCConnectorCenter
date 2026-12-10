"""BLOCCO 0 Stato sistema (solo admin): esito backup MongoDB e prova di ripristino."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

import db_backup
from database import db
from deps import get_current_user

router = APIRouter(prefix="/api/admin/system", tags=["system-status"])


@router.get("/backup")
async def backup_status(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Solo admin")
    return await db_backup.status(db)


def _admin(user: dict) -> None:
    if user.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Solo admin")


async def _hb_info() -> dict:
    import engine_heartbeat as eh
    doc = await db.ops_settings.find_one({"_id": "heartbeat"}) or {}
    url = await eh.heartbeat_url(db)
    last = await db.engine_heartbeats.find_one({"_id": "external_ping"}, {"_id": 0}) or None
    return {"configured": bool(url), "source": "argus" if doc.get("url_enc") else ("env" if url else None),
            "hint": ("…" + url[-6:]) if url else None, "set_by": doc.get("set_by"), "set_at": doc.get("set_at"),
            "last_ping": last}


@router.get("/health")
async def system_health(current_user: dict = Depends(get_current_user)):
    """BLOCCO 1: stato pubblico (/api/health) + heartbeat esterno (URL mai restituito)."""
    _admin(current_user)
    import health
    return {"health": await health.compute(db), "heartbeat": await _hb_info()}


@router.post("/heartbeat")
async def save_heartbeat(request: Request, current_user: dict = Depends(get_current_user)):
    """Salva e prova l'URL heartbeat (es. healthchecks.io): salvato cifrato solo se la prova riesce."""
    _admin(current_user)
    import engine_heartbeat as eh
    from security import security_manager
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    url = str(body.get("url") or "").strip() if isinstance(body, dict) else ""
    if not url.startswith("https://") or len(url) > 300 or any(c.isspace() for c in url):
        raise HTTPException(status_code=400, detail="URL non valido: serve un indirizzo https://")
    ok, info = await eh.ping_url(url)
    if not ok:
        await _audit(current_user, {"action": "heartbeat_rejected", "info": info})
        raise HTTPException(status_code=400, detail=f"Prova non riuscita ({info}): URL non salvato")
    await db.ops_settings.update_one({"_id": "heartbeat"}, {"$set": {
        "url_enc": security_manager.encrypt_credential(url), "set_by": current_user.get("email"),
        "set_at": datetime.now(timezone.utc).isoformat()}}, upsert=True)
    await _audit(current_user, {"action": "heartbeat_saved"})
    return {"ok": True, "message": f"URL salvato e verificato ({info})", "heartbeat": await _hb_info()}


@router.delete("/heartbeat")
async def delete_heartbeat(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    await db.ops_settings.delete_one({"_id": "heartbeat"})
    await _audit(current_user, {"action": "heartbeat_removed"})
    return {"ok": True, "heartbeat": await _hb_info()}


async def _audit(user: dict, details: dict) -> None:
    from audit import AuditAction
    from deps import audit_logger
    await audit_logger.log(AuditAction.SYSTEM_SETTINGS_CHANGE, user_id=user.get("id"), user_email=user.get("email"),
                           ip_address=user.get("_request_ip"), resource_type="system_settings", details=details)


# ---------- BLOCCO 0-bis: verifiche di sola lettura e retention B0 dalla pagina ----------
_jobs: set = set()


@router.post("/verify/counts")
async def verify_counts(request: Request, current_user: dict = Depends(get_current_user)):
    """(ex b1d) Conteggi alert attivi di un cliente nello stesso istante: documenti, distinti, duplicati, senza id."""
    _admin(current_user)
    import alert_counts
    try:
        cid = str((await request.json()).get("client_id") or "")
    except Exception:  # noqa: BLE001
        cid = ""
    cl = await db.clients.find_one({"id": cid}, {"_id": 0, "id": 1, "name": 1})
    if not cl:
        raise HTTPException(status_code=404, detail="Cliente non trovato")
    q = {"client_id": cid, "status": "active"}
    groups = await db.alerts.aggregate([{"$match": q}, {"$group": {"_id": {"$ifNull": ["$id", "$_id"]}, "n": {"$sum": 1},
                                                                    "src": {"$first": "$source_type"}, "title": {"$first": "$title"}}}]).to_list(None)
    dups = sorted((g for g in groups if g["n"] > 1), key=lambda g: -g["n"])
    sev = {r["_id"] or "null": r["n"] async for r in db.alerts.aggregate([{"$match": q}, {"$group": {"_id": "$severity", "n": {"$sum": 1}}}])}
    return {"client": cl, "documents": await db.alerts.count_documents(q), "distinct": len(groups),
            "unified": await alert_counts.counts_for_client(db, cid),
            "duplicate_ids": len(dups), "duplicate_extra_docs": sum(g["n"] - 1 for g in dups),
            "duplicates": [{"id": str(g["_id"]), "n": g["n"], "source_type": g.get("src"), "title": (g.get("title") or "")[:80]} for g in dups[:10]],
            "without_id": await db.alerts.count_documents({**q, "$or": [{"id": None}, {"id": {"$exists": False}}]}),
            "severities": sev, "acknowledged": await db.alerts.count_documents({"client_id": cid, "status": "acknowledged"})}


@router.post("/verify/alert-ids")
async def verify_alert_ids(current_user: dict = Depends(get_current_user)):
    """(ex b3) Duplicati di alerts.id e alert senza id (l'indice univoco fallirebbe)."""
    _admin(current_user)
    no_id = await db.alerts.count_documents({"$or": [{"id": None}, {"id": {"$exists": False}}, {"id": ""}]})
    groups = await db.alerts.aggregate([
        {"$match": {"id": {"$type": "string", "$ne": ""}}},
        {"$group": {"_id": "$id", "n": {"$sum": 1}, "src": {"$first": "$source_type"}, "cli": {"$first": "$client_id"}, "st": {"$addToSet": "$status"}}},
        {"$match": {"n": {"$gt": 1}}}, {"$sort": {"n": -1}}], allowDiskUse=True).to_list(None)
    by_src: dict = {}
    for g in groups:
        by_src[g.get("src") or "-"] = by_src.get(g.get("src") or "-", 0) + 1
    return {"without_id": no_id, "duplicate_ids": len(groups), "extra_docs": sum(g["n"] - 1 for g in groups),
            "by_source_type": by_src,
            "top": [{"id": g["_id"], "n": g["n"], "source_type": g.get("src"), "client_id": g.get("cli"), "statuses": g.get("st")} for g in groups[:15]]}


async def _retention_plan() -> list:
    import retention
    rows = []
    todo = [(c, retention.legacy_query(c), retention.RETENTION_DAYS[c]) for c in retention.RETENTION_DAYS]
    todo.append(("alerts", retention.resolved_alerts_query(), retention.ALERTS_RESOLVED_DAYS))
    for c, q, days in todo:
        try:
            s = await db.command("collStats", c)
        except Exception:  # noqa: BLE001
            s = {}
        count, mb = s.get("count", 0), (s.get("size", 0) + s.get("totalIndexSize", 0)) / 1e6
        n = await db[c].count_documents(q)
        acts = await retention.fix_indexes(db, c, apply=False) if c in retention.RETENTION_DAYS else []
        rows.append({"collection": c, "days": days, "documents": count, "to_delete": n,
                     "est_mb": round(n / count * mb, 1) if count else 0.0, "index_actions": acts})
    return rows


@router.post("/verify/retention")
async def verify_retention(current_user: dict = Depends(get_current_user)):
    """(ex b0 prova) Cosa cancellerebbe la conservazione dati e quanto spazio si libera. Non modifica nulla."""
    _admin(current_user)
    rows = await _retention_plan()
    return {"rows": rows, "total_est_mb": round(sum(r["est_mb"] for r in rows), 1)}


async def _apply_job(colls: list, user: str) -> None:
    import retention
    from db_backup import _telegram
    state = {"status": "running", "by": user, "started_at": datetime.now(timezone.utc).isoformat(), "rows": []}
    await db.retention_runs.update_one({"_id": "retention_apply"}, {"$set": state}, upsert=True)
    try:
        for c in colls:
            q = retention.resolved_alerts_query() if c == "alerts" else retention.legacy_query(c)
            acts = [] if c == "alerts" else await retention.fix_indexes(db, c, apply=True)
            deleted = await retention.purge_batches(db, c, q, batch=5000, max_docs=2_000_000, pause=0.5)
            left = await db[c].count_documents(q)
            state["rows"].append({"collection": c, "deleted": deleted, "remaining": left, "index_actions": acts})
            await db.retention_runs.update_one({"_id": "retention_apply"}, {"$set": {"rows": state["rows"]}})
        state["status"] = "done"
    except Exception as e:  # noqa: BLE001
        state.update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
    state["finished_at"] = datetime.now(timezone.utc).isoformat()
    await db.retention_runs.update_one({"_id": "retention_apply"}, {"$set": state})
    lines = "\n".join(f"{r['collection']}: cancellati {r['deleted']}" + (f", restano {r['remaining']} (prossima esecuzione)" if r["remaining"] else "")
                      for r in state["rows"])
    await _telegram(db, ("✅ <b>Conservazione dati applicata</b>\n" if state["status"] == "done" else f"❌ <b>Conservazione dati interrotta</b>\n{state.get('error')}\n") + lines)


@router.post("/retention/apply")
async def retention_apply(request: Request, current_user: dict = Depends(get_current_user)):
    """Solo superadmin, con conferma: TTL corretti e cancellazione a lotti in background (max 2 milioni per collezione)."""
    if current_user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Solo superadmin")
    import asyncio
    import retention
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    if not isinstance(b, dict) or b.get("confirm") != "APPLICA":
        raise HTTPException(status_code=400, detail="Conferma mancante: scrivere APPLICA")
    allowed = list(retention.RETENTION_DAYS) + ["alerts"]
    colls = [c for c in allowed if c in (b.get("collections") or allowed)]
    if not colls:
        raise HTTPException(status_code=422, detail="Nessuna collezione valida")
    cur = await db.retention_runs.find_one({"_id": "retention_apply"})
    if cur and cur.get("status") == "running" and str(cur.get("started_at", "")) > \
            (datetime.now(timezone.utc) - __import__("datetime").timedelta(hours=12)).isoformat():
        raise HTTPException(status_code=409, detail="Conservazione gia' in corso")  # oltre 12 h: riavvio a meta', si riparte
    t = asyncio.create_task(_apply_job(colls, current_user.get("email")))
    _jobs.add(t)
    t.add_done_callback(_jobs.discard)
    await _audit(current_user, {"action": "retention_apply_started", "collections": colls})
    return {"ok": True, "collections": colls}


@router.get("/retention/apply")
async def retention_apply_status(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    return await db.retention_runs.find_one({"_id": "retention_apply"}, {"_id": 0}) or {}


async def _superadmin_confirm(request: Request, user: dict) -> dict:
    if user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Solo superadmin")
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    if not isinstance(b, dict) or b.get("confirm") != "APPLICA":
        raise HTTPException(status_code=400, detail="Conferma mancante: scrivere APPLICA")
    return b


@router.post("/alert-ids/apply")
async def alert_ids_apply(request: Request, current_user: dict = Depends(get_current_user)):
    """BLOCCO 2a: corregge id duplicati/mancanti (nessun alert cancellato) e crea l'indice univoco parziale."""
    await _superadmin_confirm(request, current_user)
    import data_maint
    res = await data_maint.alert_ids_apply(db)
    await _audit(current_user, {"action": "alert_ids_fixed", **res})
    return res


@router.get("/ping-retention")
async def ping_retention_status(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    import data_maint
    return {"ttl_days": await data_maint.ping_ttl_days(db), "daily_days": await data_maint.ping_daily_days(db), "target_days": 14}


@router.post("/ping-retention/apply")
async def ping_retention_apply(request: Request, current_user: dict = Depends(get_current_user)):
    """BLOCCO 2d: storico ping da 30 a 14 giorni, solo con almeno 14 giorni di riepilogo giornaliero."""
    await _superadmin_confirm(request, current_user)
    import data_maint
    try:
        res = await data_maint.ping_retention_apply(db)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    await _audit(current_user, {"action": "ping_retention_14d", **res})
    return res
