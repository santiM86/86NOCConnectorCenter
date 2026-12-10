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
