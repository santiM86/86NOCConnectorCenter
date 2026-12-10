import re
import silent_errors
"""Alert CRUD and trends routes."""
from fastapi import APIRouter, Depends, HTTPException
from typing import List, Optional
from collections import defaultdict
import uuid
import json
import logging
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("alerts")

from database import db
from models import AlertCreate, AlertResponse, AlertUpdate
from audit import AuditAction
from notifications import NotificationChannel, NotificationPriority
from deps import (
    get_current_user, audit_logger, notification_service,
    manager, correlation_manager, maintenance_manager
)
from alert_filter import insert_alert_if_emit

# Motivo chiusura: codici stabili + derivazione da note storiche (alert pre-esistenti)
_REASON_NOTE_RX = {
    "recovered": r"^rientrat",
    "unconfirmed": r"non riconfermat",
    "false_positive": r"falso positivo",
    "expired": r"auto-scadut",
}


def derive_resolution_reason(a: dict) -> str:
    note = (a.get("resolution_note") or "").lower()
    for code, rx in _REASON_NOTE_RX.items():
        if re.search(rx, note):
            return code
    if a.get("auto_expired"):
        return "expired"
    if a.get("resolved_by"):
        return "manual"
    return "recovered"


router = APIRouter(prefix="/api", tags=["alerts"])


@router.post("/alerts", response_model=AlertResponse)
async def create_alert(alert: AlertCreate, current_user: dict = Depends(get_current_user)):
    device = await db.devices.find_one({"id": alert.device_id}, {"_id": 0})
    client = await db.clients.find_one({"id": alert.client_id}, {"_id": 0})
    alert_doc = {
        "id": str(uuid.uuid4()), "client_id": alert.client_id,
        "device_id": alert.device_id, "severity": alert.severity,
        "source_type": alert.source_type, "title": alert.title,
        "message": alert.message, "raw_data": alert.raw_data or "",
        "status": "active", "acknowledged_by": None,
        "acknowledged_at": None, "resolved_at": None,
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    in_maintenance, maint_window = await maintenance_manager.is_in_maintenance(
        alert.client_id, alert.device_id, alert.severity
    )
    if in_maintenance:
        alert_doc["suppressed_by_maintenance"] = True
        alert_doc["maintenance_window_id"] = maint_window["id"]
    alert_doc = await correlation_manager.prepare_alert_for_storage(alert_doc)
    is_duplicate, original_id = await correlation_manager.check_duplicate(alert_doc)
    if is_duplicate:
        # Override the id with original_id for duplicate alerts
        alert_doc_copy = dict(alert_doc)
        alert_doc_copy["id"] = original_id
        return AlertResponse(
            **alert_doc_copy,
            client_name=client["name"] if client else "",
            device_name=device["name"] if device else "",
            device_type=device["device_type"] if device else "",
            ip_address=device["ip_address"] if device else ""
        )
    is_storm, storm_count = await correlation_manager.check_alert_storm(alert.client_id, alert.device_id)
    if is_storm:
        alert_doc["in_storm"] = True
    await insert_alert_if_emit(db, alert_doc)
    try:
        import webpush as _wp
        await _wp.notify_new_alert(db, alert_doc)
    except Exception as _se:
        silent_errors.note("routes.alerts.create_alert", _se)
    # Remediation evaluator (auto-propose fix based on rules)
    try:
        from routes.remediation import evaluate_alert_for_remediation as _evr
        await _evr(alert_doc)
    except Exception as _se:
        silent_errors.note("routes.alerts.create_alert", _se)
    correlation_id = await correlation_manager.correlate_alerts(alert_doc)
    if correlation_id:
        alert_doc["correlation_group_id"] = correlation_id
    response = AlertResponse(
        **alert_doc,
        client_name=client["name"] if client else "",
        device_name=device["name"] if device else "",
        device_type=device["device_type"] if device else "",
        ip_address=device["ip_address"] if device else ""
    )
    await manager.broadcast({"type": "new_alert", "alert": response.model_dump()})
    if alert.severity in ["critical", "high"] and not in_maintenance:
        await notification_service.send_notification(
            channels=[NotificationChannel.EMAIL, NotificationChannel.PUSH],
            title=alert.title, message=alert.message,
            priority=NotificationPriority.CRITICAL if alert.severity == "critical" else NotificationPriority.HIGH,
            alert_id=alert_doc["id"],
            data={"device": device["name"] if device else "", "client": client["name"] if client else ""}
        )
    await audit_logger.log(
        AuditAction.CREATE_ALERT, user_id=current_user["id"], user_email=current_user["email"],
        ip_address=current_user.get("_request_ip"),
        resource_type="alert", resource_id=alert_doc["id"],
        details={"severity": alert.severity, "title": alert.title}
    )
    return response


_STR_FIELDS = [k for k, f in AlertResponse.model_fields.items() if f.annotation in (str, Optional[str])]


def _coerce_alert(a: dict) -> dict:
    """P3.0-C: campi salvati con tipo inatteso (raw_data oggetto, date, numeri) -> testo, cosi' la lista
    restituisce gli stessi alert del conteggio invece di scartarli."""
    for k in _STR_FIELDS:
        v = a.get(k)
        if v is None or isinstance(v, str):
            continue
        if isinstance(v, (dict, list)):
            a[k] = json.dumps(v, ensure_ascii=False, default=str)
        elif isinstance(v, datetime):
            a[k] = v.isoformat()
        else:
            a[k] = str(v)
    return a


@router.get("/alerts", response_model=List[AlertResponse])
async def get_alerts(
    status: Optional[str] = None, severity: Optional[str] = None,
    client_id: Optional[str] = None, device_type: Optional[str] = None,
    vital_only: bool = False, sort_by: str = "created_at",
    resolution_reason: Optional[str] = None,
    limit: int = 100, skip: int = 0, current_user: dict = Depends(get_current_user)
):
    skip = max(0, int(skip or 0))
    query = {}
    if status: query["status"] = status
    if severity: query["severity"] = severity
    if client_id: query["client_id"] = client_id
    if resolution_reason:
        query["status"] = "resolved"
        rx = _REASON_NOTE_RX.get(resolution_reason)
        ors = [{"resolution_reason": resolution_reason}]
        if rx:
            ors.append({"resolution_reason": {"$exists": False}, "resolution_note": {"$regex": rx, "$options": "i"}})
        if resolution_reason == "recovered":  # storici senza nota: chiusure automatiche
            ors.append({"resolution_reason": {"$exists": False}, "resolution_note": {"$exists": False},
                        "resolved_by": {"$exists": False}, "auto_expired": {"$exists": False}})
        if resolution_reason == "manual":
            ors.append({"resolution_reason": {"$exists": False}, "resolved_by": {"$exists": True}})
        query["$or"] = ors
    if sort_by == "severity":
        # Critici prima, poi per data: il conteggio critici resta corretto anche col limit.
        pipeline = [
            {"$match": query},
            {"$addFields": {"_sev": {"$switch": {"branches": [
                {"case": {"$eq": ["$severity", "critical"]}, "then": 0},
                {"case": {"$eq": ["$severity", "high"]}, "then": 1},
                {"case": {"$eq": ["$severity", "medium"]}, "then": 2},
            ], "default": 3}}}},
            {"$sort": {"_sev": 1, "created_at": -1, "id": 1}},  # id: ordine stabile per la paginazione
            {"$skip": skip},
            {"$limit": limit},
            {"$project": {"_id": 0, "_sev": 0}},
        ]
        alerts = await db.alerts.aggregate(pipeline).to_list(limit)
    else:
        alerts = await db.alerts.find(query, {"_id": 0}).sort([("created_at", -1), ("id", 1)]).skip(skip).to_list(limit)
    for a in alerts:
        if a.get("status") == "resolved" and not a.get("resolution_reason"):
            a["resolution_reason"] = derive_resolution_reason(a)

    # VITAL-ONLY (Panoramica): mostra solo alert relativi a dispositivi VITALI.
    # Insieme per-cliente di nomi/IP dei device marcati is_vital.
    vital_names: dict = {}
    vital_ips: dict = {}
    if vital_only:
        vq = {"is_vital": True}
        if client_id:
            vq["client_id"] = client_id
        async for m in db.managed_devices.find(vq, {"_id": 0, "client_id": 1, "ip": 1, "name": 1}):
            cid = m.get("client_id")
            if not cid:
                continue
            if m.get("name"):
                vital_names.setdefault(cid, set()).add(str(m["name"]).strip().lower())
            if m.get("ip"):
                vital_ips.setdefault(cid, set()).add(m["ip"])

    device_ids = list(set(a.get("device_id", "") for a in alerts if a.get("device_id")))
    client_ids = list(set(a.get("client_id", "") for a in alerts if a.get("client_id")))
    devices = await db.devices.find({"id": {"$in": device_ids}}, {"_id": 0}).to_list(1000)
    clients = await db.clients.find({"id": {"$in": client_ids}}, {"_id": 0}).to_list(1000)
    device_map = {d["id"]: d for d in devices}
    client_map = {c["id"]: c["name"] for c in clients}
    result = []
    for a in alerts:
        device = device_map.get(a.get("device_id", ""), {})
        # device_type fallback: if alert has its own device_type (backup, ecc.), usalo
        eff_device_type = a.get("device_type") or device.get("device_type", "")
        if device_type and eff_device_type != device_type:
            continue
        a["client_name"] = client_map.get(a.get("client_id", ""), "")
        a["device_name"] = a.get("device_name") or device.get("name", "") or a.get("device_ip", "")
        a["device_type"] = eff_device_type
        a["ip_address"] = device.get("ip_address", "") or a.get("device_ip", "")
        if vital_only:
            cid = a.get("client_id")
            dn = (a.get("device_name") or "").strip().lower()
            dip = a.get("ip_address") or a.get("device_ip") or ""
            # Alert a livello sito/cliente (senza device) mantenuti (es. WAN down);
            # alert su un device specifico solo se quel device e' VITALE.
            if dn or dip:
                is_v = (dn and dn in vital_names.get(cid, set())) or (dip and dip in vital_ips.get(cid, set()))
                if not is_v:
                    continue
        try:
            result.append(AlertResponse(**_coerce_alert(a)))
        except Exception as e:
            silent_errors.note("routes.alerts.get_alerts.invalid", e)
            logger.warning(f"Skip invalid alert {a.get('id','?')}: {e}")
            continue
    return result


@router.get("/alerts/count")
async def count_alerts(client_id: Optional[str] = None, status: Optional[str] = None,
                       current_user: dict = Depends(get_current_user)):
    """P1.15: conteggio vero (nessun tetto) per severita'."""
    if current_user.get("role") == "client":
        client_id = current_user.get("client_id")
    import alert_counts
    by_c = await alert_counts.counts_by_client(db, [client_id] if client_id else None, status or "active")
    t = alert_counts.totals(by_c)
    return {"total": t.pop("total"), "by_severity": t}


@router.post("/alerts/{alert_id}/notes")
async def add_alert_note(alert_id: str, body: dict, current_user: dict = Depends(get_current_user)):
    """Nota del tecnico dal dettaglio alert: stessa raccolta delle note Telegram (alerts.notes), con audit."""
    if current_user.get("role") in ("viewer", "readonly", "customer"):
        raise HTTPException(status_code=403, detail="Permessi insufficienti")
    text = str((body or {}).get("text") or "").strip()
    if not text or len(text) > 2000:
        raise HTTPException(status_code=400, detail="Scrivi una nota (massimo 2000 caratteri)")
    if not await db.alerts.find_one({"id": alert_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Alert non trovato")
    import telegram_threads as _tt
    card = await _tt.find_thread(db, alert_id)
    try:
        await _tt.add_note(db, card, [alert_id], current_user, text, via="argus")
    except Exception as e:  # noqa: BLE001 - la nota resta salvata anche se Telegram non risponde
        logging.getLogger(__name__).debug("telegram note edit failed: %s", e)
        if card is None:
            raise
    await audit_logger.log(AuditAction.UPDATE_ALERT, user_id=current_user["id"], user_email=current_user.get("email") or "",
                           resource_type="alert", resource_id=alert_id,
                           details={"via": "argus", "action": "note", "chars": len(text)})
    doc = await db.alerts.find_one({"id": alert_id}, {"_id": 0, "notes": 1})
    return {"notes": doc.get("notes") or []}


@router.get("/alerts/{alert_id}", response_model=AlertResponse)
async def get_alert(alert_id: str, current_user: dict = Depends(get_current_user)):
    alert = await db.alerts.find_one({"id": alert_id}, {"_id": 0})
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    device = await db.devices.find_one({"id": alert.get("device_id", "")}, {"_id": 0})
    client = await db.clients.find_one({"id": alert.get("client_id", "")}, {"_id": 0})
    alert["client_name"] = client["name"] if client else ""
    alert["device_name"] = device["name"] if device else ""
    alert["device_type"] = device["device_type"] if device else ""
    alert["ip_address"] = device["ip_address"] if device else ""
    return AlertResponse(**alert)


@router.patch("/alerts/{alert_id}")
async def update_alert(alert_id: str, update: AlertUpdate, current_user: dict = Depends(get_current_user)):
    alert = await db.alerts.find_one({"id": alert_id}, {"_id": 0})
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    update_data = {}
    if update.status:
        update_data["status"] = update.status
        if update.status == "acknowledged":
            update_data["acknowledged_by"] = current_user["name"]
            update_data["acknowledged_at"] = datetime.now(timezone.utc).isoformat()
        elif update.status == "resolved":
            update_data["resolved_at"] = datetime.now(timezone.utc).isoformat()
            update_data["resolution_reason"] = "manual"
            update_data["resolved_by"] = current_user.get("name") or current_user.get("email")
    await db.alerts.update_one({"id": alert_id}, {"$set": update_data})
    updated_alert = await db.alerts.find_one({"id": alert_id}, {"_id": 0})
    await manager.broadcast({"type": "alert_updated", "alert": updated_alert})
    try:  # BLOCCO T2: stato anche sul messaggio Telegram originale
        import telegram_threads as _tt
        if update.status == "acknowledged":
            await _tt.on_ack(db, [alert_id], current_user.get("name") or current_user.get("email"))
        elif update.status == "resolved":
            await _tt.on_manual_close(db, alert_id, current_user.get("name") or current_user.get("email"))
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).debug("telegram status edit failed: %s", e)
    await audit_logger.log(
        AuditAction.UPDATE_ALERT, user_id=current_user["id"], user_email=current_user["email"],
        ip_address=current_user.get("_request_ip"),
        resource_type="alert", resource_id=alert_id,
        details={"new_status": update.status}
    )
    return {"message": "Alert updated"}


@router.get("/stats/summary")
async def get_stats_summary(current_user: dict = Depends(get_current_user)):
    import alert_counts
    counts = alert_counts.totals(await alert_counts.counts_by_client(db))
    total_active = counts.pop("total")
    total_clients = await db.clients.count_documents({})
    total_devices = await db.devices.count_documents({})
    return {
        "critical": counts.get("critical", 0), "high": counts.get("high", 0),
        "medium": counts.get("medium", 0), "low": counts.get("low", 0),
        "total_active": total_active, "total_clients": total_clients, "total_devices": total_devices
    }


@router.get("/stats/trends")
async def get_alert_trends(hours: int = 24, current_user: dict = Depends(get_current_user)):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    alerts = await db.alerts.find(
        {"created_at": {"$gte": cutoff}}, {"_id": 0, "created_at": 1, "severity": 1}
    ).to_list(10000)
    hourly_data = defaultdict(lambda: {"critical": 0, "high": 0, "medium": 0, "low": 0})
    for alert in alerts:
        hour = alert["created_at"][:13] + ":00"
        hourly_data[hour][alert["severity"]] += 1
    sorted_hours = sorted(hourly_data.keys())
    return [{"hour": h, **hourly_data[h]} for h in sorted_hours]


@router.get("/alerts/{alert_id}/notification-log")
async def get_alert_notification_log(
    alert_id: str, current_user: dict = Depends(get_current_user)
):
    """Admin-only: restituisce il log delle notifiche inviate per un alert.
    Utile in postmortem per verificare chi è stato notificato e con che esito."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Solo admin")

    entries = await db.notification_delivery_log.find(
        {"alert_id": alert_id}, {"_id": 0, "created_at_ts": 0}
    ).sort("created_at", 1).to_list(length=500)
    return entries



@router.delete("/alerts/clear-all")
async def clear_all_alerts(
    scope: str = "active",
    client_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Admin-only: cancella massivamente gli alert.

    Query params:
      - scope = "active" (default) → solo gli alert ancora attivi
      - scope = "resolved"         → solo gli alert risolti/storici
      - scope = "all"              → tutto, attivi + storici
      - client_id (opzionale)      → limita lo scope a un singolo cliente

    Audit: registra in `audit_log` l'eliminazione (admin, count, scope).

    Sicurezza: hard delete su collection `alerts`, soft delete sarebbe
    over-engineering (gli admin che cliccano "Elimina tutti" lo vogliono
    davvero — il restore va fatto da backup MongoDB).
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Solo admin")
    if scope not in ("active", "resolved", "all"):
        raise HTTPException(status_code=400, detail="scope deve essere active|resolved|all")

    query: dict = {}
    if scope == "active":
        query["status"] = "active"
    elif scope == "resolved":
        query["status"] = {"$in": ["resolved", "acknowledged"]}
    if client_id:
        query["client_id"] = client_id

    # Conta prima per audit + risposta
    count = await db.alerts.count_documents(query)
    if count == 0:
        return {"deleted": 0, "scope": scope, "client_id": client_id, "message": "Nessun alert da eliminare"}

    result = await db.alerts.delete_many(query)

    await audit_logger.log(
        AuditAction.DELETE_ALERT,
        user_id=current_user["id"], user_email=current_user["email"],
        ip_address=current_user.get("_request_ip"),
        resource_type="alert",
        resource_id=f"bulk:{scope}",
        details={
            "scope": scope,
            "client_id": client_id,
            "deleted_count": result.deleted_count,
        },
    )

    # Broadcast WS per refresh real-time UI
    try:
        await manager.broadcast({
            "type": "alerts_cleared",
            "scope": scope,
            "client_id": client_id,
            "deleted": result.deleted_count,
        })
    except Exception as _se:
        silent_errors.note("routes.alerts.clear_all_alerts", _se)

    return {
        "deleted": result.deleted_count,
        "scope": scope,
        "client_id": client_id,
        "message": f"Eliminati {result.deleted_count} alert ({scope})",
    }

