"""Connector endpoints: heartbeat, auto-update, device management.
Security: HMAC-SHA256, Anti-Replay, Obfuscated paths, TLS 1.2+
"""
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, Response
import asyncio
import uuid
import shutil
import logging
import os
import re
from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime, timezone, timedelta

from database import db
from motor.motor_asyncio import AsyncIOMotorGridFSBucket
from models import ConnectorHeartbeat, ManagedDevice, LanScanReport
from security import security_manager
from audit import AuditAction
from deps import (
    get_current_user, validate_api_key, audit_logger,
    check_nosql_injection, sanitize_string, is_newer_version,
    CONNECTOR_STORAGE, require_admin,
)
from middleware.connector_security import (
    verify_connector_request, rotate_api_key, CONNECTOR_PATH,
)
from alert_filter import invalidate_silence_cache, insert_alert_if_emit
from device_classifier import classify_device_type

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["connector"])

# Obfuscated base path for connector-only endpoints
C = CONNECTOR_PATH  # e.g. "c7x9"


# ==================== TENANT WRITE GUARD (anti cross-tenant) ====================
def enforce_connector_tenant(body: Any, client_id: str) -> None:
    """Guard di scrittura multi-tenant.

    Un connector e' autenticato come UN solo cliente: puo' registrare/aggiornare
    device SOLO sotto il proprio `client_id`. Se il payload (o un elemento delle
    sue liste annidate) prova a specificare un client_id DIVERSO, la richiesta
    viene rifiutata con 403. Impedisce che un agent bacato/compromesso faccia
    finire un dispositivo sul tenant sbagliato (data-mixing a livello di scrittura).
    """
    if not isinstance(body, dict):
        return
    top = body.get("client_id")
    if top and str(top) != str(client_id):
        logger.warning(
            "[TENANT-GUARD] connector client_id=%s ha tentato write su client_id=%s (top-level) → 403",
            client_id, top,
        )
        raise HTTPException(
            status_code=403,
            detail="Cross-tenant write vietato: il connector non puo' registrare device su un altro cliente.",
        )
    for key in ("results", "endpoints", "switches", "devices", "items", "mac_tables", "device_macs"):
        arr = body.get(key)
        if isinstance(arr, list):
            for it in arr:
                if isinstance(it, dict):
                    icid = it.get("client_id")
                    if icid and str(icid) != str(client_id):
                        logger.warning(
                            "[TENANT-GUARD] connector client_id=%s ha tentato write su client_id=%s (in %s) → 403",
                            client_id, icid, key,
                        )
                        raise HTTPException(
                            status_code=403,
                            detail=f"Cross-tenant write vietato: client_id diverso in '{key}'.",
                        )



# ==================== AUTO-DETECT WEB UI ====================

# Porte che di sicuro ospitano una management UI, ordine di preferenza
# (porta, scheme, peso) — peso più alto = preferita
_WEB_UI_PORT_PREFERENCE = [
    (5001, "https", 110),   # Synology DSM HTTPS
    (8443, "https", 100),   # UniFi / vari HTTPS alternativo
    (4443, "https",  95),   # alt HTTPS
    (443,  "https",  90),   # HTTPS standard
    (8006, "https",  88),   # Proxmox
    (17990,"https",  85),   # iLO XMLssl
    (5000, "http",   80),   # Synology DSM HTTP
    (8088, "https",  78),   # QNAP secondary
    (8080, "http",   75),   # HTTP alt
    (8000, "http",   72),   # HTTP alt
    (10000,"https",  70),   # Webmin
    (8888, "http",   68),
    (9090, "http",   65),
    (81,   "http",   62),   # TrueNAS
    (80,   "http",   60),   # HTTP standard
    (3000, "http",   55),   # AdGuard / Grafana
    (19999,"http",   50),   # Netdata
    (17988,"http",   45),   # iLO XMLagent
]

_WEB_UI_PORT_WEIGHT = {p[0]: (p[1], p[2]) for p in _WEB_UI_PORT_PREFERENCE}


async def _auto_detect_web_ui(client_id: str, dev: dict) -> None:
    """Promote best open_ports/http_details to managed_devices.web_console_*
    when the device has NO explicit manual override and NO profile-based config.

    Priority chain (highest wins):
      1. managed_devices.web_console_port set BY USER (user_configured=true) — do not touch
      2. managed_devices.web_console_port set by profile — keep but overlay detected_port
      3. best port from open_ports with http_details.status 2xx/3xx — promote to web_console_*
    """
    device_ip = dev.get("device_ip")
    if not device_ip:
        return
    open_ports = dev.get("open_ports") or []
    http_details = dev.get("http_details") or {}
    if not open_ports:
        return

    # Compute best candidate port
    best_port = None
    best_scheme = None
    best_weight = -1
    best_title = ""
    status_code = 0
    try:
        http_status = int(http_details.get("status_code") or http_details.get("status") or 0)
        status_code = http_status
    except (ValueError, TypeError):
        http_status = 0
    http_title = (http_details.get("title") or "").strip()

    for entry in open_ports:
        if not isinstance(entry, dict):
            continue
        try:
            p = int(entry.get("port") or 0)
        except (ValueError, TypeError):
            continue
        if p <= 0:
            continue
        scheme, weight = _WEB_UI_PORT_WEIGHT.get(p, (None, 0))
        if not scheme:
            continue
        # Extra boost if this port responded HTTP 2xx/3xx
        if 200 <= http_status < 400 and http_title:
            # http_details refers to the port the connector actually probed (first open)
            weight += 20
        if weight > best_weight:
            best_weight = weight
            best_port = p
            best_scheme = scheme
            best_title = http_title if (200 <= http_status < 400) else ""

    if not best_port:
        return

    # Fetch current managed_devices to decide if we should overwrite
    existing = await db.managed_devices.find_one(
        {"ip": device_ip, "client_id": client_id},
        {"_id": 0, "web_console_port": 1, "web_console_user_configured": 1, "profile_key": 1},
    )
    if existing and existing.get("web_console_user_configured"):
        # Admin cliccò esplicitamente → non sovrascrivere, ma salva detected per UI
        await db.device_poll_status.update_one(
            {"client_id": client_id, "device_ip": device_ip},
            {"$set": {
                "detected_web_console_port": best_port,
                "detected_web_console_scheme": best_scheme,
                "detected_web_console_title": best_title,
                "detected_web_console_confidence": min(100, best_weight),
                "detected_at": datetime.now(timezone.utc).isoformat(),
            }}
        )
        return

    # Only write if different from existing (avoid unnecessary updates)
    patch = {
        "detected_web_console_port": best_port,
        "detected_web_console_scheme": best_scheme,
        "detected_web_console_title": best_title,
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }
    # If no explicit managed record OR no explicit port set → promote
    has_strong_evidence = bool(status_code and 200 <= status_code < 400 and best_title)
    should_upsert = not existing and has_strong_evidence
    if not existing or not existing.get("web_console_port") or should_upsert:
        await db.managed_devices.update_one(
            {"ip": device_ip, "client_id": client_id},
            {"$set": {
                "ip": device_ip,
                "client_id": client_id,
                "name": dev.get("device_name") or device_ip,
                "web_console_port": best_port,
                "web_console_scheme": best_scheme,
                "web_console_url": f"{best_scheme}://{device_ip}:{best_port}/",
                "web_console_title": best_title or None,
                "web_console_status_code": status_code or None,
                "web_console_working": bool(status_code and 200 <= status_code < 400),
                "web_console_auto_detected": True,
                "web_console_last_tested": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
        patch["promoted"] = True

    await db.device_poll_status.update_one(
        {"client_id": client_id, "device_ip": device_ip},
        {"$set": patch}
    )




@router.post(f"/{C}/hb")
@router.post("/connector/sync-active-devices")
async def connector_sync_active_devices(request: Request):
    """Sync inversa connector-auth: il connector invia via HMAC la lista dei device
    ATTUALMENTE configurati sul connector. Il Center rimuove quelli con source=connector
    non presenti nella lista. Chiamato automaticamente dal PowerShell ad ogni heartbeat
    (v3.5.27+) per tenere il Center allineato quando l'admin rimuove device dalla tray.

    Body: { active_ips: ["10.x.x.x", ...], dry_run: false, source: "connector_heartbeat" }
    Auth: HMAC connector (non user JWT)
    """
    client_data = await verify_connector_request(request)
    client_id = client_data["id"]
    body = await request.json()
    active_ips = body.get("active_ips") or []
    if not isinstance(active_ips, list):
        return {"ok": False, "error": "active_ips must be list"}
    active_set = {str(ip).strip() for ip in active_ips if ip}
    dry_run = bool(body.get("dry_run", False))

    if len(active_set) == 0:
        # Safety: rifiuta liste vuote per evitare wipe accidentale se il connector
        # manda devices=[] durante un bootstrap. L'admin puo` usare il pulsante UI manuale.
        return {"ok": False, "error": "empty_active_ips_rejected_for_safety"}

    to_remove = []
    ip_seen = set()

    async for d in db.managed_devices.find(
        {"client_id": client_id},
        {"_id": 0, "id": 1, "ip": 1, "name": 1, "source": 1, "alerts_silenced": 1},
    ):
        ip = d.get("ip")
        if not ip or ip in ip_seen:
            continue
        # Proteggi device manuali (source != connector) e silenziati
        if d.get("source") and d.get("source") != "connector":
            continue
        if d.get("alerts_silenced"):
            continue
        if ip not in active_set:
            to_remove.append({"id": d.get("id"), "ip": ip, "name": d.get("name")})
            ip_seen.add(ip)

    async for p in db.device_poll_status.find(
        {"client_id": client_id},
        {"_id": 0, "device_ip": 1, "device_name": 1},
    ):
        ip = p.get("device_ip")
        if not ip or ip in ip_seen:
            continue
        if ip not in active_set:
            to_remove.append({"id": None, "ip": ip, "name": p.get("device_name")})
            ip_seen.add(ip)

    if dry_run:
        return {"ok": True, "dry_run": True, "would_remove_count": len(to_remove), "would_remove": to_remove}

    deleted = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    for d in to_remove:
        ip = d["ip"]
        await db.managed_devices.delete_many({"client_id": client_id, "ip": ip, "source": {"$ne": "manual"}})
        await db.device_poll_status.delete_many({"client_id": client_id, "device_ip": ip})
        try:
            await db.alerts.update_many(
                {"client_id": client_id, "device_ip": ip, "status": {"$ne": "resolved"}},
                {"$set": {"status": "resolved", "resolved_at": now_iso,
                           "resolved_by_system": True,
                           "resolution_note": "Device rimosso dal connector (auto-sync)"}}
            )
        except Exception:
            pass
        deleted += 1

    return {"ok": True, "removed_count": deleted, "active_ips_received": len(active_set)}


@router.post("/connector/heartbeat")
async def connector_heartbeat(request: Request, heartbeat: ConnectorHeartbeat):
    client_data = await verify_connector_request(request)
    # v3.8.1: chiave composita (client_id, hostname, mode) per supportare:
    # - 1 master + N scanner su VLAN/macchine diverse
    # - Master + Scanner sulla stessa macchina (stesso hostname, mode diverso)
    hb_mode = (heartbeat.mode or "master").lower()
    filter_q = {"client_id": client_data["id"], "hostname": heartbeat.hostname, "mode": hb_mode}
    existing = await db.connector_status.find_one(filter_q, {"_id": 0})
    force_update = existing.get("force_update", False) if existing else False
    await db.connector_status.update_one(
        filter_q,
        {"$set": {
            "client_id": client_data["id"], "client_name": client_data["name"],
            "connector_version": heartbeat.connector_version, "hostname": heartbeat.hostname,
            "connector_ip": request.client.host if request.client else "unknown",
            "uptime_seconds": heartbeat.uptime_seconds,
            "traps_received": heartbeat.traps_received, "syslogs_received": heartbeat.syslogs_received,
            "mode": hb_mode,
            "subnet": heartbeat.subnet,
            "vlan_id": heartbeat.vlan_id,
            # v3.8.27 LIVE DIAGNOSTICS — solo se inviati dal connector (retro-compat)
            **({"bytes_sent_60s": heartbeat.bytes_sent_60s} if heartbeat.bytes_sent_60s is not None else {}),
            **({"bytes_recv_60s": heartbeat.bytes_recv_60s} if heartbeat.bytes_recv_60s is not None else {}),
            **({"jobs_alive": heartbeat.jobs_alive} if heartbeat.jobs_alive is not None else {}),
            **({"jobs_total": heartbeat.jobs_total} if heartbeat.jobs_total is not None else {}),
            **({"ram_mb": heartbeat.ram_mb} if heartbeat.ram_mb is not None else {}),
            "last_seen": datetime.now(timezone.utc).isoformat()
        }},
        upsert=True
    )
    if existing and (existing.get("update_status") or existing.get("force_update")):
        # v3.8.21: AUTO-RICONOSCIMENTO COMPLETAMENTO UPDATE.
        # Se il connector ha raggiunto (o superato) la target_version registrata
        # al momento del force-update, l'aggiornamento e' avvenuto: resettiamo
        # tutto lo stato per evitare il loop UI "queued/installing" infinito.
        update_info = await db.connector_updates.find_one({"active": True}, {"_id": 0})
        should_clear = False
        clear_reason = ""
        target_version = existing.get("target_version")
        current_version = heartbeat.connector_version or "0.0.0"
        if target_version:
            # Connector >= target_version => update riuscito
            if not is_newer_version(target_version, current_version):
                should_clear = True
                clear_reason = f"reached target v{target_version} (current v{current_version})"
        if not should_clear and update_info:
            # Fallback legacy: la versione attiva non e' piu' recente di quella corrente
            if not is_newer_version(update_info["version"], current_version):
                should_clear = True
                clear_reason = f"current v{current_version} >= active update v{update_info['version']}"
        if not should_clear:
            update_timestamp = existing.get("update_timestamp")
            if update_timestamp:
                try:
                    ts = datetime.fromisoformat(update_timestamp.replace("Z", "+00:00"))
                    elapsed = (datetime.now(timezone.utc) - ts).total_seconds()
                    if elapsed > 300:
                        should_clear = True
                        clear_reason = f"update timeout ({elapsed:.0f}s elapsed)"
                except Exception:
                    should_clear = True
                    clear_reason = "invalid update_timestamp"
        if should_clear:
            logger.info(f"Auto-clearing update status for {client_data.get('name')} / {heartbeat.hostname}: {clear_reason}")
            await db.connector_status.update_one(
                filter_q,
                {"$unset": {
                    "update_status": "", "force_update": "", "update_progress": "",
                    "update_message": "", "update_timestamp": "", "target_version": ""
                }}
            )
            # Anche force_update locale va azzerato per evitare il re-trigger sotto
            force_update = False
    response = {"status": "ok"}
    pending_cmds = await db.pending_commands.find({"client_id": client_data["id"], "status": "pending"}, {"_id": 0}).sort("created_at", 1).to_list(10)
    if pending_cmds:
        response["pending_commands"] = pending_cmds
        cmd_ids = [c["id"] for c in pending_cmds]
        await db.pending_commands.update_many(
            {"id": {"$in": cmd_ids}},
            {"$set": {"status": "dispatched", "dispatched_at": datetime.now(timezone.utc).isoformat()}}
        )
    if force_update:
        update_info = await db.connector_updates.find_one({"active": True}, {"_id": 0})
        if update_info and is_newer_version(update_info["version"], heartbeat.connector_version):
            response["force_update"] = True
            response["latest_version"] = update_info["version"]
            response["filename"] = update_info["filename"]  # v3.6.16 fix
            response["download_url"] = f"/api/connector/download/{update_info['filename']}"
            response["changelog"] = update_info.get("changelog", "")
            await db.connector_status.update_one(
                filter_q, {"$set": {"force_update": False}}
            )
    # Key rotation check
    if client_data.get("_key_rotation_needed"):
        rotated = await rotate_api_key(client_data["id"])
        response["key_rotation"] = rotated
    # Provide secure path info
    response["secure_path"] = C
    if client_data.get("_legacy_auth"):
        response["security_upgrade_available"] = True
    # Inject dynamic allowed ports (admin configurable via UI /connector/settings)
    try:
        settings_doc = await db.connector_settings.find_one({"key": "allowed_ports_extra"}, {"_id": 0})
        if settings_doc and isinstance(settings_doc.get("value"), list):
            ports_clean = []
            for p in settings_doc["value"]:
                try:
                    pi = int(p)
                    if 1 <= pi <= 65535:
                        ports_clean.append(pi)
                except (ValueError, TypeError):
                    continue
            response["allowed_ports_extra"] = ports_clean
    except Exception:
        pass
    # === "Applica ora" — refresh-requested flag ===
    # L'admin clicca "Applica ora" nel Device Edit Modal/altre azioni → setta
    # refresh_requested=true nella doc connector_status. Al prossimo heartbeat
    # (ogni 30s) restituiamo refresh_now=true al connector e resettiamo il flag.
    # Il connector al ricevimento di refresh_now esegue subito Fetch-DevicesFromNOC
    # invece di aspettare il normale ciclo (ogni 10 cicli di poll, ~10 min).
    if existing and existing.get("refresh_requested"):
        response["refresh_now"] = True
        await db.connector_status.update_one(
            filter_q,
            {"$unset": {"refresh_requested": ""}, "$set": {"refresh_fulfilled_at": datetime.now(timezone.utc).isoformat()}}
        )
    return response


@router.get("/connectors/scan-health/{client_id}")
async def get_scan_health(client_id: str, current_user: dict = Depends(get_current_user)):
    """v3.8.41 Watchdog endpoint: ritorna lo stato dei connector che fanno
    lan-scan per il cliente specificato. Permette al frontend di mostrare un
    banner "Scanner inattivo da Xh — riavvia il servizio Windows" quando il
    sub-thread Poll-LanEndpoints del Master e' bloccato (scenario noto: socket
    leak UDP residuo o crash silenzioso del job PowerShell).

    NB: questo endpoint NON tenta di sbloccare il connector da remoto (non
    possibile sul connector polling-based v3.8.19). Fornisce solo visibilita'
    diagnostica per indurre l'admin a fare il restart del servizio.
    """
    require_admin(current_user)
    docs = await db.connector_status.find(
        {"client_id": client_id},
        {"_id": 0, "client_id": 1, "hostname": 1, "mode": 1, "online": 1,
         "last_seen": 1, "last_lan_scan_at": 1, "last_heartbeat_at": 1},
    ).to_list(50)
    now = datetime.now(timezone.utc)
    out = []
    for c in docs:
        last_scan_raw = c.get("last_lan_scan_at")
        age_min = None
        is_stale = False
        if last_scan_raw:
            try:
                ls = datetime.fromisoformat(last_scan_raw.replace("Z", "+00:00"))
                age_min = int((now - ls).total_seconds() / 60)
                is_stale = age_min > 30
            except Exception:
                pass
        out.append({
            "hostname": c.get("hostname") or "",
            "mode": c.get("mode") or "master",
            "online": bool(c.get("online")),
            "last_lan_scan_at": last_scan_raw,
            "last_heartbeat_at": c.get("last_heartbeat_at"),
            "minutes_since_last_scan": age_min,
            "is_stale": is_stale,
        })
    return {"connectors": out, "any_stale": any(x["is_stale"] for x in out)}


@router.post("/connector/lan-scan")
async def connector_lan_scan(request: Request, report: LanScanReport):
    """Riceve risultati ARP/mDNS/SNMP locale da un Connector in modalita' scanner.

    Aggrega gli endpoint in `discovered_endpoints` con tracciamento `source_connector_id`
    cosi' il Center sa da quale mini-scanner e' arrivato ciascun MAC.
    Fa upsert sui MAC senza distruggere i dati gia' raccolti dal master (LLDP, FDB switch).
    """
    client_data = await verify_connector_request(request)
    client_id = client_data["id"]
    now_iso = datetime.now(timezone.utc).isoformat()
    # Aggiorna stato connector scanner con subnet/vlan visti.
    # v3.8.1: filtriamo per mode=scanner per non sporcare il master.
    status_filter = {"client_id": client_id, "mode": "scanner"}
    if report.hostname:
        status_filter["hostname"] = report.hostname
    await db.connector_status.update_many(
        status_filter,
        {"$set": {
            "last_lan_scan_at": now_iso,
            "last_lan_scan_subnet": report.subnet,
            "last_lan_scan_endpoints": len(report.endpoints),
        }},
    )

    if not report.endpoints:
        return {"status": "ok", "stored": 0}

    stored = 0
    for ep in report.endpoints:
        mac_norm = (ep.mac or "").lower().replace("-", ":").strip()
        if not mac_norm or len(mac_norm.replace(":", "")) != 12:
            continue
        update = {
            "client_id": client_id,
            "mac": mac_norm,
            "last_seen_at": now_iso,
            "last_seen_via": ep.discovered_via,
            "last_seen_subnet": report.subnet,
            "source_connector_id": client_data.get("connector_id") or client_id,
            "source_connector_mode": "scanner",
        }
        if ep.ip:
            update["ip"] = ep.ip
            update["last_ip_seen_at"] = now_iso
        if ep.hostname:
            update["hostname_scanner"] = ep.hostname
        if ep.sys_descr:
            update["sys_descr_scanner"] = ep.sys_descr
        if ep.sys_name:
            update["sys_name_scanner"] = ep.sys_name
        if getattr(ep, "vendor", None):
            update["vendor_scanner"] = ep.vendor
        if report.vlan_id is not None:
            update["vlan_id"] = report.vlan_id
        await db.discovered_endpoints.update_one(
            {"client_id": client_id, "mac": mac_norm},
            {"$set": update, "$setOnInsert": {"first_seen_at": now_iso}},
            upsert=True,
        )
        stored += 1

    logger.info(f"[LAN-SCAN] {client_data.get('name')} subnet={report.subnet} stored={stored}/{len(report.endpoints)} via=scanner")

    # ====================================================================
    # v3.8.15 NEW WORKFLOW: i dispositivi scoperti dallo Scanner vengono
    # AUTO-CENSITI in `managed_devices` (no piu' approvazione manuale).
    # - source = "connector-scanner" per distinguerli dai master/manuali
    # - monitor_type = "ping" (basso impatto, l'utente puo' upgradare a snmp dopo)
    # - device_type calcolato via OUI (oui_lookup) per categorizzazione iniziale
    # - vendor calcolato via OUI
    # - Fingerbank interrogato in background per arricchimento profilo
    # Se il device esiste gia' (stesso client_id+ip) NON sovrascrive nulla:
    # rispetta sia i manuali che i master che gli scanner-aggiunti precedenti.
    #
    # v3.8.21 FIX ANTI-VALANGA (causa incidente produzione 06/05/2026):
    # 1. SKIP MAC LAA senza hostname:    i MAC randomizzati privacy (iPhone iOS,
    #    Android moderni) cambiano periodicamente — auto-aggiungerli crea noise
    #    e duplicati in 24-48h. Restano solo in discovered_endpoints (vista
    #    network). Se invece l'hostname e' valido (es. "iPhone-Mario") li
    #    aggiungiamo (utile per BYOD censiti).
    # 2. CAP per /lan-scan call:         max LAN_SCAN_MAX_AUTO_ADD_PER_CALL device
    #    aggiunti per singola chiamata (prima scansione di rete grande).
    # 3. THROTTLE per cliente / 24h:     max LAN_SCAN_MAX_AUTO_ADD_PER_DAY device
    #    aggiunti totali in 24h per cliente. Oltre soglia il connector continua a
    #    riportare endpoint in discovered_endpoints, ma non promuove a managed.
    # ====================================================================
    LAN_SCAN_MAX_AUTO_ADD_PER_CALL = int(os.environ.get("LAN_SCAN_MAX_AUTO_ADD_PER_CALL", "10"))
    LAN_SCAN_MAX_AUTO_ADD_PER_DAY = int(os.environ.get("LAN_SCAN_MAX_AUTO_ADD_PER_DAY", "50"))

    auto_added = 0
    auto_skipped_laa = 0
    auto_skipped_cap = 0
    auto_skipped_throttle = 0

    if report.endpoints:
        try:
            from routes.oui_lookup import lookup_oui, classify_device
        except Exception:
            lookup_oui = lambda m: ""  # noqa: E731
            classify_device = lambda **kw: "endpoint"  # noqa: E731

        # v3.8.16: detection MAC LAA (Locally Administered Address). Il secondo bit
        # meno significativo del primo byte indica se il MAC e' localmente assegnato
        # (privacy randomization) o globalmente unico (IEEE-registered OUI).
        # Con MAC randomizzato l'OUI lookup non restituisce mai nulla — diamo
        # comunque al device un'identita' chiara invece di lasciare vendor/nome vuoti.
        def _is_laa_mac(mac_normalized: str) -> bool:
            try:
                first_byte = int(mac_normalized.split(":")[0], 16)
                return bool(first_byte & 0x02)
            except Exception:
                return False

        # v3.8.21: count auto-added by this client in last 24h (throttle base)
        try:
            since_24h_iso = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            already_added_24h = await db.managed_devices.count_documents({
                "client_id": client_id,
                "source": "connector-scanner",
                "auto_added_at": {"$gte": since_24h_iso},
            })
        except Exception:
            already_added_24h = 0

        bg_fingerbank: list = []  # MAC da arricchire in background

        for ep in report.endpoints:
            mac_norm = (ep.mac or "").lower().replace("-", ":").strip()
            if not mac_norm or len(mac_norm.replace(":", "")) != 12:
                continue
            if not ep.ip:
                continue
            # v3.8.21 ANTI-VALANGA: 3 livelli di protezione
            mac_is_laa_check = _is_laa_mac(mac_norm)
            ep_hostname_clean = (ep.hostname or "").strip()
            # 1. Skip MAC LAA senza hostname (device personale anonimo)
            if mac_is_laa_check and not ep_hostname_clean:
                auto_skipped_laa += 1
                continue
            # 2. Cap massimo per /lan-scan call
            if auto_added >= LAN_SCAN_MAX_AUTO_ADD_PER_CALL:
                auto_skipped_cap += 1
                continue
            # 3. Throttle per cliente / 24h
            if (already_added_24h + auto_added) >= LAN_SCAN_MAX_AUTO_ADD_PER_DAY:
                auto_skipped_throttle += 1
                continue
            # Skip se esiste gia' un device con stesso client_id+ip
            existing = await db.managed_devices.find_one(
                {"client_id": client_id, "ip": ep.ip},
                {"_id": 0, "id": 1, "source": 1},
            )
            if existing:
                # v3.8.39 FIX: aggiorna last_seen_at per QUALSIASI device esistente
                # (manuale, master, scanner) che lo Scanner vede in questo round.
                # Pre-fix: l'update era limitato a source=connector-scanner, quindi
                # device aggiunti manualmente o promossi dal Master mantenevano un
                # last_seen_at congelato all'epoca della prima discovery.
                upd = {"last_seen_at": now_iso}
                if ep.hostname and ep.hostname.strip() and existing.get("source") == "connector-scanner":
                    # Aggiorna l'hostname solo per device scanner-source per non
                    # sovrascrivere nomi customizzati manualmente dall'utente.
                    upd["hostname"] = ep.hostname.strip()
                await db.managed_devices.update_one(
                    {"client_id": client_id, "ip": ep.ip},
                    {"$set": upd},
                )
                continue

            # v3.8.16: detection MAC randomizzato (LAA) PRIMA del lookup OUI.
            # Per spec IEEE, l'OUI e' valido solo se LAA=0. Se LAA=1 il MAC e'
            # localmente assegnato (privacy randomization) → ignoriamo
            # qualsiasi match OUI accidentale per evitare false "Apple"/"Cisco"
            # quando in realta' e' un iPhone/Android in modalita' privacy.
            mac_is_laa = _is_laa_mac(mac_norm)
            vendor_guess = ""
            if not mac_is_laa:
                try:
                    vendor_guess = lookup_oui(mac_norm) or ""
                except Exception:
                    pass
            if mac_is_laa and not vendor_guess:
                vendor_guess = "MAC randomizzato (privacy)"
            try:
                if mac_is_laa:
                    dev_type = "endpoint-private"
                else:
                    dev_type = classify_device(mac=mac_norm, vendor=vendor_guess, sys_descr=ep.sys_descr or "") or "endpoint"
            except Exception:
                dev_type = "endpoint-private" if mac_is_laa else "endpoint"
            # Nome di display: hostname > vendor IP > "Dispositivo personale" (LAA)
            if (ep.hostname or "").strip():
                display_name = ep.hostname.strip()
            elif mac_is_laa:
                display_name = f"Dispositivo personale {ep.ip}"
            elif vendor_guess:
                display_name = f"{vendor_guess} {ep.ip}"
            else:
                display_name = ep.ip

            new_doc = {
                "id": __import__("uuid").uuid4().hex,
                "client_id": client_id,
                "name": display_name,
                "ip": ep.ip,
                "ip_address": ep.ip,
                "mac": mac_norm,
                "mac_is_random": mac_is_laa,
                "device_type": dev_type,
                "monitor_type": "ping",
                "snmp_community": "public",
                "snmp_version": "v2c",
                "vendor": vendor_guess,
                "hostname": (ep.hostname or "").strip(),
                "sys_descr": ep.sys_descr or "",
                "source": "connector-scanner",
                "auto_added": True,
                "auto_added_at": now_iso,
                "discovered_via": ep.discovered_via or "scanner",
                "source_connector_id": client_data.get("connector_id") or client_id,
                "discovered_subnet": report.subnet,
                "vlan_id": report.vlan_id,
                "status": "unknown",
                "last_seen_at": now_iso,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            try:
                await db.managed_devices.insert_one(new_doc)
                auto_added += 1
                # Schedule Fingerbank: anche per LAA, perche' Fingerbank con DHCP
                # fingerprint puo' identificare il device anche senza OUI.
                bg_fingerbank.append((mac_norm, ep.ip))
                # v3.8.19: First-seen alert - notifica admin che e' arrivato
                # un nuovo device in azienda (entro 5-10 min dalla connessione).
                try:
                    await db.alerts.insert_one({
                        "id": __import__("uuid").uuid4().hex,
                        "client_id": client_id,
                        "device_ip": ep.ip,
                        "device_name": display_name,
                        "severity": "info",
                        "category": "discovery",
                        "title": "Nuovo dispositivo rilevato",
                        "message": f"Nuovo device sulla rete {report.subnet}: {display_name} (MAC {mac_norm}, vendor: {vendor_guess or 'sconosciuto'}, VLAN {report.vlan_id or 'n/d'})",
                        "metadata": {
                            "mac": mac_norm,
                            "mac_is_random": mac_is_laa,
                            "vendor": vendor_guess,
                            "subnet": report.subnet,
                            "vlan_id": report.vlan_id,
                            "discovered_via": ep.discovered_via or "scanner",
                            "first_seen_via": "connector-scanner",
                        },
                        "status": "active",
                        "acknowledged": False,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    })
                except Exception as ae:
                    logger.warning(f"[LAN-SCAN] first-seen alert failed for {ep.ip}: {ae}")
            except Exception as e:
                logger.warning(f"[LAN-SCAN] insert managed_devices failed for {ep.ip}: {e}")

        # Schedule Fingerbank enrichment in background (non blocca la response)
        if bg_fingerbank:
            try:
                import asyncio
                from services import fingerbank_service

                async def _enrich_async(items):
                    if not await fingerbank_service.is_configured():
                        return
                    for mac, ip in items[:50]:  # cap 50 per /lan-scan call
                        try:
                            fb = await fingerbank_service.interrogate(mac=mac)
                            if fb and fb.get("device_name"):
                                await db.managed_devices.update_one(
                                    {"client_id": client_id, "ip": ip, "source": "connector-scanner"},
                                    {"$set": {
                                        "fingerbank_device_name": fb["device_name"],
                                        "fingerbank_score": fb.get("score"),
                                        "fingerbank_at": datetime.now(timezone.utc).isoformat(),
                                        # Promuovi name e device_type se non c'e' hostname migliore
                                        "profile_key": fb.get("device_id"),
                                    }},
                                )
                        except Exception:
                            pass

                asyncio.create_task(_enrich_async(bg_fingerbank))
            except Exception as e:
                logger.warning(f"[LAN-SCAN] Fingerbank background scheduling failed: {e}")

        logger.info(
            f"[LAN-SCAN] client={client_data.get('name')} subnet={report.subnet} "
            f"endpoints={len(report.endpoints)} stored={stored} auto_added={auto_added} "
            f"skipped[laa={auto_skipped_laa},cap={auto_skipped_cap},throttle={auto_skipped_throttle}] "
            f"already_24h={already_added_24h}"
        )

    return {
        "status": "ok",
        "stored": stored,
        "total": len(report.endpoints),
        "auto_added": auto_added,
        "skipped": {
            "laa_without_hostname": auto_skipped_laa,
            "cap_per_call": auto_skipped_cap,
            "throttle_per_day": auto_skipped_throttle,
        },
        "limits": {
            "max_per_call": LAN_SCAN_MAX_AUTO_ADD_PER_CALL,
            "max_per_day": LAN_SCAN_MAX_AUTO_ADD_PER_DAY,
            "already_added_24h": already_added_24h,
        },
    }


@router.post("/connector/{client_id}/request-refresh")
async def connector_request_refresh(client_id: str, current_user: dict = Depends(get_current_user)):
    """
    Forza il connector del cliente {client_id} a rifare subito il fetch-devices
    al prossimo heartbeat (max ~30 secondi di attesa invece di ~10 minuti).
    Usato quando l'admin cambia community/monitor-type/profilo e vuole che il
    connector applichi le modifiche immediatamente senza dover accedere al server.
    """
    # Verifica che il client esista
    client = await db.clients.find_one({"id": client_id}, {"_id": 0, "id": 1, "name": 1})
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    # Setta il flag nella doc connector_status (upsert se il connector non ha ancora
    # fatto il primo heartbeat — sarà consumato non appena si connette)
    now_iso = datetime.now(timezone.utc).isoformat()
    # v3.8.1: il refresh va inviato SOLO al master (lo scanner non gestisce devices SNMP)
    await db.connector_status.update_many(
        {"client_id": client_id, "mode": "master"},
        {"$set": {
            "refresh_requested": True,
            "refresh_requested_at": now_iso,
            "refresh_requested_by": current_user.get("email"),
        }},
    )
    # Se ancora non esiste alcun master per questo cliente (mai un heartbeat),
    # creiamo una riga placeholder che verra' completata dal primo heartbeat.
    if await db.connector_status.count_documents({"client_id": client_id, "mode": "master"}) == 0:
        await db.connector_status.update_one(
            {"client_id": client_id, "hostname": "_pending_master_", "mode": "master"},
            {"$set": {
                "refresh_requested": True,
                "refresh_requested_at": now_iso,
                "refresh_requested_by": current_user.get("email"),
            }},
            upsert=True,
        )
    await audit_logger.log(
        AuditAction.UPDATE_CLIENT,
        user_id=current_user["id"], user_email=current_user["email"],
        resource_type="client", resource_id=client_id,
        details={"action": "request_refresh", "client_name": client.get("name")},
    )
    return {
        "status": "ok",
        "message": f"Richiesta refresh inviata al connector di '{client.get('name')}'. Sarà applicata entro 30 secondi.",
    }



@router.post(f"/{C}/md")
@router.post("/connector/managed-devices")
async def connector_managed_devices(request: Request):
    """Return the list of managed devices for this connector's client.
    Now enriched with `vendor_snmp_targets` — gli OID vendor-specific da pollare
    per device con profile_key (Synology, APC, Fortinet, ecc.).
    """
    client_data = await verify_connector_request(request)
    devices = await db.managed_devices.find(
        {"client_id": client_data["id"]}, {"_id": 0}
    ).to_list(500)
    # Enrich with vendor-specific OID targets (derivati dal profilo)
    try:
        from device_profiles import get_effective_profile
        for d in devices:
            pk = d.get("profile_key")
            if not pk:
                continue
            profile = await get_effective_profile(db, pk)
            if not profile:
                continue
            oids = profile.get("oids") or {}
            # Separa scalari (singoli) da table-walks (prefix OIDs senza .0)
            scalars = {}
            tables = {}
            for name, oid in oids.items():
                if not oid or not isinstance(oid, str):
                    continue
                # Sistema OID: STANDARD MIB-II già letto dal connector base, skippa
                if name in {"sysDescr", "sysObjectID", "sysUpTime", "sysContact", "sysName", "sysLocation", "ifNumber", "ifDescr", "ifOperStatus", "ifInOctets", "ifOutOctets"}:
                    continue
                # Termina con .0 → scalare; altrimenti → table walk
                if oid.endswith(".0"):
                    scalars[name] = oid
                else:
                    tables[name] = oid
            if scalars or tables:
                d["vendor_snmp_targets"] = {
                    "profile_key": pk,
                    "vendor": profile.get("vendor"),
                    "scalars": scalars,
                    "tables": tables,
                    "poll_interval_seconds": profile.get("polling_interval_seconds", 120),
                }
                # Expose thresholds so connector can pre-filter (opzionale — il center ricalcola)
                d["profile_thresholds"] = profile.get("thresholds") or {}
    except Exception as e:
        logger.warning(f"Vendor OID enrichment failed: {e}")
    return {"devices": devices}


@router.post("/connector/web-ui-detected")
async def connector_web_ui_detected(request: Request):
    """Called by tray app when user clicks "Apri Web UI" and the device responds.
    Registers/updates the managed_device with web_console_* fields so the UI and
    the Web Console Enterprise can use the detected URL immediately.
    Simple X-API-Key auth (no HMAC) — action is user-initiated via tray.
    """
    client_data = await validate_api_key(request)
    client_id = client_data["id"]
    body = await request.json()
    check_nosql_injection(body)
    enforce_connector_tenant(body, client_id)
    device_ip = sanitize_string(str(body.get("device_ip", "")).strip(), 64)
    port = int(body.get("port") or 0)
    scheme = sanitize_string(str(body.get("scheme", "http")).strip().lower(), 8)
    title = sanitize_string(str(body.get("title", "")).strip(), 256)
    status_code = int(body.get("status_code") or 0)
    url = sanitize_string(str(body.get("url", "")).strip(), 512)
    name_from_tray = sanitize_string(str(body.get("name", "")).strip(), 128)
    community = sanitize_string(str(body.get("community", "public")).strip(), 128)
    working = bool(body.get("working", True))
    if not device_ip or not port or scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="device_ip, port, scheme (http|https) required")

    web_fields = {
        "web_console_url": url or f"{scheme}://{device_ip}:{port}/",
        "web_console_port": port,
        "web_console_scheme": scheme,
        "web_console_title": title,
        "web_console_status_code": status_code,
        "web_console_working": working,
        "web_console_last_tested": datetime.now(timezone.utc).isoformat(),
    }
    existing = await db.managed_devices.find_one({"client_id": client_id, "ip": device_ip})
    if existing:
        await db.managed_devices.update_one(
            {"client_id": client_id, "ip": device_ip},
            {"$set": web_fields},
        )
        action = "updated"
    else:
        doc = {
            "id": str(uuid.uuid4()), "client_id": client_id,
            "ip": device_ip, "community": community,
            "name": name_from_tray or device_ip,
            "monitor_type": "http", "device_type": "network",
            "http_port": port,
            "snmp_version": "v2c",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": f"connector-tray:{client_data.get('name', 'unknown')}",
            **web_fields,
        }
        await db.managed_devices.insert_one(doc)
        # remove from deleted_devices blacklist if present
        await db.deleted_devices.delete_many({"client_id": client_id, "device_ip": device_ip})
        action = "created"
    logger.info(f"[WEB-UI-DETECT] {action} {device_ip}:{port} via tray (client={client_data.get('name')}) working={working}")
    return {"status": "ok", "action": action, "device_ip": device_ip, "web_console_url": web_fields["web_console_url"]}





# ==================== PRINTER PROBE (v3.7.3) ====================
# Il connector effettua:
#   1. TCP probe su porte 9100 (JetDirect), 515 (LPD), 631 (IPP), 80, 443
#   2. SNMP GetRequest su sysDescr (1.3.6.1.2.1.1.1.0) se TCP aperto o OUI stampante
# Poi invia il risultato qui. L'endpoint arricchisce discovered_endpoints con:
#   - sys_descr : stringa completa identificativa
#   - printer_model : modello estratto (es "HP LaserJet Pro M404dn")
#   - probe_ports : lista porte TCP aperte
# Queste info fanno comparire la stampante nella PrinterDiscoveryPage con badge SNMP.

@router.post("/connector/printer-probe")
async def connector_printer_probe(request: Request):
    """Riceve risultati probe stampanti dal connector."""
    client_data = await verify_connector_request(request)
    client_id = client_data["id"]
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    results = body.get("results") or []
    if not isinstance(results, list):
        raise HTTPException(status_code=400, detail="results must be a list")
    enforce_connector_tenant(body, client_id)

    from pymongo import UpdateOne
    now = datetime.now(timezone.utc).isoformat()
    eps_ops: list = []
    managed_ops: list = []
    added = 0

    for r in results[:500]:  # safety cap
        if not isinstance(r, dict):
            continue
        ip = (r.get("ip") or "").strip()
        mac = (r.get("mac") or "").upper().strip()
        if not ip and not mac:
            continue
        sys_descr = (r.get("sys_descr") or "").strip()[:500]
        model = (r.get("model") or sys_descr[:120]).strip()
        tcp_ports = r.get("tcp_ports") or []  # [9100, 631] es.
        vendor = (r.get("vendor") or "").strip()
        if not isinstance(tcp_ports, list):
            tcp_ports = []
        tcp_ports = [int(p) for p in tcp_ports if isinstance(p, (int, str)) and str(p).isdigit()][:10]

        is_printer = bool(sys_descr) or bool(tcp_ports) or bool(r.get("is_printer"))
        if not is_printer:
            continue

        # Arricchisci TUTTI i discovered_endpoints del cliente con stesso IP o MAC
        q: dict = {"client_id": client_id}
        if mac and ip:
            q["$or"] = [{"mac": mac}, {"ip": ip}]
        elif mac:
            q["mac"] = mac
        else:
            q["ip"] = ip
        eps_ops.append(UpdateOne(q, {"$set": {
            "sys_descr": sys_descr,
            "printer_model": model,
            "printer_probe_ports": tcp_ports,
            "printer_probed_at": now,
            "is_printer": True,
        }}, upsert=False))

        # Se il connector ha segnalato una porta (switch_ip+port già noto dal FDB),
        # aggiorniamo anche il managed_devices (upsert per avere il device nel CMDB).
        if ip and sys_descr:
            md_id = f"auto-printer-{mac or ip}"
            managed_ops.append(UpdateOne(
                {"id": md_id, "client_id": client_id},
                {"$set": {
                    "id": md_id, "client_id": client_id,
                    "name": model or f"Stampante {ip}",
                    "ip_address": ip, "ip": ip,
                    "mac_address": mac,
                    "device_type": "printer",
                    "vendor": vendor or "",
                    "model": model,
                    "sys_descr": sys_descr,
                    "auto_created": True,
                    "last_probe_at": now,
                }, "$setOnInsert": {"created_at": now}},
                upsert=True,
            ))
            added += 1

    if eps_ops:
        await db.discovered_endpoints.bulk_write(eps_ops, ordered=False)
    if managed_ops:
        await db.managed_devices.bulk_write(managed_ops, ordered=False)

    return {
        "ok": True,
        "received": len(results),
        "endpoints_enriched": len(eps_ops),
        "managed_upserted": added,
    }


# ==================== PRINTER PROBE CANDIDATES (pull from connector) ====================


# ==================== SWITCH ENRICHMENT (v3.7.4) ====================
# Il connector, dopo il discovery SNMP dello switch, invia 3 dataset aggiuntivi
# che non richiedono raggiungibilita' L3 verso i client (zero-touch cross-VLAN):
#   1. arp_entries        : ipNetToMediaTable dello switch/router L3
#   2. lldp_med_inventory : remote model/mfg/serial via LLDP-MED (printers enterprise)
#   3. dhcp_bindings      : DHCP snooping table (ip+mac+port+vlan)
# Qui arricchiamo `discovered_endpoints` SENZA sovrascrivere dati esistenti.

@router.post("/connector/switch-enrichment")
async def connector_switch_enrichment(request: Request):
    """Arricchisce discovered_endpoints con dati letti direttamente dallo switch."""
    client_data = await verify_connector_request(request)
    client_id = client_data["id"]
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    switch_ip = (body.get("switch_ip") or "").strip()
    arp_entries = body.get("arp_entries") or []
    lldp_med = body.get("lldp_med_inventory") or []
    dhcp_bindings = body.get("dhcp_bindings") or []

    from pymongo import UpdateOne
    ops: list = []
    now = datetime.now(timezone.utc).isoformat()

    # 1. ARP table: mapping IP<->MAC per tutti i device L3 router-visibili
    for e in arp_entries[:5000]:
        if not isinstance(e, dict):
            continue
        mac = (e.get("mac") or "").upper().strip()
        ip = (e.get("ip") or "").strip()
        if not mac or not ip:
            continue
        # Aggiorna endpoint esistenti con lo stesso MAC che hanno ip vuoto/diverso
        ops.append(UpdateOne(
            {"client_id": client_id, "mac": mac, "$or": [{"ip": ""}, {"ip": None}, {"ip": {"$exists": False}}]},
            {"$set": {"ip": ip, "ip_source": "arp", "ip_resolved_at": now}},
            upsert=False,
        ))

    # 2. DHCP snooping: IP+MAC+port+VLAN direttamente dallo switch
    for d in dhcp_bindings[:5000]:
        if not isinstance(d, dict):
            continue
        mac = (d.get("mac") or "").upper().strip()
        ip = (d.get("ip") or "").strip()
        port = str(d.get("port") or "")
        vlan = d.get("vlan")
        if not mac:
            continue
        set_fields = {"ip_source": "dhcp_snoop", "ip_resolved_at": now}
        if ip:
            set_fields["ip"] = ip
        if vlan is not None:
            try: set_fields["vlan"] = int(vlan)
            except Exception: pass
        # Prima: upsert per la riga specifica se abbiamo switch+port+mac
        if switch_ip and port:
            ops.append(UpdateOne(
                {"client_id": client_id, "switch_ip": switch_ip, "port": port, "mac": mac},
                {"$set": set_fields,
                 "$setOnInsert": {"client_id": client_id, "switch_ip": switch_ip,
                                  "port": port, "mac": mac, "discovered_at": now}},
                upsert=True,
            ))
        else:
            # Fallback: aggiorna tutti gli endpoint con questo MAC
            ops.append(UpdateOne(
                {"client_id": client_id, "mac": mac},
                {"$set": set_fields},
                upsert=False,
            ))

    # 3. LLDP-MED inventory: modello/vendor/SN della stampante tramite lo switch
    lldp_enriched = 0
    for l in lldp_med[:2000]:
        if not isinstance(l, dict):
            continue
        port = str(l.get("port") or "")
        mfg = (l.get("mfg") or "").strip()
        model = (l.get("model") or "").strip()
        serial = (l.get("serial") or "").strip()
        firmware = (l.get("firmware") or "").strip()
        asset_tag = (l.get("asset_tag") or "").strip()
        sys_name = (l.get("sys_name") or "").strip()
        sys_desc = (l.get("sys_desc") or "").strip()
        if not (mfg or model or sys_desc):
            continue
        if not switch_ip or not port:
            continue
        # Identifica stampante dal LLDP (se model/mfg contiene keyword)
        combo = f"{mfg} {model} {sys_desc}".lower()
        is_printer_lldp = any(k in combo for k in (
            "laserjet", "officejet", "deskjet", "pagewide",
            "stylus", "workforce", "ecotank",
            "brother", "lexmark", "kyocera", "xerox", "phaser", "workcentre",
            "ricoh", "aficio", "oki", "sharp", "bizhub", "konica",
            "zebra", "printer", "mfp", "copier",
        ))
        set_fields = {
            "lldp_med_mfg": mfg, "lldp_med_model": model,
            "lldp_med_serial": serial, "lldp_med_firmware": firmware,
            "lldp_med_asset_tag": asset_tag,
            "lldp_med_enriched_at": now,
        }
        if sys_name:
            set_fields["sys_name"] = sys_name
        if sys_desc:
            set_fields["sys_descr"] = sys_desc
        if is_printer_lldp:
            set_fields["is_printer"] = True
            set_fields["printer_model"] = (model or sys_desc)[:120]
        ops.append(UpdateOne(
            {"client_id": client_id, "switch_ip": switch_ip, "port": port},
            {"$set": set_fields},
            upsert=False,
        ))
        lldp_enriched += 1

    if ops:
        try:
            res = await db.discovered_endpoints.bulk_write(ops, ordered=False)
            modified = res.modified_count
        except Exception as e:
            logger.warning(f"switch-enrich bulk_write failed: {type(e).__name__}")
            modified = 0
    else:
        modified = 0

    return {
        "ok": True,
        "arp_count": len(arp_entries),
        "dhcp_count": len(dhcp_bindings),
        "lldp_med_count": len(lldp_med),
        "endpoints_enriched": modified,
        "lldp_printers_detected": lldp_enriched,
    }


@router.get("/connector/printer-probe/candidates")
async def connector_printer_probe_candidates(request: Request):
    """Restituisce al connector la lista di IP candidati stampante da probare.
    Logica: OUI stampante nei discovered_endpoints + device managed senza sys_descr.
    """
    client_data = await verify_connector_request(request)
    client_id = client_data["id"]
    from routes.oui_lookup import lookup_oui, is_printer_vendor

    candidates: dict = {}
    # 1. Endpoint con OUI stampante (priorità)
    async for e in db.discovered_endpoints.find(
        {"client_id": client_id, "ip": {"$exists": True, "$ne": ""}},
        {"_id": 0, "ip": 1, "mac": 1},
    ):
        ip = e.get("ip") or ""
        mac = (e.get("mac") or "").upper()
        if not ip:
            continue
        vendor = lookup_oui(mac) if mac else ""
        if is_printer_vendor(vendor):
            candidates[ip] = {"ip": ip, "mac": mac, "vendor": vendor, "priority": "high"}

    # 2. Endpoint senza OUI ma con segnali deboli (rete non classificata)
    #    Il connector decide quali provare facendo TCP probe veloce.
    # Per sicurezza limitiamo a 500 IP in output
    result = list(candidates.values())[:500]
    return {"items": result, "count": len(result)}


# ==================== VAULT CREDENTIALS FOR CONNECTOR ====================

@router.get(f"/{C}/vc")
@router.get("/connector/vault/credentials")
async def connector_get_vault_credentials(request: Request):
    client_data = await verify_connector_request(request)
    client_id = client_data["id"]
    # Return only credentials that belong to this client OR are global (no client_id)
    creds = await db.device_credentials.find(
        {"$or": [{"client_id": client_id}, {"client_id": None}, {"client_id": ""}, {"client_id": {"$exists": False}}]},
        {"_id": 0}
    ).to_list(500)
    result = []
    for c in creds:
        try:
            decrypted = {
                "device_ip": c.get("device_ip"), "device_name": c.get("device_name"),
                "credential_type": c.get("credential_type"),
                "username": security_manager.decrypt_credential(c["username_enc"]),
                "password": security_manager.decrypt_credential(c["password_enc"]),
                "url": c.get("url"), "port": c.get("port"),
            }
            result.append(decrypted)
        except Exception:
            continue
    await audit_logger.log(
        AuditAction.SUSPICIOUS_ACTIVITY,
        user_email=f"connector:{client_data.get('name', 'unknown')}",
        details={"action": "connector_vault_fetch", "client_id": client_id, "count": len(result)},
        severity="info"
    )
    return result


# ==================== STATUS ====================

@router.get("/connector/status")
async def get_connector_status(current_user: dict = Depends(get_current_user)):
    # Legacy v3.x connectors PowerShell.
    connectors = await db.connector_status.find({}, {"_id": 0}).to_list(100)
    # v4 Go agents: li mappiamo nel formato del legacy in modo che la UI
    # li mostri nella stessa pagina senza richiedere fork/refactor del FE.
    v4_docs = await db.managed_agents.find({}, {"_id": 0}).to_list(500)
    now = datetime.now(timezone.utc)
    for a in v4_docs:
        last_seen = a.get("last_heartbeat_at") or a.get("last_hello_at") or a.get("connected_at")
        last_lan = a.get("last_scan_at")
        # Online se heartbeat <120s come i master legacy.
        online = False
        if last_seen:
            try:
                ls = datetime.fromisoformat(last_seen.replace("Z", "+00:00")) if isinstance(last_seen, str) else last_seen
                online = (now - ls).total_seconds() < 120
            except Exception:
                pass
        connectors.append({
            "client_id": a.get("client_id"),
            "hostname": a.get("hostname") or "v4-agent",
            "mode": a.get("role") or "master",
            "online": online,
            "last_seen": last_seen,
            "last_heartbeat_at": last_seen,
            "last_lan_scan_at": last_lan,
            "connector_version": a.get("agent_version") or "4.0.0",
            "agent_v4": True,
            "agent_id": a.get("agent_id"),
            "platform": a.get("os") or "windows",
            "ips": a.get("ips") or [],
            "modules_alive": a.get("modules_alive") or [],
            "modules_stuck": a.get("modules_stuck") or [],
            "cpu_percent": a.get("cpu_percent"),
            "mem_alloc_bytes": a.get("mem_alloc_bytes"),
        })
    return connectors


@router.delete("/connector/status/{hostname}")
async def delete_connector_status(hostname: str, current_user: dict = Depends(get_current_user)):
    result = await db.connector_status.delete_one({"hostname": hostname})
    if result.deleted_count == 0:
        result = await db.connector_status.delete_one({"client_name": hostname})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Connector not found")
    return {"status": "ok"}


@router.post("/connector/{client_id}/force-update")
async def force_connector_update(
    client_id: str,
    hostname: Optional[str] = None,
    mode: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """v3.8.19: Forza aggiornamento di un connector specifico.
    Se `hostname` e' fornito si aggiorna SOLO quello (utile per pushare update
    allo Scanner senza toccare il Master).
    Se `mode` e' fornito (master|scanner) si aggiorna il connector con quel mode.
    Senza param: comportamento legacy (master prima, fallback al primo qualsiasi).
    """
    query: dict = {"client_id": client_id}
    if hostname:
        query["hostname"] = hostname
    if mode:
        query["mode"] = mode
    connector = await db.connector_status.find_one(query, {"_id": 0})
    if not connector and not hostname and not mode:
        # Legacy fallback: master first, poi qualsiasi
        connector = await db.connector_status.find_one({"client_id": client_id, "mode": "master"}, {"_id": 0})
        if not connector:
            connector = await db.connector_status.find_one({"client_id": client_id}, {"_id": 0})
    if not connector:
        raise HTTPException(status_code=404, detail="Connector non trovato")
    # Block force-update on offline connectors: otherwise the order gets stuck in queued forever
    last_seen_raw = connector.get("last_seen")
    is_offline = True
    # v3.8.20: Scanner ha soglia offline piu' larga (10 min vs 3 min del Master).
    # Lo Scanner gira spesso lan-scan che blocca il loop heartbeat per ~30s,
    # piu' la latenza cross-VLAN. 3 min sono troppo stretti e bloccano il push update.
    is_scanner = connector.get("mode") == "scanner"
    offline_threshold = 600 if is_scanner else 180
    if last_seen_raw:
        try:
            last_seen = datetime.fromisoformat(last_seen_raw.replace("Z", "+00:00"))
            elapsed = (datetime.now(timezone.utc) - last_seen).total_seconds()
            is_offline = elapsed > offline_threshold
        except Exception:
            pass
    if is_offline:
        raise HTTPException(
            status_code=409,
            detail=f"Il connector {connector.get('hostname', client_id)} e' OFFLINE (>{offline_threshold//60}min) e non puo' ricevere l'ordine di aggiornamento. Attendi che torni online oppure aggiornalo manualmente sul server."
        )
    update_info = await db.connector_updates.find_one({"active": True}, {"_id": 0})
    if not update_info:
        raise HTTPException(status_code=400, detail="Nessun aggiornamento disponibile")
    if not is_newer_version(update_info["version"], connector.get("connector_version", "0.0.0")):
        raise HTTPException(status_code=400, detail="Il connector e' gia' alla versione piu' recente")
    await db.connector_status.update_one(
        {"client_id": client_id, "hostname": connector.get("hostname"), "mode": connector.get("mode", "master")},
        {"$set": {
            "force_update": True,
            "update_status": "queued",
            "update_progress": 1,
            "update_message": f"Aggiornamento forzato a v{update_info['version']} — in attesa heartbeat",
            "update_timestamp": datetime.now(timezone.utc).isoformat(),
            "target_version": update_info["version"],  # v3.8.21: persist target so heartbeat can auto-clear when reached
        }}
    )
    return {
        "status": "ok",
        "message": f"Aggiornamento forzato per {connector.get('hostname', client_id)}. Verra' applicato al prossimo heartbeat (~60s).",
        "target_version": update_info["version"]
    }


@router.get("/connector/identify")
async def connector_identify(request: Request):
    """Auto-discovery del client_id tramite X-API-Key.

    Uso: quando il connector ha l'API key ma non il client_id (es. wizard installer
    pre-v3.5.16 che non chiedeva client_id), questo endpoint permette di ricavarlo
    autonomamente senza che l'admin debba andare nel Center UI a copiarlo manualmente.

    Richiede solo X-API-Key header (no HMAC). Sicuro perche' l'API key stessa gia'
    autentica univocamente il client nel DB.
    """
    client_data = await validate_api_key(request)
    return {
        "client_id": client_data["id"],
        "client_name": client_data.get("name", ""),
        "status": "ok",
    }


@router.get("/connector/by-hostname/{hostname}")
async def connector_by_hostname(hostname: str, request: Request):
    """Preflight wizard v3.5.17: verifica se un connector con quell'hostname è già
    registrato per il cliente (evita doppioni). Richiede X-API-Key."""
    client_data = await validate_api_key(request)
    hostname = (hostname or "").strip()[:256]
    if not hostname:
        return {"exists": False}
    doc = await db.connector_status.find_one(
        {"client_id": client_data["id"], "hostname": hostname},
        {"_id": 0, "hostname": 1, "connector_version": 1, "last_heartbeat": 1, "connector_ip": 1},
    )
    if not doc:
        return {"exists": False}
    return {
        "exists": True,
        "hostname": doc.get("hostname", ""),
        "version": doc.get("connector_version", ""),
        "last_heartbeat": doc.get("last_heartbeat", ""),
        "connector_ip": doc.get("connector_ip", ""),
    }


# ==================== AUTO-UPDATE ====================

@router.get(f"/{C}/uc")
@router.get("/connector/update-check")
async def connector_update_check(request: Request):
    api_key = request.headers.get("X-API-Key")
    client_data = None
    if api_key:
        client_data = await db.clients.find_one({"api_key": api_key}, {"_id": 0})
        if not client_data:
            raise HTTPException(status_code=401, detail="Invalid API key")
    update_info = await db.connector_updates.find_one({"active": True}, {"_id": 0})
    if not update_info:
        return {"update_available": False, "latest_version": "1.0.0"}

    # v3.8.26 BUG FIX critico: prima `find_one({"client_id": cid})` ritornava IL
    # PRIMO connector del cliente, indipendentemente dalla mode (master/scanner).
    # Quando il Master era gia' a vN ma lo Scanner era a vN-K, lo Scanner chiamando
    # update-check riceveva la versione del Master come "current_version" e il
    # backend rispondeva update_available=false: lo Scanner non si aggiornava mai
    # ("fa tutto il processo ma non aggiorna nulla" - segnalato dall'utente).
    # Fix:
    #   - Se il connector passa ?hostname=X (e/o ?mode=Y) come query string,
    #     usiamo quei parametri per trovare il SUO record specifico.
    #   - Senza query string (connector legacy), prendiamo la versione MINIMA
    #     tra tutti i connector del cliente: cosi' anche uno solo "indietro"
    #     vede update_available=true e si aggiorna (compat retro v3.7-3.8.13).
    current_version = "0.0.0"
    if client_data:
        cid = client_data["id"]
        hostname_q = (request.query_params.get("hostname") or "").strip()
        mode_q = (request.query_params.get("mode") or "").strip()
        connector = None
        if hostname_q or mode_q:
            q: dict = {"client_id": cid}
            if hostname_q:
                q["hostname"] = hostname_q
            if mode_q:
                q["mode"] = mode_q
            connector = await db.connector_status.find_one(q, {"_id": 0, "connector_version": 1})
        if connector:
            current_version = connector.get("connector_version", "0.0.0")
        else:
            # Legacy fallback: usa la versione MINIMA tra tutti i connector di
            # questo client. Se anche solo uno e' dietro, ritorna update_available
            # = true. Cosi' il vecchio Scanner senza query params si aggiorna
            # comunque correttamente.
            cursor = db.connector_status.find({"client_id": cid}, {"_id": 0, "connector_version": 1})
            min_v: Optional[str] = None
            async for doc in cursor:
                v = doc.get("connector_version") or "0.0.0"
                if min_v is None or is_newer_version(min_v, v):
                    min_v = v
            current_version = min_v or "0.0.0"

    published_version = update_info["version"]
    update_needed = is_newer_version(published_version, current_version)
    return {
        "update_available": update_needed, "latest_version": published_version,
        "filename": update_info["filename"],  # v3.6.16 fix: update_check.ps1 legge $checkResponse.filename
        "download_url": f"/api/connector/download/{update_info['filename']}",
        "changelog": update_info.get("changelog", ""),
        "published_at": update_info.get("published_at", ""),
        "file_size": update_info.get("file_size", 0),
        # v3.8.25: integrity hash — il connector PowerShell verifica via Get-FileHash
        # SHA256 dopo il download. Se mismatch -> abort senza estrarre/copiare.
        "sha256": update_info.get("sha256", ""),
        # v3.8.26: aiuto debug per il connector — espone quale versione
        # il backend pensa che il connector abbia. Se il connector vede una
        # version diversa dalla propria reale, sa che sta colpendo un altro doc.
        "current_version_seen_by_center": current_version,
    }


@router.get("/connector/download/{filename}")
async def connector_download(filename: str, request: Request):
    # Allow either (1) a valid connector API key, or (2) an admin JWT — admins can
    # grab the latest ZIP manually from the browser, connectors pull via API key.
    client_data = None
    try:
        client_data = await verify_connector_request(request)
    except Exception:
        pass
    if not client_data:
        # Try admin JWT (Authorization: Bearer ...)
        auth_hdr = request.headers.get("Authorization") or request.headers.get("authorization") or ""
        token_hdr = None
        if auth_hdr.lower().startswith("bearer "):
            token_hdr = auth_hdr.split(" ", 1)[1]
        # Allow also ?token=<jwt> for direct browser download (anchor href)
        if not token_hdr:
            token_hdr = request.query_params.get("token")
        if token_hdr:
            try:
                import jwt as _jwt
                from deps import JWT_SECRET, JWT_ALGORITHM
                payload = _jwt.decode(token_hdr, JWT_SECRET, algorithms=[JWT_ALGORITHM])
                user_id = payload.get("user_id")
                if user_id:
                    user = await db.users.find_one({"id": user_id}, {"_id": 0, "role": 1, "email": 1})
                    if user and user.get("role") in ("admin", "superadmin", "security_admin"):
                        client_data = {"_admin": True, "email": user.get("email")}
            except Exception:
                pass
    if not client_data:
        raise HTTPException(status_code=401, detail="Invalid API key or admin token required")
    data = await _load_connector_zip(filename)
    if data is None:
        raise HTTPException(status_code=404, detail="File not found")
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/connector/public-download/latest")
async def connector_public_download_latest():
    """Public download of the latest active connector ZIP. No auth required.

    Sicuro perche':
    - Lo ZIP contiene solo gli script PowerShell open (no segreti, no credenziali).
    - Le credenziali (api_key, hmac secret) sono salvate in config.json LOCALE
      del cliente (in ProgramData), mai distribuite nel binario.
    - Permette al cliente di fare bootstrap manuale o disaster recovery senza
      conoscere il filename esatto.
    """
    update_info = await db.connector_updates.find_one({"active": True}, {"_id": 0})
    if not update_info:
        raise HTTPException(status_code=404, detail="Nessun aggiornamento attivo")
    filename = update_info.get("filename", "")
    if not filename or not re.match(r"^86NocConnector_v[\d\.]+\.zip$", filename):
        raise HTTPException(status_code=500, detail="Filename non valido")
    data = await _load_connector_zip(filename)
    if data is None:
        raise HTTPException(status_code=404, detail="File ZIP non trovato sul server")
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


_connector_gridfs = None


def _connector_bucket():
    """GridFS bucket per gli ZIP del connector: storage PERSISTENTE su MongoDB
    (sopravvive ai restart del pod, a differenza del filesystem effimero)."""
    global _connector_gridfs
    if _connector_gridfs is None:
        _connector_gridfs = AsyncIOMotorGridFSBucket(db, bucket_name="connector_zips")
    return _connector_gridfs


async def _store_connector_zip(filename: str, content: bytes):
    bucket = _connector_bucket()
    async for f in bucket.find({"filename": filename}):
        await bucket.delete(f._id if hasattr(f, "_id") else f["_id"])
    await bucket.upload_from_stream(filename, content)


async def _load_connector_zip(filename: str):
    bucket = _connector_bucket()
    docs = await bucket.find({"filename": filename}).sort("uploadDate", -1).to_list(1)
    if not docs:
        return None
    d = docs[0]
    fid = d._id if hasattr(d, "_id") else d["_id"]
    stream = await bucket.open_download_stream(fid)
    return await stream.read()


@router.post("/connector/upload-update")
async def upload_connector_update(request: Request, file: UploadFile = File(...), current_user: dict = Depends(get_current_user)):
    if current_user.get("role") not in ["admin", "security_admin"]:
        raise HTTPException(status_code=403, detail="Admin role required")
    if not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only ZIP files accepted")
    body = await request.form()
    version = body.get("version", "")
    changelog = body.get("changelog", "")
    if not version:
        raise HTTPException(status_code=400, detail="Version is required")
    safe_filename = f"86NocConnector_v{version}.zip"
    content = await file.read()
    try:
        await _store_connector_zip(safe_filename, content)
    except Exception as e:
        import logging
        logging.error(f"Errore salvataggio ZIP {safe_filename}: {e}")
        raise HTTPException(status_code=500, detail=f"Errore salvataggio ZIP: {e}")

    # v3.8.25: integrity hash — calcoliamo SHA256 del ZIP e lo includiamo in
    # /update-check cosi' il connector PowerShell verifica il download e abortisce
    # in caso di MITM / corruzione di rete / proxy che riscrive il body.
    import hashlib
    sha256 = hashlib.sha256(content).hexdigest()

    await db.connector_updates.update_many({}, {"$set": {"active": False}})
    update_doc = {
        "version": version, "filename": safe_filename, "changelog": changelog,
        "file_size": len(content), "sha256": sha256, "active": True,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "uploaded_by": current_user.get("name", "admin")
    }
    await db.connector_updates.insert_one(update_doc)

    return {
        "status": "ok", "version": version, "filename": safe_filename,
        "connectors_will_update": "I connettori si aggiorneranno automaticamente entro 5 minuti (oppure immediatamente cliccando Aggiorna)"
    }


@router.get("/connector/update-info")
async def get_connector_update_info(current_user: dict = Depends(get_current_user)):
    update_info = await db.connector_updates.find_one({"active": True}, {"_id": 0})
    total_connectors = await db.connector_status.count_documents({})
    if update_info:
        all_connectors = await db.connector_status.find({}, {"_id": 0, "connector_version": 1}).to_list(500)
        updated = sum(1 for c in all_connectors if not is_newer_version(update_info["version"], c.get("connector_version", "0.0.0")))
        update_info["total_connectors"] = total_connectors
        update_info["updated_connectors"] = updated
        update_info["pending_connectors"] = total_connectors - updated
    return update_info or {"version": "1.0.0", "total_connectors": total_connectors, "updated_connectors": 0, "pending_connectors": 0}


@router.post("/admin/connector/rebuild-zip")
async def admin_rebuild_connector_zip(request: Request, current_user: dict = Depends(get_current_user)):
    """Builda lo ZIP del connector dai sorgenti correnti in /app/noc-connector/.

    Body JSON: { "version": "3.8.25", "changelog": "..." }

    Cosa fa:
    1. Pacchettizza i sorgenti (con elenco esplicito di file inclusi — niente glob furbo)
    2. Inietta il version.json al volo con la versione passata
    3. Calcola SHA256 dello ZIP
    4. Marca attivo nel DB (disattiva i precedenti)
    5. Copia nelle cartelle public per /86NocConnector.zip pubblico

    Restituisce: { version, filename, size, sha256, files_included, copied_public_paths }
    """
    if current_user.get("role") not in ["admin", "security_admin"]:
        raise HTTPException(status_code=403, detail="Admin role required")
    body = await request.json()
    version = (body.get("version") or "").strip()
    changelog = (body.get("changelog") or "").strip()
    if not version:
        raise HTTPException(status_code=400, detail="version richiesta (es. '3.8.25')")
    try:
        from build_connector_zip import build_connector_zip, copy_to_public_dirs
        from pathlib import Path as _Path
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"Build module non disponibile: {e}")
    try:
        info = build_connector_zip(version, changelog, current_user.get("name", "admin"))
    except FileNotFoundError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("rebuild-zip fallito")
        raise HTTPException(status_code=500, detail=f"Build fallita: {e}")

    # Pubblica nel DB (in-process async, no asyncio.run)
    await db.connector_updates.update_many({}, {"$set": {"active": False}})
    await db.connector_updates.insert_one({
        "version": info["version"],
        "filename": info["filename"],
        "changelog": changelog,
        "file_size": info["size"],
        "sha256": info["sha256"],
        "active": True,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "uploaded_by": current_user.get("name", "admin"),
        "build_method": "rebuild-from-source",
    })
    copied = copy_to_public_dirs(_Path(info["path"]))
    return {
        "status": "ok",
        "version": info["version"],
        "filename": info["filename"],
        "size": info["size"],
        "sha256": info["sha256"],
        "files_included": info["files_included"],
        "copied_public_paths": copied,
        "message": "ZIP rebuildato dai sorgenti, marcato attivo, connettori si aggiorneranno entro 5 min.",
    }


@router.post(f"/{C}/up")
@router.post("/connector/update-progress")
async def connector_update_progress(request: Request):
    client_data = await verify_connector_request(request)
    body = await request.json()
    progress = body.get("progress", 0)
    status = body.get("status", "unknown")
    message = body.get("message", "")
    hostname = body.get("hostname")
    # v3.8.1: il progresso di update si applica solo al master (lo scanner non riceve update via NOC)
    flt = {"client_id": client_data["id"], "mode": "master"}
    if hostname:
        flt["hostname"] = hostname
    await db.connector_status.update_one(
        flt,
        {"$set": {
            "update_progress": progress, "update_status": status,
            "update_message": message, "update_timestamp": datetime.now(timezone.utc).isoformat()
        }}
    )
    return {"status": "ok"}


@router.post("/connector/{connector_id}/reset-update-status")
async def reset_connector_update_status(
    connector_id: str,
    hostname: Optional[str] = None,
    mode: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    if current_user.get("role") not in ["admin"]:
        raise HTTPException(status_code=403, detail="Solo admin")
    # v3.8.20: reset selettivo per hostname/mode (utile per uscire da loop di un solo Scanner
    # senza toccare il Master). Senza param: reset di tutti i connector del client.
    query: dict = {"client_id": connector_id}
    if hostname:
        query["hostname"] = hostname
    if mode:
        query["mode"] = mode
    result = await db.connector_status.update_many(
        query,
        {"$unset": {"update_status": "", "force_update": "", "update_progress": "", "update_message": "", "update_timestamp": ""}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Connettore non trovato")
    return {"status": "ok", "message": f"Stato aggiornamento resettato su {result.matched_count} connector(s)", "matched": result.matched_count}


# ==================== DEVICE MANAGEMENT ====================

@router.post(f"/{C}/dr")
async def _check_device_thresholds(client_id: str, dev: dict, prev_status: Optional[dict]):
    """Generate alerts for threshold crossings and state changes on a device."""
    device_ip = dev["device_ip"]
    device_name = dev.get("device_name") or device_ip
    device_type = dev.get("device_class") or "generic"
    now_iso = datetime.now(timezone.utc).isoformat()

    # Load client thresholds with defaults (global fallback)
    th = await db.alert_thresholds.find_one({"client_id": client_id}, {"_id": 0}) or {}
    cpu_crit = th.get("cpu_critical_pct", 95)
    cpu_warn = th.get("cpu_warning_pct", 80)
    mem_crit = th.get("memory_critical_pct", 95)
    mem_warn = th.get("memory_warning_pct", 85)
    temp_crit = 75  # fallback hardcoded
    temp_warn = 65
    offline_after_min = th.get("offline_alert_after_min", 5)

    # FASE A: Override con le soglie del profilo vendor se disponibili
    profile_key = dev.get("profile_key") or (prev_status or {}).get("profile_key")
    if not profile_key:
        md = await db.managed_devices.find_one(
            {"client_id": client_id, "ip": device_ip},
            {"_id": 0, "profile_key": 1}
        ) or {}
        profile_key = md.get("profile_key")
    profile_thresholds = {}
    profile_family = None
    if profile_key:
        try:
            from device_profiles import get_effective_profile
            prof = await get_effective_profile(db, profile_key)
            if prof:
                profile_family = prof.get("family")
                profile_thresholds = prof.get("thresholds") or {}
                # Override only if profile specifies (profile wins on per-device tuning)
                if "cpu_crit_pct" in profile_thresholds:
                    cpu_crit = profile_thresholds["cpu_crit_pct"]
                if "cpu_warn_pct" in profile_thresholds:
                    cpu_warn = profile_thresholds["cpu_warn_pct"]
                if "mem_crit_pct" in profile_thresholds:
                    mem_crit = profile_thresholds["mem_crit_pct"]
                if "mem_warn_pct" in profile_thresholds:
                    mem_warn = profile_thresholds["mem_warn_pct"]
                if "temp_crit_c" in profile_thresholds:
                    temp_crit = profile_thresholds["temp_crit_c"]
                if "temp_warn_c" in profile_thresholds:
                    temp_warn = profile_thresholds["temp_warn_c"]
        except Exception:
            pass

    alerts_to_create = []

    # --- Reachability / offline transition
    reachable = dev.get("reachable", True)
    prev_reachable = (prev_status or {}).get("reachable", True) if prev_status else True
    if not reachable and prev_reachable:
        # Use unreachable_since to debounce: only alert if down >= offline_after_min
        unreachable_since = (prev_status or {}).get("unreachable_since") or now_iso
        try:
            minutes_down = (datetime.now(timezone.utc) - datetime.fromisoformat(unreachable_since.replace("Z", "+00:00"))).total_seconds() / 60
        except Exception:
            minutes_down = offline_after_min
        if minutes_down >= offline_after_min or True:  # first transition: fire immediately
            alerts_to_create.append({
                "severity": "critical",
                "title": f"Dispositivo OFFLINE: {device_name}",
                "message": f"{device_name} ({device_ip}) non risponde al polling SNMP/Ping",
                "source_type": "connector_offline",
            })
    elif not reachable and not prev_reachable and prev_status:
        # ancora offline: heartbeat sull'alert esistente (igiene P1.10)
        from alert_filter import touch_alert
        await touch_alert(db, {"client_id": client_id, "device_ip": device_ip, "source_type": "connector_offline"})
    elif reachable and not prev_reachable:
        alerts_to_create.append({
            "severity": "low",
            "title": f"Dispositivo ONLINE (ripristinato): {device_name}",
            "message": f"{device_name} ({device_ip}) ha ripreso a rispondere",
            "source_type": "connector_recovery",
        })
        # Resolve previous offline alerts
        await db.alerts.update_many(
            {"client_id": client_id, "device_ip": device_ip, "source_type": "connector_offline", "status": "active"},
            {"$set": {"status": "resolved", "resolved_at": now_iso}}
        )

    # --- CPU
    cpu = dev.get("cpu_usage")
    if cpu is not None and isinstance(cpu, (int, float)):
        if cpu >= cpu_crit:
            alerts_to_create.append({
                "severity": "critical",
                "title": f"CPU critica ({int(cpu)}%): {device_name}",
                "message": f"Utilizzo CPU {cpu}% su {device_name} ({device_ip}) — soglia critica {cpu_crit}%",
                "source_type": "threshold_cpu",
            })
        elif cpu >= cpu_warn:
            alerts_to_create.append({
                "severity": "high",
                "title": f"CPU elevata ({int(cpu)}%): {device_name}",
                "message": f"Utilizzo CPU {cpu}% su {device_name} ({device_ip}) — soglia warning {cpu_warn}%",
                "source_type": "threshold_cpu",
            })

    # --- Memory
    mem = dev.get("memory_usage")
    if mem is not None and isinstance(mem, (int, float)):
        if mem >= mem_crit:
            alerts_to_create.append({
                "severity": "critical",
                "title": f"RAM critica ({int(mem)}%): {device_name}",
                "message": f"Utilizzo RAM {mem}% su {device_name} ({device_ip}) — soglia critica {mem_crit}%",
                "source_type": "threshold_memory",
            })
        elif mem >= mem_warn:
            alerts_to_create.append({
                "severity": "high",
                "title": f"RAM elevata ({int(mem)}%): {device_name}",
                "message": f"Utilizzo RAM {mem}% su {device_name} ({device_ip}) — soglia warning {mem_warn}%",
                "source_type": "threshold_memory",
            })

    # --- Temperature (generic SNMP temp, not Redfish)
    #     Soglie unificate: override device > cliente-per-tipo > profilo > default-tipo
    temp = dev.get("temperature")
    if temp is not None and isinstance(temp, (int, float)):
        try:
            from hardware_alerts import resolve_temp_thresholds
            _dov = await db.managed_devices.find_one(
                {"client_id": client_id, "$or": [{"ip": device_ip}, {"ip_address": device_ip}]},
                {"_id": 0, "temp_warn_c": 1, "temp_crit_c": 1, "device_type": 1}) or {}
            device_override = {"warn": _dov.get("temp_warn_c"), "crit": _dov.get("temp_crit_c")}
            client_by_type = th.get("temp_by_type") or {}
            t_warn, t_crit = resolve_temp_thresholds(
                profile_thresholds, (_dov.get("device_type"), device_type, profile_key, profile_family),
                device_override, client_by_type)
        except Exception:
            t_warn, t_crit = temp_warn, temp_crit
        if t_crit is not None and temp >= t_crit:
            alerts_to_create.append({
                "severity": "critical",
                "title": f"Temperatura critica ({temp}°C): {device_name}",
                "message": f"Temperatura {temp}°C via SNMP su {device_name} ({device_ip}) — soglia critica {t_crit:.0f}°C",
                "source_type": "threshold_temp",
            })
        elif t_warn is not None and temp >= t_warn:
            alerts_to_create.append({
                "severity": "high",
                "title": f"Temperatura elevata ({temp}°C): {device_name}",
                "message": f"Temperatura {temp}°C via SNMP su {device_name} ({device_ip}) — soglia warning {t_warn:.0f}°C",
                "source_type": "threshold_temp",
            })

    # --- Port link DOWN (SNMP ifOperStatus)
    for p in (dev.get("ports") or []):
        # Only alert if previously up and now down
        if isinstance(p, dict) and p.get("oper_status") == "down" and p.get("admin_status") == "up":
            port_name = p.get("name") or p.get("index") or "?"
            alerts_to_create.append({
                "severity": "high",
                "title": f"Porta LAN DOWN: {port_name} ({device_name})",
                "message": f"Interfaccia {port_name} su {device_name} ({device_ip}) in stato operativo DOWN (admin UP)",
                "source_type": "threshold_port_down",
            })

    # --- FASE B: Vendor-specific metrics evaluation
    # Alert sui valori critici anche se il profilo non è associato (hard-coded fallback thresholds).
    vendor_metrics = dev.get("vendor_metrics") or {}
    if vendor_metrics:
        # Synology RAID / Disk / Temperature
        # --- Synology: disk / RAID status
        raid_status = vendor_metrics.get("raidStatus")
        if raid_status is not None:
            # Synology convention: 1=Normal, 2=Repairing, 3=Migrating, 4=Expanding, 5=Deleting,
            # 6=Creating, 7=RaidSyncing, 8=RaidParityChecking, 9=RaidAssembling,
            # 10=Canceling, 11=Degraded, 12=Crashed
            raid_code = int(raid_status) if isinstance(raid_status, (int, float)) else -1
            if raid_code == 11:
                alerts_to_create.append({
                    "severity": "high",
                    "title": f"RAID DEGRADED: {device_name}",
                    "message": f"Volume RAID su {device_name} ({device_ip}) in stato Degraded (disco guasto). Azione: controllare lo stato dei dischi e sostituire quello rotto.",
                    "source_type": "vendor_raid_degraded",
                })
            elif raid_code == 12:
                alerts_to_create.append({
                    "severity": "critical",
                    "title": f"RAID CRASHED: {device_name}",
                    "message": f"Volume RAID su {device_name} ({device_ip}) in stato Crashed (perdita dati possibile). Intervento URGENTE richiesto.",
                    "source_type": "vendor_raid_crashed",
                })

        # --- Synology: disk temperature (table walk: diskTemperature)
        # Soglie: override device (disk) > cliente-per-tipo > profilo > default 50/60
        try:
            from hardware_alerts import resolve_temp_thresholds as _rtt
            _dmd = await db.managed_devices.find_one(
                {"client_id": client_id, "$or": [{"ip": device_ip}, {"ip_address": device_ip}]},
                {"_id": 0, "disk_temp_warn_c": 1, "disk_temp_crit_c": 1, "device_type": 1}) or {}
            _dov_disk = {"disk_warn": _dmd.get("disk_temp_warn_c"), "disk_crit": _dmd.get("disk_temp_crit_c")}
            disk_temp_warn, disk_temp_crit = _rtt(
                profile_thresholds, (_dmd.get("device_type"), device_type, profile_key, profile_family),
                _dov_disk, th.get("temp_by_type") or {}, kind="disk", fallback=(50, 60))
        except Exception:
            disk_temp_crit = profile_thresholds.get("disk_temp_crit_c", 60)
            disk_temp_warn = profile_thresholds.get("disk_temp_warn_c", 50)
        disk_temps = vendor_metrics.get("diskTemperature") or {}
        if isinstance(disk_temps, dict):
            for idx, t in disk_temps.items():
                try:
                    tv = float(t)
                    if tv >= disk_temp_crit:
                        alerts_to_create.append({
                            "severity": "critical",
                            "title": f"Disco {idx} temp critica ({int(tv)}°C): {device_name}",
                            "message": f"Disco {idx} di {device_name} ({device_ip}) a {tv}°C — soglia critica {disk_temp_crit}°C",
                            "source_type": "vendor_disk_temp",
                        })
                    elif tv >= disk_temp_warn:
                        alerts_to_create.append({
                            "severity": "high",
                            "title": f"Disco {idx} temp alta ({int(tv)}°C): {device_name}",
                            "message": f"Disco {idx} di {device_name} ({device_ip}) a {tv}°C — warning {disk_temp_warn}°C",
                            "source_type": "vendor_disk_temp",
                        })
                except (ValueError, TypeError):
                    pass

        # --- APC UPS: battery status (upsBatteryStatus OID enum: 1=unknown, 2=batteryNormal, 3=batteryLow, 4=batteryDepleted)
        ups_batt = vendor_metrics.get("upsBatteryStatus")
        if ups_batt is not None:
            try:
                batt_code = int(ups_batt)
                if batt_code == 3:
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"UPS batteria BASSA: {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) in stato 'Battery Low'. Verificare carica e programmare test batteria.",
                        "source_type": "vendor_ups_battery_low",
                    })
                elif batt_code == 4:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"UPS batteria ESAURITA: {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) in stato 'Battery Depleted'. Il sistema si spegnerà al prossimo blackout. Intervento IMMEDIATO.",
                        "source_type": "vendor_ups_battery_depleted",
                    })
            except (ValueError, TypeError):
                pass

        # --- APC UPS: output source (upsOutputSource: 3=normal, 4=bypass, 5=battery, 6=booster, 7=reducer)
        out_src = vendor_metrics.get("upsOutputSource")
        if out_src is not None:
            try:
                src_code = int(out_src)
                if src_code == 5:
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"UPS su BATTERIA: {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) sta alimentando il carico dalla batteria (blackout o sottotensione). Runtime limitato.",
                        "source_type": "vendor_ups_on_battery",
                    })
            except (ValueError, TypeError):
                pass

        # --- APC UPS: battery charge %
        batt_pct = vendor_metrics.get("upsEstimatedChargeRemaining")
        batt_crit = profile_thresholds.get("battery_crit_pct", 20)
        batt_warn = profile_thresholds.get("battery_warn_pct", 50)
        if batt_pct is not None:
            try:
                pct = float(batt_pct)
                if pct <= batt_crit:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"UPS carica critica ({int(pct)}%): {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) batteria al {pct}% — soglia critica {batt_crit}%",
                        "source_type": "vendor_ups_battery_pct",
                    })
                elif pct <= batt_warn:
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"UPS carica bassa ({int(pct)}%): {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) batteria al {pct}% — warning {batt_warn}%",
                        "source_type": "vendor_ups_battery_pct",
                    })
            except (ValueError, TypeError):
                pass

        # --- Fortinet: VPN tunnel down (tabella)
        vpn_tunnels = vendor_metrics.get("fgVpnTunnelStatus") or {}
        if isinstance(vpn_tunnels, dict):
            for tname, tstatus in vpn_tunnels.items():
                try:
                    tc = int(tstatus)
                    # Fortinet: 1=down, 2=up
                    if tc == 1:
                        alerts_to_create.append({
                            "severity": "high",
                            "title": f"VPN tunnel DOWN: {tname} ({device_name})",
                            "message": f"Tunnel VPN '{tname}' su Fortinet {device_name} ({device_ip}) in stato DOWN. Verifica connettività remota.",
                            "source_type": "vendor_vpn_down",
                        })
                except (ValueError, TypeError):
                    pass

        # --- Fortinet: HA cluster status (fgHaStatsSyncStatus)
        ha_sync = vendor_metrics.get("fgHaStatsSyncStatus")
        if ha_sync is not None:
            try:
                hs = int(ha_sync)
                # 0=out-of-sync, 1=in-sync
                if hs == 0:
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"HA cluster OUT-OF-SYNC: {device_name}",
                        "message": f"Fortinet {device_name} ({device_ip}) HA cluster non sincronizzato. I cambi di config non sono replicati.",
                        "source_type": "vendor_ha_out_of_sync",
                    })
            except (ValueError, TypeError):
                pass

        # --- Synology: systemStatus (1=Normal, 2=Failed)
        sys_st = vendor_metrics.get("systemStatus")
        if sys_st is not None:
            try:
                if int(sys_st) == 2:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"System FAILED: {device_name}",
                        "message": f"Synology {device_name} ({device_ip}) systemStatus=FAILED. Verificare log DSM.",
                        "source_type": "vendor_synology_system_failed",
                    })
            except (ValueError, TypeError):
                pass

        # --- Synology: diskStatus table (2=Init, 3=SysPart failed, 4=Crashed, 5=Failed)
        disk_statuses = vendor_metrics.get("diskStatus") or {}
        if isinstance(disk_statuses, dict):
            for idx, st in disk_statuses.items():
                try:
                    sc = int(st)
                    if sc in (4, 5):
                        alerts_to_create.append({
                            "severity": "critical",
                            "title": f"Disco {idx} {'CRASHED' if sc == 4 else 'FAILED'}: {device_name}",
                            "message": f"Disco {idx} su {device_name} ({device_ip}) in stato {sc} (4=Crashed, 5=Failed). Sostituire il disco.",
                            "source_type": "vendor_disk_failed",
                        })
                    elif sc == 3:
                        alerts_to_create.append({
                            "severity": "high",
                            "title": f"Disco {idx} SysPart Failed: {device_name}",
                            "message": f"Disco {idx} su {device_name} ({device_ip}) ha system partition corrotta. Riparazione necessaria.",
                            "source_type": "vendor_disk_syspart_failed",
                        })
                except (ValueError, TypeError):
                    pass

        # --- Access Point: SATURAZIONE RF (numero client Wi-Fi connessi)
        # OID per vendor (riportati dal poller sotto vendor_metrics):
        #   TP-Link Omada/EAP -> tpDot11ClientNum
        #   Aruba Instant On  -> dot11AssociatedStationCount
        #   UniFi             -> unifiApClients
        # Soglie dal profilo: clients_warn (default 50), clients_crit (default 80).
        wifi_clients = None
        for ck in ("tpDot11ClientNum", "dot11AssociatedStationCount",
                   "unifiApClients", "wifiClients", "clientCount"):
            cv = vendor_metrics.get(ck)
            if cv is None:
                continue
            if isinstance(cv, dict):
                # tabella per-radio → somma i client di tutte le radio
                nums = [float(x) for x in cv.values() if isinstance(x, (int, float))]
                cv = sum(nums) if nums else None
            if cv is not None:
                try:
                    wifi_clients = int(float(cv))
                    break
                except (ValueError, TypeError):
                    continue
        if wifi_clients is not None:
            clients_warn = profile_thresholds.get("clients_warn", 50)
            clients_crit = profile_thresholds.get("clients_crit", 80)
            if wifi_clients >= clients_crit:
                alerts_to_create.append({
                    "severity": "critical",
                    "title": f"Saturazione RF ({wifi_clients} client): {device_name}",
                    "message": f"Access Point {device_name} ({device_ip}) ha {wifi_clients} client Wi-Fi connessi — soglia critica {clients_crit}. Rischio degrado latenza e perdita pacchetti: valutare un secondo AP o bilanciamento banda.",
                    "source_type": "vendor_rf_saturation",
                })
            elif wifi_clients >= clients_warn:
                alerts_to_create.append({
                    "severity": "high",
                    "title": f"Saturazione RF ({wifi_clients} client): {device_name}",
                    "message": f"Access Point {device_name} ({device_ip}) ha {wifi_clients} client Wi-Fi connessi — soglia warning {clients_warn}. Banda RF sotto pressione.",
                    "source_type": "vendor_rf_saturation",
                })

        # --- Generic UPS (RFC 1628): RIELLO/XANTO, CyberPower, Eaton, Socomec
        #     Riusa upsBatteryStatus, upsOutputSource, upsEstimatedChargeRemaining (già evaluated sopra)
        # --- UPS Runtime residuo
        runtime = vendor_metrics.get("upsEstimatedMinutesRemaining")
        if runtime is not None:
            try:
                rt = float(runtime)
                runtime_crit = profile_thresholds.get("runtime_min_crit", 5)
                runtime_warn = profile_thresholds.get("runtime_min_warn", 15)
                if rt <= runtime_crit:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"UPS runtime CRITICO ({int(rt)}min): {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) residuo batteria solo {rt} min — soglia {runtime_crit} min",
                        "source_type": "vendor_ups_runtime",
                    })
                elif rt <= runtime_warn:
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"UPS runtime basso ({int(rt)}min): {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) residuo batteria {rt} min — warning {runtime_warn} min",
                        "source_type": "vendor_ups_runtime",
                    })
            except (ValueError, TypeError):
                pass

        # --- UPS Output Load %
        load = vendor_metrics.get("upsOutputPercentLoad")
        if isinstance(load, dict):
            # Table: take max
            load_vals = [float(v) for v in load.values() if isinstance(v, (int, float))]
            if load_vals:
                load = max(load_vals)
        if load is not None:
            try:
                lv = float(load)
                load_crit = profile_thresholds.get("load_pct_crit", 90)
                if lv >= load_crit:
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"UPS sovraccarico ({int(lv)}%): {device_name}",
                        "message": f"UPS {device_name} ({device_ip}) carico output {lv}% — soglia {load_crit}%",
                        "source_type": "vendor_ups_overload",
                    })
            except (ValueError, TypeError):
                pass

        # --- HPE Comware switch: CPU/Memory/Temperature (tabelle indicizzate per modulo)
        # h3cEntityExtCpuUsage, h3cEntityExtMemUsage, h3cEntityExtTemperature
        cpu_warn = profile_thresholds.get("cpu_warn_pct", 70)
        cpu_crit = profile_thresholds.get("cpu_crit_pct", 90)
        mem_warn = profile_thresholds.get("mem_warn_pct", 80)
        mem_crit = profile_thresholds.get("mem_crit_pct", 95)
        temp_warn = profile_thresholds.get("temp_warn_c", 55)
        temp_crit = profile_thresholds.get("temp_crit_c", 70)

        for metric_key, label in [
            ("h3cEntityExtCpuUsage", "CPU"),
            ("cpuUtil", "CPU"),              # HP ProCurve
            ("cpuUsage", "CPU"),             # QNAP
            ("cpuUtilization", "CPU"),       # UniFi generic
            ("tpSysCpuUsage", "CPU"),        # TP-Link Omada EAP
            ("tpSysMonitorCpu1Minute", "CPU"),   # TP-Link JetStream switch (TPLINK-SYSMONITOR-MIB)
            ("mtxrHlProcessorTemperature", "CPU Temp"),  # MikroTik
        ]:
            val = vendor_metrics.get(metric_key)
            if isinstance(val, dict):
                vals = [float(v) for v in val.values() if isinstance(v, (int, float))]
                if vals:
                    val = max(vals)
            if val is not None:
                try:
                    v = float(val)
                    if "Temp" in label:
                        if v >= temp_crit:
                            alerts_to_create.append({
                                "severity": "critical",
                                "title": f"{label} critica ({int(v)}°C): {device_name}",
                                "message": f"{device_name} ({device_ip}) {label} {v}°C — soglia critica {temp_crit}°C",
                                "source_type": f"vendor_{metric_key}_temp",
                            })
                        elif v >= temp_warn:
                            alerts_to_create.append({
                                "severity": "high",
                                "title": f"{label} alta ({int(v)}°C): {device_name}",
                                "message": f"{device_name} ({device_ip}) {label} {v}°C — warning {temp_warn}°C",
                                "source_type": f"vendor_{metric_key}_temp",
                            })
                    else:
                        if v >= cpu_crit:
                            alerts_to_create.append({
                                "severity": "critical",
                                "title": f"{label} {int(v)}% (critico): {device_name}",
                                "message": f"{device_name} ({device_ip}) {label} {v}% — soglia critica {cpu_crit}%",
                                "source_type": f"vendor_{metric_key}_high",
                            })
                        elif v >= cpu_warn:
                            alerts_to_create.append({
                                "severity": "high",
                                "title": f"{label} {int(v)}%: {device_name}",
                                "message": f"{device_name} ({device_ip}) {label} {v}% — warning {cpu_warn}%",
                                "source_type": f"vendor_{metric_key}_high",
                            })
                except (ValueError, TypeError):
                    pass

        # --- TP-Link (EAP / JetStream): memoria via MIB privata
        for metric_key in ("tpSysMemoryUsage", "tpSysMonitorMemUtilization"):
            val = vendor_metrics.get(metric_key)
            if isinstance(val, dict):
                vals = [float(v) for v in val.values() if isinstance(v, (int, float))]
                val = max(vals) if vals else None
            if val is None:
                continue
            try:
                v = float(val)
            except (ValueError, TypeError):
                continue
            if v >= mem_crit:
                alerts_to_create.append({"severity": "critical", "title": f"RAM {int(v)}% (critico): {device_name}",
                                         "message": f"{device_name} ({device_ip}) RAM {v}% — soglia critica {mem_crit}%",
                                         "source_type": f"vendor_{metric_key}_high"})
            elif v >= mem_warn:
                alerts_to_create.append({"severity": "high", "title": f"RAM {int(v)}%: {device_name}",
                                         "message": f"{device_name} ({device_ip}) RAM {v}% — warning {mem_warn}%",
                                         "source_type": f"vendor_{metric_key}_high"})

        # --- Fan + power supply state
        #   HPE Comware (HH3C-LswDEVM): stesso normalizzatore del motore hardware_alerts
        #   (deactive(2) = guasto SOLO se quell'indice era stato visto attivo, altrimenti
        #   "non presente" → nessun alert per slot PSU2/RPS vuoti).
        try:
            from hardware_alerts import normalize_fan_psu_states, load_active_seen, _active_idx_key
            for metric_key, label, kind in (("h3cFanState", "Fan", "fan"), ("h3cPowerState", "Power Supply", "psu")):
                states = vendor_metrics.get(metric_key)
                if not isinstance(states, dict):
                    continue
                seen = await load_active_seen(db, client_id, device_ip, kind)
                norm = normalize_fan_psu_states("hpe_comware", states, active_seen=seen)
                now_active = {i for i, s in norm.items() if s["state"] == "ok"}
                if now_active - seen:
                    await db.hardware_alert_state.update_one(
                        {"dedup_key": _active_idx_key(client_id, device_ip, kind)},
                        {"$addToSet": {"idx": {"$each": sorted(now_active - seen)}}}, upsert=True)
                for idx, s in norm.items():
                    if s["state"] == "fault":
                        alerts_to_create.append({
                            "severity": "high",
                            "title": f"{label} {idx} FAULT: {device_name}",
                            "message": f"{label} {idx} su {device_name} ({device_ip}) in stato fault (code {s['code']})",
                            "source_type": f"vendor_{metric_key}_fault",
                        })
        except Exception as _e:  # noqa: BLE001
            logger.debug("comware fan/psu eval failed ip=%s err=%s", device_ip, _e)
        #   HP ProCurve: convenzione 1/2=ok, 3+=fault
        for metric_key, label, fault_codes in [
            ("psuStatus", "Power Supply", {3, 4, 5, 6}),  # HP ProCurve
            ("fanStatus", "Fan", {3, 4, 5, 6}),           # HP ProCurve
            ("tempSensor", "Temp Sensor", {3, 4, 5, 6}),  # HP ProCurve
        ]:
            states = vendor_metrics.get(metric_key)
            if isinstance(states, dict):
                for idx, st in states.items():
                    try:
                        sc = int(st)
                        if sc in fault_codes:
                            alerts_to_create.append({
                                "severity": "high",
                                "title": f"{label} {idx} FAULT: {device_name}",
                                "message": f"{label} {idx} su {device_name} ({device_ip}) in stato fault (code {sc})",
                                "source_type": f"vendor_{metric_key}_fault",
                            })
                    except (ValueError, TypeError):
                        pass

        # --- MikroTik: PSU + temperature
        psu1 = vendor_metrics.get("mtxrHlPsu1Status")
        psu2 = vendor_metrics.get("mtxrHlPsu2Status")
        for psu_val, psu_name in [(psu1, "PSU1"), (psu2, "PSU2")]:
            if psu_val is not None:
                try:
                    if int(psu_val) == 0:  # MikroTik: 1=ok, 0=fault
                        alerts_to_create.append({
                            "severity": "high",
                            "title": f"{psu_name} FAULT: {device_name}",
                            "message": f"MikroTik {device_name} ({device_ip}) {psu_name} guasto",
                            "source_type": f"vendor_mikrotik_{psu_name.lower()}_fault",
                        })
                except (ValueError, TypeError):
                    pass

        mikro_temp = vendor_metrics.get("mtxrHlTemperature")
        if mikro_temp is not None:
            try:
                # MikroTik reports temperature in °C * 10 (decicelsius)
                t = float(mikro_temp) / 10 if float(mikro_temp) > 200 else float(mikro_temp)
                if t >= temp_crit:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"MikroTik temp critica ({int(t)}°C): {device_name}",
                        "message": f"MikroTik {device_name} ({device_ip}) temp {t}°C — soglia {temp_crit}°C",
                        "source_type": "vendor_mikrotik_temp",
                    })
            except (ValueError, TypeError):
                pass

        # --- Cisco IOS: temperature status (1=normal, 2=warning, 3=critical, 4=shutdown)
        cisco_temps = vendor_metrics.get("ciscoEnvMonTemperatureStatusValue")
        if isinstance(cisco_temps, dict):
            for idx, tstate in cisco_temps.items():
                try:
                    s = int(tstate)
                    if s >= 3:
                        alerts_to_create.append({
                            "severity": "critical" if s >= 4 else "high",
                            "title": f"Cisco temp sensor {idx} {'SHUTDOWN' if s>=4 else 'CRITICAL'}: {device_name}",
                            "message": f"Cisco {device_name} ({device_ip}) sensor {idx} stato {s} (1=normal, 3=critical, 4=shutdown)",
                            "source_type": "vendor_cisco_temp",
                        })
                except (ValueError, TypeError):
                    pass

        # --- Cisco CPU 5min
        cpu5 = vendor_metrics.get("cpmCPUTotal5min")
        if isinstance(cpu5, dict):
            vals = [float(v) for v in cpu5.values() if isinstance(v, (int, float))]
            if vals: cpu5 = max(vals)
        if cpu5 is not None:
            try:
                v = float(cpu5)
                if v >= cpu_crit:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"Cisco CPU 5min {int(v)}%: {device_name}",
                        "message": f"Cisco {device_name} ({device_ip}) CPU 5min avg {v}% — soglia {cpu_crit}%",
                        "source_type": "vendor_cisco_cpu",
                    })
            except (ValueError, TypeError):
                pass

        # --- QNAP SMART status (GOOD / WARNING / ERROR)
        smart_map = vendor_metrics.get("hddSMART")
        if isinstance(smart_map, dict):
            for idx, smart in smart_map.items():
                sv = str(smart).upper().strip()
                if sv == "ERROR":
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"Disco {idx} SMART ERROR: {device_name}",
                        "message": f"QNAP {device_name} ({device_ip}) disco {idx} SMART ERROR — sostituire.",
                        "source_type": "vendor_qnap_smart",
                    })
                elif sv == "WARNING":
                    alerts_to_create.append({
                        "severity": "high",
                        "title": f"Disco {idx} SMART WARNING: {device_name}",
                        "message": f"QNAP {device_name} ({device_ip}) disco {idx} SMART WARNING — programmare sostituzione.",
                        "source_type": "vendor_qnap_smart",
                    })

        # --- Zyxel: già parziale (OID_zyxelCpuCurrent) nel polling Poll-Device
        zyxel_cpu = vendor_metrics.get("zyxelCpu5min") or vendor_metrics.get("zyxelCpuCurrent")
        if zyxel_cpu is not None:
            try:
                v = float(zyxel_cpu)
                if v >= cpu_crit:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"Zyxel CPU {int(v)}%: {device_name}",
                        "message": f"Zyxel {device_name} ({device_ip}) CPU {v}% — soglia {cpu_crit}%",
                        "source_type": "vendor_zyxel_cpu",
                    })
            except (ValueError, TypeError):
                pass

        zyxel_ram = vendor_metrics.get("zyxelRamUsage")
        if zyxel_ram is not None:
            try:
                v = float(zyxel_ram)
                if v >= mem_crit:
                    alerts_to_create.append({
                        "severity": "critical",
                        "title": f"Zyxel RAM {int(v)}%: {device_name}",
                        "message": f"Zyxel {device_name} ({device_ip}) RAM {v}% — soglia {mem_crit}%",
                        "source_type": "vendor_zyxel_ram",
                    })
            except (ValueError, TypeError):
                pass


    # --- Device identity change detection (sysDescr / sysName / MACs)
    # If the sysDescr or sysName of a known IP changes significantly, it may mean
    # the device was replaced, is a rogue device (ARP spoofing) or swapped hardware.
    if prev_status and prev_status.get("reachable") and reachable:
        prev_descr = (prev_status.get("sys_descr") or "").strip()
        curr_descr = (dev.get("sys_descr") or "").strip()
        prev_name = (prev_status.get("sys_name") or "").strip()
        curr_name = (dev.get("sys_name") or "").strip()

        # Alert only if both old and new values are non-empty (first population is ignored)
        if prev_descr and curr_descr and prev_descr != curr_descr:
            alerts_to_create.append({
                "severity": "critical",
                "title": f"Identità dispositivo CAMBIATA: {device_name}",
                "message": f"L'IP {device_ip} risponde con un sysDescr diverso. Prima: '{prev_descr[:100]}'. Ora: '{curr_descr[:100]}'. Possibile sostituzione HW, rogue device o ARP spoofing.",
                "source_type": "security_identity_change",
            })
        elif prev_name and curr_name and prev_name != curr_name:
            alerts_to_create.append({
                "severity": "high",
                "title": f"Hostname SNMP cambiato: {device_name}",
                "message": f"L'IP {device_ip} ha cambiato sysName da '{prev_name}' a '{curr_name}'.",
                "source_type": "security_identity_change",
            })

        # MAC address fingerprint check (from device_macs if provided)
        prev_macs = set(m.upper() for m in (prev_status.get("device_macs") or []) if m)
        curr_macs = set(m.upper() for m in (dev.get("device_macs") or []) if m)
        if prev_macs and curr_macs and not prev_macs.intersection(curr_macs):
            alerts_to_create.append({
                "severity": "critical",
                "title": f"MAC address cambiato: {device_name}",
                "message": f"Tutti i MAC address su {device_ip} sono cambiati. Prima: {', '.join(sorted(prev_macs))[:120]}. Ora: {', '.join(sorted(curr_macs))[:120]}. Possibile sostituzione dispositivo o spoofing.",
                "source_type": "security_mac_change",
            })

    # Insert alerts (dedup by title + device + status=active)
    # AUTO-RIENTRO: chiudi gli alert soglia/vendor di questo device la cui condizione
    # non è più presente in questo poll (dati freschi) → mai alert "vecchi" su TV/Panoramica.
    try:
        current_titles = {a["title"] for a in alerts_to_create}
        stale = [] if not reachable else await db.alerts.find(
            {"client_id": client_id, "device_ip": device_ip, "status": "active",
             "source_type": {"$regex": "^(threshold_|vendor_)"}},
            {"_id": 0, "id": 1, "title": 1, "telegram_notified": 1},
        ).to_list(200)
        for act in stale:
            if act.get("title") in current_titles:
                continue
            await db.alerts.update_one(
                {"id": act["id"]},
                {"$set": {"status": "resolved", "resolved_at": now_iso, "resolution_reason": "recovered",
                          "resolution_note": "Rientrato: condizione non più presente al poll"}})
            if act.get("telegram_notified"):
                try:
                    from alert_engine import notify_recovery_telegram
                    await notify_recovery_telegram(db, act)
                except Exception:  # noqa: BLE001
                    pass
    except Exception as _e:  # noqa: BLE001
        logger.debug("auto-rientro soglie failed ip=%s err=%s", device_ip, _e)

    for a in alerts_to_create:
        existing = await db.alerts.find_one({
            "client_id": client_id,
            "device_ip": device_ip,
            "title": a["title"],
            "status": "active",
        })
        if existing:
            from alert_filter import touch_alert
            await touch_alert(db, {"id": existing["id"]})
            continue
        _conn_alert = {
            "id": str(uuid.uuid4()),
            "client_id": client_id,
            "device_ip": device_ip,
            "device_name": device_name,
            "device_type": device_type,
            "severity": a["severity"],
            "source_type": a["source_type"],
            "title": a["title"],
            "message": a["message"],
            "status": "active",
            "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None,
            "created_at": now_iso,
        }
        await insert_alert_if_emit(db, _conn_alert)
        try:
            import webpush as _wp
            await _wp.notify_new_alert(db, _conn_alert)
        except Exception:
            pass


@router.post("/connector/device-report")
async def connector_device_report(request: Request):
    client_data = await verify_connector_request(request)
    body = await request.json()
    check_nosql_injection(body)
    client_id = client_data["id"]
    hostname = sanitize_string(body.get("hostname", "unknown"), 256)
    devices = body.get("devices", [])
    now_iso = datetime.now(timezone.utc).isoformat()

    # v4.15.x ZOMBIE V3 PROTECTION: se per questo cliente esiste un agent
    # v4 master LIVE (heartbeat negli ultimi 3 min), allora il Connector v3
    # PowerShell e' obsoleto e NON deve piu' scrivere su device_poll_status.
    # Restituisco 200 OK + warning log, cosi' lo script v3 non spamma
    # errori ma il sysadmin vede chiaramente che c'e' un v3 fantasma da
    # disinstallare.
    try:
        three_min_ago_iso = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        v4_master = await db.managed_agents.find_one(
            {"client_id": client_id, "role": "master",
             "$or": [
                 {"last_heartbeat_at": {"$gte": three_min_ago_iso}},
                 {"last_seen_at": {"$gte": three_min_ago_iso}},
             ]},
            {"_id": 0, "hostname": 1, "agent_id": 1},
        )
    except Exception:
        v4_master = None

    if v4_master:
        logger.warning(
            "[v3 zombie] device-report da hostname=%s ignorato: client_id=%s ha gia' agent v4 LIVE "
            "(hostname=%s). DISINSTALLA il vecchio Connector v3 PowerShell su %s.",
            hostname, client_id, v4_master.get("hostname"), hostname,
        )
        return {
            "status": "deprecated",
            "message": (
                f"Connector v3 ignorato: il cliente ha gia' un agent v4 LIVE "
                f"({v4_master.get('hostname')}). Disinstalla il v3 da {hostname}."
            ),
            "active_v4_agent": v4_master.get("hostname"),
            "devices_processed": 0,
        }

    for dev in devices:
        # Skip devices that were deleted by the user
        is_deleted = await db.deleted_devices.find_one({
            "client_id": client_id, "device_ip": dev["device_ip"]
        })
        if is_deleted:
            continue

        # v3.8.24 ANTI-FLAP: se il Master polla un device che e' stato scoperto
        # dallo Scanner (source=connector-scanner), il Master tipicamente NON
        # puo' raggiungere il device (e' in altra VLAN). Le sue scritture con
        # reachable=false sono FALSI NEGATIVI che invalidano l'override
        # scanner_seen_recent_ips e fanno oscillare il device tra online/offline
        # in UI ogni 5-10 minuti. Skippa solo se il poll e' fallito; se invece
        # il Master ci e' riuscito (reachable=true) lo accettiamo perche' e' un
        # segnale piu' affidabile della telemetria Scanner.
        if not dev.get("reachable"):
            md = await db.managed_devices.find_one(
                {"client_id": client_id, "ip": dev["device_ip"]},
                {"_id": 0, "source": 1},
            )
            if md and md.get("source") == "connector-scanner":
                logger.debug(
                    f"[anti-flap] Skip device-report del Master per {dev['device_ip']} "
                    "(source=connector-scanner, reachable=false). Master in altra VLAN."
                )
                continue

        # Load prev status BEFORE update to detect state changes
        prev_status = await db.device_poll_status.find_one(
            {"client_id": client_id, "device_ip": dev["device_ip"]}, {"_id": 0}
        )

        # v2026-02-14: se l'admin ha rinominato manualmente il device (name_locked
        # / name_user_locked = True), NON sovrascrivere il `device_name` salvato
        # con quello che il connector ha pollato. Altrimenti il display name si
        # resetterebbe dopo ogni heartbeat del connector.
        md_lock = await db.managed_devices.find_one(
            {"client_id": client_id, "ip": dev["device_ip"]},
            {"_id": 0, "name": 1, "name_locked": 1, "name_user_locked": 1},
        )
        if md_lock and (md_lock.get("name_locked") or md_lock.get("name_user_locked")):
            locked_name = (md_lock.get("name") or "").strip()
            if locked_name:
                dev = dict(dev)  # copy per non mutare l'input
                dev["device_name"] = locked_name

        doc = {
            "client_id": client_id, "connector_hostname": hostname,
            "device_ip": dev["device_ip"], "device_name": dev["device_name"],
            "reachable": dev["reachable"],
            "ports": dev.get("ports", []), "sys_descr": dev.get("sys_descr", ""),
            "sys_name": dev.get("sys_name", ""),
            "sys_object_id": dev.get("sys_object_id", ""),
            "sys_uptime": dev.get("sys_uptime", ""),
            "device_macs": dev.get("device_macs", []),
            "http_status": dev.get("http_status", None),
            "ping_ms": dev.get("ping_ms", None),
            "cpu_usage": dev.get("cpu_usage", None),
            "memory_usage": dev.get("memory_usage", None),
            "temperature": dev.get("temperature", None),
            "device_class": dev.get("device_class", "generic"),
            "monitor_type": dev.get("monitor_type"),  # v3.6.18: persist SNMP config in poll_status
            "snmp_version": dev.get("snmp_version"),
            "snmp_community": dev.get("snmp_community") or dev.get("community"),
            "community": dev.get("community") or dev.get("snmp_community"),
            "hardware": dev.get("hardware", None),
            "firewall": dev.get("firewall", None),
            "redfish": dev.get("redfish", None),
            "ping_stats": dev.get("ping_stats", None),
            "open_ports": dev.get("open_ports", None),
            "http_details": dev.get("http_details", None),
            "vendor_metrics": dev.get("vendor_metrics", None),
            "entity_mib": dev.get("entity_mib", None),
            "primary_mac": dev.get("primary_mac", None),
            "if_aliases": dev.get("if_aliases", None),
            "arp_entries_count": len(dev.get("arp_table") or []) if dev.get("arp_table") else 0,
            "last_poll": dev.get("poll_timestamp", now_iso),
            "updated_at": now_iso
        }
        # Ingest ARP table into arp_cache collection for cross-device MAC lookup
        arp_table = dev.get("arp_table") or []
        if isinstance(arp_table, list) and arp_table:
            try:
                now_dt = datetime.now(timezone.utc)
                for entry in arp_table:
                    ip_e = (entry.get("ip") or "").strip() if isinstance(entry, dict) else ""
                    mac_e = (entry.get("mac") or "").strip().upper() if isinstance(entry, dict) else ""
                    if not ip_e or not mac_e:
                        continue
                    await db.arp_cache.update_one(
                        {"client_id": client_id, "ip": ip_e},
                        {"$set": {
                            "client_id": client_id,
                            "ip": ip_e,
                            "mac": mac_e,
                            "source_device_ip": dev.get("device_ip"),
                            "last_seen": now_dt,
                        }},
                        upsert=True,
                    )
            except Exception as e:
                logger.debug(f"ARP cache upsert failed for {dev.get('device_ip')}: {e}")
        # Track offline duration for debouncing offline alerts
        if not dev.get("reachable", True):
            # Only set unreachable_since the first time it goes down
            if prev_status and prev_status.get("reachable") and not prev_status.get("unreachable_since"):
                doc["unreachable_since"] = now_iso
            elif prev_status and prev_status.get("unreachable_since"):
                doc["unreachable_since"] = prev_status["unreachable_since"]
            else:
                doc["unreachable_since"] = now_iso
            # v3.8.32 ANTI-FLAP: tracciamo i fail consecutivi per il debounce status.
            # Un singolo poll fallito (UDP packet loss, timeout transitorio) NON deve
            # piu' far oscillare il device tra online/offline in UI: il calcolo dello
            # status in /api/devices applica una soglia minima di consecutive_failures
            # e una grace window basata su last_reachable_at.
            doc["consecutive_failures"] = (prev_status.get("consecutive_failures", 0) if prev_status else 0) + 1
            # carry forward last_reachable_at (ultimo successo)
            if prev_status and prev_status.get("last_reachable_at"):
                doc["last_reachable_at"] = prev_status["last_reachable_at"]
        else:
            doc["unreachable_since"] = None
            # v3.8.32: reset del counter al primo successo
            doc["consecutive_failures"] = 0
            doc["last_reachable_at"] = now_iso

        # Eventi IML/SEL raccolti dal connector on-prem → cache separata (non in poll_status)
        _rf = doc.get("redfish")
        if isinstance(_rf, dict) and isinstance(_rf.get("iml_events"), list):
            try:
                from .server_intelligence import normalize_redfish_log_entry, store_ilo_events_cache
                _evs = [normalize_redfish_log_entry(m) for m in _rf.pop("iml_events") if isinstance(m, dict)]
                _evs.sort(key=lambda e: (e.get("created") or ""), reverse=True)
                await store_ilo_events_cache(client_id, dev["device_ip"], _evs, _rf.pop("iml_log_path", None), "connector")
            except Exception as _e:  # noqa: BLE001
                logger.warning(f"ilo_events cache da connector fallita per {dev['device_ip']}: {_e}")

        await db.device_poll_status.update_one(
            {"client_id": client_id, "device_ip": dev["device_ip"]},
            {"$set": doc}, upsert=True
        )

        # Auto-detect Web UI from open_ports scan
        # Il connector fa TCP probe + HTTP GET: se trova una porta che risponde con
        # un title/server header valido, la salviamo come "porta osservata".
        # Priorità scelta: HTTPS > HTTP, preferenza porte management note,
        # confidence = (risposta HTTP 2xx/3xx + title non vuoto).
        try:
            await _auto_detect_web_ui(client_id, dev)
        except Exception as e:
            logger.warning(f"Auto-detect web UI failed for {dev.get('device_ip')}: {e}")

        # Auto-classify new devices via Device Profile fingerprinting (non-blocking)
        # Retry policy:
        #   1. prev_status None (primo ingest)                 → match
        #   2. sys_descr cambiato                              → match
        #   3. profile_key mancante E abbiamo identificatori   → retry
        # Il caso 3 copre i device storici che erano stati ingestati prima
        # che lo SNMP funzionasse correttamente (sysObjectID/sysDescr vuoti):
        # ora che il connector raccoglie i metadati veri, riaggancia il profilo
        # automaticamente al prossimo heartbeat senza richiedere intervento manuale.
        try:
            is_new = prev_status is None
            descr_changed = prev_status and (prev_status.get("sys_descr") or "") != (dev.get("sys_descr") or "")
            already_matched = bool((prev_status or {}).get("profile_key"))
            already_matched_manual = bool(
                (prev_status or {}).get("profile_key")
                and not (prev_status or {}).get("profile_auto_matched", False)
            )
            cur_soid = dev.get("sys_object_id") or dev.get("sysObjectID")
            cur_descr = dev.get("sys_descr")
            has_identifier = bool(cur_soid) or bool(cur_descr)
            # Ri-analizza se manca il profilo e abbiamo almeno un identificatore.
            # NON sovrascriviamo un profilo impostato MANUALMENTE dall'utente.
            missing_profile_retry = (
                has_identifier and not already_matched and not already_matched_manual
            )
            if is_new or descr_changed or missing_profile_retry:
                from device_profiles import fingerprint as _fp
                matched = _fp(cur_soid, cur_descr)
                if matched:
                    snmp = matched.get("snmp") or {}
                    wc = matched.get("web_console") or {}
                    await db.device_poll_status.update_one(
                        {"client_id": client_id, "device_ip": dev["device_ip"]},
                        {"$set": {
                            "profile_key": matched["key"],
                            "vendor": matched["vendor"],
                            "family": matched["family"],
                            "profile_auto_matched": True,
                            "profile_matched_at": now_iso,
                        }}
                    )
                    # Also patch managed_devices if it exists and doesn't have an explicit profile
                    existing_md = await db.managed_devices.find_one(
                        {"ip": dev["device_ip"], "client_id": client_id},
                        {"_id": 0, "profile_key": 1}
                    )
                    if existing_md and not existing_md.get("profile_key"):
                        await db.managed_devices.update_one(
                            {"ip": dev["device_ip"], "client_id": client_id},
                            {"$set": {
                                "profile_key": matched["key"],
                                "vendor": matched["vendor"],
                                "device_type": matched["family"],
                                "snmp_port": snmp.get("port", 161),
                                "snmp_version": snmp.get("version"),
                                "web_console_port": wc.get("port"),
                                "web_console_scheme": wc.get("scheme"),
                            }}
                        )
                    reason = "new" if is_new else ("descr-changed" if descr_changed else "missing-profile-retry")
                    logger.info(f"Auto-classified {dev['device_ip']} → {matched['key']} ({matched['vendor']}) [{reason}]")
        except Exception as e:
            logger.warning(f"Profile auto-classify failed for {dev.get('device_ip')}: {e}")

        # Fallback classifier (regex hostname/sysDescr + Printer-MIB sysObjectID).
        # Si attiva solo se il fingerprint vendor-specifico sopra NON ha matchato e
        # il device ha device_type generico (network/server/iLO sbagliato/none).
        # Indispensabile per stampanti senza profilo SNMP dedicato (es. HP OfficeJet,
        # Brother MFC, Sharp MX) che altrimenti finiscono sotto "Server / iLO".
        try:
            is_new = prev_status is None
            descr_changed = prev_status and (prev_status.get("sys_descr") or "") != (dev.get("sys_descr") or "")
            if is_new or descr_changed:
                existing_md = await db.managed_devices.find_one(
                    {"ip": dev["device_ip"], "client_id": client_id},
                    {"_id": 0, "device_type": 1, "profile_key": 1, "name": 1, "model": 1},
                )
                cur_type = (existing_md or {}).get("device_type") or ""
                # Riclassifica solo se: nessun profilo applicato E type generico/sbagliato
                generic_types = {"", "network", "generic", "server", "ilo", "unknown"}
                if existing_md and not existing_md.get("profile_key") and cur_type.lower() in generic_types:
                    new_type = classify_device_type(
                        sys_descr=dev.get("sys_descr"),
                        sys_object_id=dev.get("sys_object_id") or dev.get("sysObjectID"),
                        hostname=existing_md.get("name") or dev.get("name"),
                        model=existing_md.get("model") or dev.get("model"),
                    )
                    if new_type and new_type != cur_type:
                        await db.managed_devices.update_one(
                            {"ip": dev["device_ip"], "client_id": client_id},
                            {"$set": {
                                "device_type": new_type,
                                "device_type_auto_classified_at": now_iso,
                            }},
                        )
                        logger.info(f"Reclassified {dev['device_ip']}: '{cur_type}' → '{new_type}' (regex)")
        except Exception as e:
            logger.warning(f"Regex auto-classify failed for {dev.get('device_ip')}: {e}")

        # Auto-promote managed_devices.monitor_type based on REAL poll evidence.
        # Motivazione: alla prima creazione via auto-detect Web UI il connector
        # scrive monitor_type="http" hardcoded (line ~353). Poi pollando scopre
        # che SNMP risponde (sys_descr valido, ENTITY-MIB letto, vendor_metrics
        # popolati, oppure il connector stesso invia monitor_type="snmp+http"/"snmp").
        # La tabella Dispositivi legge da managed_devices, quindi continuava a
        # mostrare "HTTP" anche se in realtà il device era pollato via SNMP+HTTP.
        # Promuovo ad "snmp+http" quando c'è evidenza forte, mai demoto.
        try:
            has_snmp_evidence = bool(
                dev.get("sys_descr") or
                dev.get("entity_mib") or
                (dev.get("vendor_metrics") and isinstance(dev.get("vendor_metrics"), dict) and len(dev["vendor_metrics"]) > 0) or
                (dev.get("cpu_usage") is not None) or
                (dev.get("memory_usage") is not None)
            )
            reported_mt = (dev.get("monitor_type") or "").lower()
            # Determina il tipo effettivo in base a evidenze e stato reported dal connector
            has_http_evidence = bool(
                (dev.get("http_status") and dev.get("http_status") < 400) or
                dev.get("http_details") or
                reported_mt in ("http", "snmp+http")
            )
            if has_snmp_evidence and has_http_evidence:
                target_mt = "snmp+http"
            elif has_snmp_evidence:
                target_mt = "snmp"
            elif has_http_evidence:
                target_mt = "http"
            else:
                target_mt = None   # non tocco se non ho evidenza

            if target_mt:
                md = await db.managed_devices.find_one(
                    {"ip": dev["device_ip"], "client_id": client_id},
                    {"_id": 0, "monitor_type": 1, "monitor_type_user_locked": 1},
                )
                if md and not md.get("monitor_type_user_locked"):
                    current_mt = (md.get("monitor_type") or "").lower()
                    # Regola non-regressione: snmp+http > snmp|http > ping
                    rank = {"": 0, "ping": 1, "http": 2, "snmp": 2, "snmp+http": 3}
                    if rank.get(target_mt, 0) > rank.get(current_mt, 0):
                        await db.managed_devices.update_one(
                            {"ip": dev["device_ip"], "client_id": client_id},
                            {"$set": {
                                "monitor_type": target_mt,
                                "monitor_type_auto_promoted": True,
                                "monitor_type_updated_at": now_iso,
                            }},
                        )
                        logger.info(
                            f"[MONITOR-TYPE-PROMOTE] {dev['device_ip']} {current_mt or '(none)'} → {target_mt} "
                            f"(snmp_evidence={has_snmp_evidence}, http_evidence={has_http_evidence})"
                        )
        except Exception as e:
            logger.warning(f"Monitor-type auto-promote failed for {dev.get('device_ip')}: {e}")

        # Auto-promote del NOME device se ancora il default 'Auto-{ip}' / 'Manuale-{ip}'.
        # Quando il connector restituisce un sys_name SNMP valido, lo usiamo per
        # rimpiazzare il placeholder dell'auto-discovery. Rispetta i nomi modificati
        # manualmente dall'utente (flag name_user_locked) e non sovrascrive nomi
        # gia' significativi diversi dal pattern default.
        try:
            sys_name_val = (dev.get("sys_name") or "").strip()
            # Valido se: lunghezza ragionevole, non vuoto, non e' un IP nudo,
            # non e' un MAC. Limita a 80 char per sicurezza.
            if sys_name_val and 2 <= len(sys_name_val) <= 80:
                d_ip = dev["device_ip"]
                default_patterns = {
                    f"Auto-{d_ip}", f"Manuale-{d_ip}", d_ip, "",
                }
                # 1) Aggiorna db.devices (collezione manuale, FONTE: Manuale)
                manual_dev = await db.devices.find_one(
                    {"client_id": client_id, "ip_address": d_ip},
                    {"_id": 0, "name": 1, "name_user_locked": 1},
                )
                if manual_dev and not manual_dev.get("name_user_locked"):
                    cur_name = (manual_dev.get("name") or "").strip()
                    if cur_name in default_patterns and sys_name_val != cur_name:
                        await db.devices.update_one(
                            {"client_id": client_id, "ip_address": d_ip},
                            {"$set": {
                                "name": sys_name_val,
                                "name_auto_promoted": True,
                                "name_updated_at": now_iso,
                            }},
                        )
                        logger.info(
                            f"[NAME-PROMOTE devices] {d_ip} '{cur_name}' -> '{sys_name_val}'"
                        )
                # 2) Aggiorna managed_devices (collezione del connector, FONTE: CONNECTOR)
                md_dev = await db.managed_devices.find_one(
                    {"client_id": client_id, "ip": d_ip},
                    {"_id": 0, "device_name": 1, "name": 1, "name_locked": 1, "name_user_locked": 1},
                )
                if md_dev and not (md_dev.get("name_user_locked") or md_dev.get("name_locked")):
                    cur_name = (md_dev.get("device_name") or md_dev.get("name") or "").strip()
                    if cur_name in default_patterns and sys_name_val != cur_name:
                        await db.managed_devices.update_one(
                            {"client_id": client_id, "ip": d_ip},
                            {"$set": {
                                "device_name": sys_name_val,
                                "name": sys_name_val,
                                "name_auto_promoted": True,
                                "name_updated_at": now_iso,
                            }},
                        )
                        logger.info(
                            f"[NAME-PROMOTE managed_devices] {d_ip} '{cur_name}' -> '{sys_name_val}'"
                        )
        except Exception as e:
            logger.warning(f"Name auto-promote failed for {dev.get('device_ip')}: {e}")

        # Generate alerts based on state transitions + thresholds
        try:
            await _check_device_thresholds(client_id, dev, prev_status)
        except Exception as e:
            logger.warning(f"Errore check soglie {dev.get('device_ip')}: {e}")

        # Time-series recording (metric_history, 30gg TTL)
        try:
            from routes.metric_history import record_metrics
            await record_metrics(client_id, dev["device_ip"], dev)
        except Exception as e:
            logger.debug(f"record_metrics skip {dev.get('device_ip')}: {e}")

        if dev.get("cpu_usage") is not None or dev.get("temperature") is not None or dev.get("firewall") or dev.get("ping_stats"):
            metric_doc = {
                "client_id": client_id, "device_ip": dev["device_ip"], "timestamp": now_iso,
                "cpu_usage": dev.get("cpu_usage"), "memory_usage": dev.get("memory_usage"),
                "temperature": dev.get("temperature"),
                "active_sessions": dev.get("firewall", {}).get("active_sessions") if dev.get("firewall") else None,
                "vpn_throughput": dev.get("firewall", {}).get("vpn_throughput") if dev.get("firewall") else None,
                "ping_avg": dev.get("ping_stats", {}).get("avg") if dev.get("ping_stats") else dev.get("ping_ms"),
                "ping_jitter": dev.get("ping_stats", {}).get("jitter") if dev.get("ping_stats") else None,
                "packet_loss": dev.get("ping_stats", {}).get("packet_loss") if dev.get("ping_stats") else None,
            }
            await db.device_metrics_history.insert_one(metric_doc)
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            await db.device_metrics_history.delete_many({
                "client_id": client_id, "device_ip": dev["device_ip"], "timestamp": {"$lt": cutoff}
            })
    return {"status": "ok", "devices_updated": len(devices)}


@router.get("/connector/device-poll-status")
async def get_device_poll_status(current_user: dict = Depends(get_current_user)):
    statuses = await db.device_poll_status.find({}, {"_id": 0}).to_list(500)
    return statuses


@router.get("/connector/device-metrics/{device_ip}")
async def get_device_metrics_history(device_ip: str, current_user: dict = Depends(get_current_user)):
    metrics = await db.device_metrics_history.find(
        {"device_ip": device_ip},
        {"_id": 0, "timestamp": 1, "cpu_usage": 1, "memory_usage": 1, "temperature": 1, "active_sessions": 1, "vpn_throughput": 1, "ping_avg": 1, "ping_jitter": 1, "packet_loss": 1}
    ).sort("timestamp", 1).to_list(500)
    return metrics


@router.delete("/connector/device-poll-status/{device_ip}")
async def delete_device_poll_status(device_ip: str, current_user: dict = Depends(get_current_user)):
    # Get client_id before deleting
    poll_doc = await db.device_poll_status.find_one({"device_ip": device_ip})
    client_id = poll_doc.get("client_id") if poll_doc else None

    # Remove from ALL collections
    await db.device_poll_status.delete_many({"device_ip": device_ip})
    await db.managed_devices.delete_many({"ip": device_ip})
    await db.discovered_endpoints.delete_many({"ip": device_ip})
    await db.metrics_history.delete_many({"device_ip": device_ip})
    await db.device_metrics_history.delete_many({"device_ip": device_ip})
    await db.port_monitors.delete_many({"device_ip": device_ip})
    await db.lldp_neighbors.delete_many({"local_device_ip": device_ip})
    await db.mac_connections.delete_many({"switch_ip": device_ip})
    await db.port_speeds.delete_many({"device_ip": device_ip})

    # Mark as deleted so the connector won't re-sync it
    if client_id:
        await db.deleted_devices.update_one(
            {"client_id": client_id, "device_ip": device_ip},
            {"$set": {
                "client_id": client_id,
                "device_ip": device_ip,
                "deleted_at": datetime.now(timezone.utc).isoformat(),
                "deleted_by": current_user.get("email", "admin"),
            }},
            upsert=True,
        )

    logger.info(f"Device {device_ip} completely removed from all collections")
    return {"status": "ok"}


@router.put("/connector/device-poll-status/{device_ip}/monitor-type")
async def update_device_monitor_type(device_ip: str, request: Request, current_user: dict = Depends(get_current_user)):
    body = await request.json()
    monitor_type = body.get("monitor_type", "snmp")
    http_port = body.get("http_port", 80)
    await db.managed_devices.update_many(
        {"ip": device_ip},
        {"$set": {"monitor_type": monitor_type, "http_port": http_port, "community": "" if monitor_type != "snmp" else "public"}}
    )
    await db.device_poll_status.update_many({"device_ip": device_ip}, {"$set": {"monitor_type": monitor_type}})
    return {"status": "ok"}


@router.get("/connector/{client_id}/managed-devices")
async def get_managed_devices(client_id: str, request: Request):
    try:
        client_data = await verify_connector_request(request)
    except Exception:
        client_data = None
        if not client_data:
            raise HTTPException(status_code=401, detail="Invalid API key")
        client_id = client_data["id"]
    devices = await db.managed_devices.find({"client_id": client_id}, {"_id": 0}).to_list(200)

    # Filter out devices that were deleted from the web NOC
    deleted = await db.deleted_devices.find(
        {"client_id": client_id}, {"device_ip": 1, "_id": 0}
    ).to_list(500)
    deleted_ips = {d["device_ip"] for d in deleted}
    devices = [d for d in devices if d.get("ip") not in deleted_ips]

    return devices


@router.post("/connector/{client_id}/managed-devices")
async def add_managed_device(client_id: str, device: ManagedDevice, current_user: dict = Depends(get_current_user)):
    from mac_follow import norm_mac, resolve_ip_from_discovery
    ip = (device.ip or "").strip() or None
    mac = norm_mac(device.mac) if device.mac else ""
    if device.mac and not mac:
        raise HTTPException(status_code=422, detail="MAC non valido: usa il formato AA:BB:CC:DD:EE:FF")
    if not ip and not mac:
        raise HTTPException(status_code=422, detail="Inserisci l'IP oppure il MAC del dispositivo")
    if mac:
        dup = await db.managed_devices.find_one({"client_id": client_id, "$or": [{"mac": mac}, {"mac": mac.upper()}, {"mac_address": mac.upper()}]}, {"_id": 0, "ip": 1, "name": 1})
        if dup:
            raise HTTPException(status_code=409, detail=f"MAC {mac.upper()} gia' agganciato a {dup.get('name') or dup.get('ip')}")
        if not ip:
            ip = await resolve_ip_from_discovery(client_id, mac)
    if ip:
        existing = await db.managed_devices.find_one({"client_id": client_id, "ip": ip})
        if existing:
            raise HTTPException(status_code=409, detail=f"Dispositivo {ip} gia' presente per questo cliente")
    doc = {
        "id": str(uuid.uuid4()), "client_id": client_id,
        "ip": ip, "community": device.community,
        "name": device.name, "monitor_type": device.monitor_type,
        "device_type": device.device_type,
        "http_port": device.http_port,
        "snmp_version": device.snmp_version,
        "snmpv3_username": device.snmpv3_username,
        "snmpv3_auth_protocol": device.snmpv3_auth_protocol,
        "snmpv3_auth_password": device.snmpv3_auth_password,
        "snmpv3_priv_protocol": device.snmpv3_priv_protocol,
        "snmpv3_priv_password": device.snmpv3_priv_password,
        "snmpv3_security_level": device.snmpv3_security_level,
        "polling_interval": device.polling_interval,
        "notes": device.notes,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": current_user.get("name", "admin")
    }
    if mac:
        doc.update({"mac": mac, "follow_mac": True, "source": "manual", "ip_pending": ip is None})
        if ip:
            doc["ip_address"] = ip
    try:
        await db.managed_devices.insert_one(doc)
    except Exception as _e_ins:  # noqa: BLE001
        if "duplicate key" in str(_e_ins).lower():
            raise HTTPException(status_code=409, detail="Dispositivo gia' presente per questo cliente (IP o MAC duplicato)")
        raise
    # Remove from blacklist if it was previously deleted
    if ip:
        await db.deleted_devices.delete_many({"client_id": client_id, "device_ip": ip})
        try:
            from routes.agent_ws import push_config_to_client
            await push_config_to_client(client_id)
        except Exception:  # noqa: BLE001
            pass
    return {"status": "ok", "device": {k: v for k, v in doc.items() if k != "_id"},
            "ip_resolved_from_mac": bool(mac and ip and not (device.ip or "").strip()), "ip_pending": ip is None}


@router.post("/connector/{client_id}/cleanup-stale-devices")
async def cleanup_stale_devices(
    client_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Self-healing cleanup dei device rimossi dal connector.

    Logica self-healing:
      1. Il connector del cliente DEVE essere ONLINE (last_seen < 5 min) — altrimenti
         risposta di sicurezza "connector_offline" e nessuna delete, per evitare di
         cancellare tutto durante una manutenzione del connector.
      2. Ogni device attivo ha `last_seen` in managed_devices aggiornato ad ogni
         poll (tipicamente < 2 min). Se un device ha `last_seen` piu` vecchio di
         `stale_threshold_minutes` (default 30) → il connector non sta piu` facendo
         polling → e` stato rimosso dalla sua config.
      3. Device MANUALI (source != connector) sono PROTETTI.
      4. Device SILENZIATI (alerts_silenced=true) sono PROTETTI comunque — non
         vengono rimossi dal cleanup automatico, per rispettare l'intento utente.

    Body:
        {
            "stale_threshold_minutes": 30,   # default
            "dry_run": true                   # default - mostra preview, NON cancella
        }
    """
    body = await request.json() if request.headers.get("content-length") else {}
    check_nosql_injection(body or {})
    threshold_min = int((body or {}).get("stale_threshold_minutes") or 30)
    dry_run = bool((body or {}).get("dry_run", True))  # sicurezza: default dry-run

    # Verifica connector online
    connector = await db.connectors.find_one({"client_id": client_id}, {"_id": 0, "last_seen": 1, "hostname": 1})
    if not connector:
        raise HTTPException(status_code=404, detail="Connector non registrato per questo cliente")
    last_seen_raw = connector.get("last_seen")
    now = datetime.now(timezone.utc)
    connector_online = False
    seconds_since_hb = None
    if last_seen_raw:
        try:
            last_seen = datetime.fromisoformat(str(last_seen_raw).replace("Z", "+00:00"))
            seconds_since_hb = (now - last_seen).total_seconds()
            connector_online = seconds_since_hb < 300  # 5 min
        except Exception:
            pass
    if not connector_online:
        return {
            "ok": False,
            "reason": "connector_offline",
            "message": f"Connector del cliente offline (ultimo heartbeat {int(seconds_since_hb or 0)}s fa). Cleanup saltato per sicurezza.",
            "connector_hostname": connector.get("hostname"),
        }

    threshold_ts = now - timedelta(minutes=threshold_min)
    candidates = []  # {id, ip, name, last_seen, reason}

    async for d in db.managed_devices.find(
        {"client_id": client_id},
        {"_id": 0, "id": 1, "ip": 1, "name": 1, "last_seen": 1, "source": 1, "alerts_silenced": 1},
    ):
        if d.get("source") and d.get("source") != "connector":
            continue  # manuale, protetto
        if d.get("alerts_silenced"):
            continue  # silenziato, protetto
        last_s = d.get("last_seen")
        if not last_s:
            continue  # mai pollato, potrebbe essere appena aggiunto — skip
        try:
            last_dt = datetime.fromisoformat(str(last_s).replace("Z", "+00:00"))
        except Exception:
            continue
        if last_dt < threshold_ts:
            candidates.append({
                "id": d.get("id"),
                "ip": d.get("ip"),
                "name": d.get("name"),
                "last_seen": last_s,
                "stale_minutes": int((now - last_dt).total_seconds() / 60),
            })

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "connector_online": True,
            "threshold_minutes": threshold_min,
            "candidates_count": len(candidates),
            "candidates": candidates,
        }

    # Delete confermato
    removed_ips = []
    for c in candidates:
        ip = c["ip"]
        if not ip:
            continue
        await db.managed_devices.delete_many({"client_id": client_id, "ip": ip})
        await db.device_poll_status.delete_many({"client_id": client_id, "device_ip": ip})
        try:
            await db.alerts.update_many(
                {"client_id": client_id, "device_ip": ip, "status": {"$ne": "resolved"}},
                {"$set": {"status": "resolved", "resolved_at": now.isoformat(),
                           "resolved_by_system": True,
                           "resolution_note": f"Device stale {c['stale_minutes']}min - rimosso da cleanup"}}
            )
        except Exception:
            pass
        removed_ips.append(ip)

    audit_logger and await audit_logger.log(
        AuditAction.DELETE_DEVICE,
        user_id=(current_user or {}).get("id"),
        user_email=(current_user or {}).get("email"),
        resource_type="bulk_device",
        resource_id=client_id,
        details={"client_id": client_id, "removed_count": len(removed_ips), "removed_ips": removed_ips,
                 "threshold_minutes": threshold_min, "cleanup_type": "stale_auto"},
    )
    return {
        "ok": True,
        "removed_count": len(removed_ips),
        "removed": candidates,
        "threshold_minutes": threshold_min,
    }


@router.post("/connector/{client_id}/sync-active-devices")
async def sync_active_devices(
    client_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Sincronizzazione inversa Center ← Connector: l'admin (o il connector stesso)
    fornisce la lista di IP/hostname dei device ATTUALMENTE configurati sul connector.
    Il Center rimuove TUTTI i device di questo cliente con source='connector' che NON
    sono nella lista → cosi` i device deselezionati/rimossi dalla UI del connector
    spariscono anche dal Center, evitando "zombie offline" che restano per sempre.

    Body:
        {
            "active_ips": ["10.100.61.220", "10.100.61.34", ...],
            "dry_run": false   # opzionale, default false → se true solo preview
        }

    I device MANUALI (aggiunti dall'admin via UI, non dal connector) sono PROTETTI e
    non vengono mai rimossi, anche se mancano dalla lista.
    """
    body = await request.json()
    check_nosql_injection(body)
    active_ips = body.get("active_ips") or []
    if not isinstance(active_ips, list):
        raise HTTPException(status_code=400, detail="active_ips deve essere una lista")
    active_set = {str(ip).strip() for ip in active_ips if ip}
    dry_run = bool(body.get("dry_run", False))

    # Collect candidates from all 3 collections (managed_devices, device_poll_status).
    # db.devices = manualmente aggiunti → SEMPRE protetti (no delete).
    to_remove = []  # list of {id, ip, source_colls}
    ip_seen = set()

    async for d in db.managed_devices.find(
        {"client_id": client_id, "source": "connector"},
        {"_id": 0, "id": 1, "ip": 1, "name": 1},
    ):
        ip = d.get("ip")
        if not ip or ip in ip_seen:
            continue
        if ip not in active_set:
            to_remove.append({"id": d.get("id"), "ip": ip, "name": d.get("name"), "source_collections": ["managed_devices"]})
            ip_seen.add(ip)

    async for p in db.device_poll_status.find(
        {"client_id": client_id},
        {"_id": 0, "device_ip": 1, "device_name": 1},
    ):
        ip = p.get("device_ip")
        if not ip or ip in ip_seen:
            continue
        if ip not in active_set:
            to_remove.append({"id": None, "ip": ip, "name": p.get("device_name"), "source_collections": ["device_poll_status"]})
            ip_seen.add(ip)

    if dry_run:
        return {"ok": True, "dry_run": True, "would_remove_count": len(to_remove), "would_remove": to_remove}

    # Execute deletion. Preserve db.devices (manuali).
    deleted = 0
    for d in to_remove:
        ip = d["ip"]
        await db.managed_devices.delete_many({"client_id": client_id, "ip": ip, "source": "connector"})
        await db.device_poll_status.delete_many({"client_id": client_id, "device_ip": ip})
        # Resolve any open alert against this device
        try:
            await db.alerts.update_many(
                {"client_id": client_id, "device_ip": ip, "status": {"$ne": "resolved"}},
                {"$set": {"status": "resolved", "resolved_at": datetime.now(timezone.utc).isoformat(),
                           "resolved_by_system": True,
                           "resolution_note": "Device rimosso dal connector (sync inversa)"}}
            )
        except Exception:
            pass
        deleted += 1

    audit_logger and await audit_logger.log(
        AuditAction.DELETE_DEVICE,
        user_id=(current_user or {}).get("id"),
        user_email=(current_user or {}).get("email"),
        resource_type="bulk_device",
        resource_id=client_id,
        details={"client_id": client_id, "removed_count": deleted, "active_ips_count": len(active_set),
                 "removed_ips": [d["ip"] for d in to_remove]},
    )
    return {"ok": True, "removed_count": deleted, "removed": to_remove, "active_ips_received": len(active_set)}


@router.delete("/connector/{client_id}/managed-devices/{device_id}")
async def remove_managed_device(client_id: str, device_id: str, current_user: dict = Depends(get_current_user)):
    """Rimuove un device dal Center. Multi-source:
    - Prova a risolvere l'id via managed_devices/db.devices/poll_<ip> → ottiene l'IP target
    - Cancella il record da TUTTE le collection (managed_devices, devices, device_poll_status)
      usando sia l'id che l'IP come chiavi. Cosi` il device sparisce per davvero,
      non solo da una collection, evitando "zombie" che restano nelle altre.
    """
    # Cerca il device senza upsert (il resolver fa upsert, qui non vogliamo)
    md = await db.managed_devices.find_one(
        {"$or": [{"id": device_id}, {"ip": device_id}]},
        {"_id": 0, "ip": 1, "id": 1},
    )
    manual = await db.devices.find_one(
        {"$or": [{"id": device_id}, {"ip_address": device_id}]},
        {"_id": 0, "ip_address": 1, "id": 1},
    )

    # Se device_id assomiglia a `poll_<ip>` estrai l'IP per le delete
    synth_ip = None
    if device_id.startswith("poll_"):
        synth_ip = device_id[len("poll_"):].replace("_", ".")

    # IP candidate (per cancellare da device_poll_status)
    candidate_ip = (md or {}).get("ip") or (manual or {}).get("ip_address") or synth_ip

    # Esegui delete in tutte le collection dove puo` esistere il record
    results = {"managed_devices": 0, "devices": 0, "device_poll_status": 0}
    if md or manual or synth_ip:
        r1 = await db.managed_devices.delete_many(
            {"$or": [{"id": device_id, "client_id": client_id},
                     {"ip": candidate_ip, "client_id": client_id} if candidate_ip else {"_nomatch": 1}]}
        )
        results["managed_devices"] = r1.deleted_count

        r2 = await db.devices.delete_many(
            {"$or": [{"id": device_id, "client_id": client_id},
                     {"ip_address": candidate_ip, "client_id": client_id} if candidate_ip else {"_nomatch": 1}]}
        )
        results["devices"] = r2.deleted_count

        if candidate_ip:
            r3 = await db.device_poll_status.delete_many(
                {"client_id": client_id, "device_ip": candidate_ip}
            )
            results["device_poll_status"] = r3.deleted_count

    total = sum(results.values())
    if total == 0:
        raise HTTPException(status_code=404, detail="Device non trovato in nessuna collection")

    # Cleanup collaterale: alert/metrics/live_metrics/iLO data per lo stesso device
    if candidate_ip:
        try:
            await db.alerts.update_many(
                {"client_id": client_id, "device_ip": candidate_ip, "status": {"$ne": "resolved"}},
                {"$set": {"status": "resolved", "resolved_at": datetime.now(timezone.utc).isoformat(),
                           "resolved_by_system": True, "resolution_note": "Device rimosso dall'utente"}}
            )
        except Exception:
            pass

    audit_logger and await audit_logger.log(
        AuditAction.DELETE_DEVICE,
        user_id=(current_user or {}).get("id"),
        user_email=(current_user or {}).get("email"),
        resource_type="device",
        resource_id=device_id,
        details={"client_id": client_id, "ip": candidate_ip, "deletes": results},
    )
    return {"status": "ok", "deletes": results, "total": total}


async def _resolve_or_upsert_managed_device(
    client_id: str,
    device_id: str,
) -> tuple[str, str, bool]:
    """Resolver multi-source per gli endpoint di update device.
    Cerca il device in (1) managed_devices, (2) db.devices, (3) device_poll_status
    via id sintetico `poll_<ip>`. Se trovato fuori da managed_devices, fa upsert
    minimale cosi` i successivi `update_one` per `client_id+ip` funzionano.
    Restituisce (device_ip, device_name, was_upserted). Solleva HTTPException 404
    se nessuna source contiene il device.
    """
    md = await db.managed_devices.find_one(
        {"id": device_id, "client_id": client_id},
        {"_id": 0, "ip": 1, "name": 1},
    )
    if md and md.get("ip"):
        return md["ip"], md.get("name") or "", False

    now_iso = datetime.now(timezone.utc).isoformat()

    # v2026-02-14: helper per costruire update set rispettando name_locked.
    # Se l'admin ha rinominato manualmente (name_locked|name_user_locked=True),
    # NON sovrascriviamo `name` nell'upsert — solo gli altri campi.
    async def _build_safe_set(target_ip: str, candidate_name: str):
        existing = await db.managed_devices.find_one(
            {"client_id": client_id, "ip": target_ip},
            {"_id": 0, "name_locked": 1, "name_user_locked": 1, "name": 1},
        )
        base = {"ip": target_ip, "client_id": client_id}
        if existing and (existing.get("name_locked") or existing.get("name_user_locked")):
            # Lock attivo: preserva il nome esistente
            return base, existing.get("name") or candidate_name
        base["name"] = candidate_name
        return base, candidate_name

    # Fallback 1: db.devices (manualmente aggiunti)
    manual = await db.devices.find_one(
        {"id": device_id, "client_id": client_id},
        {"_id": 0, "ip_address": 1, "name": 1},
    )
    if manual and manual.get("ip_address"):
        ip = manual["ip_address"]
        name_candidate = manual.get("name") or ""
        set_doc, effective_name = await _build_safe_set(ip, name_candidate)
        await db.managed_devices.update_one(
            {"client_id": client_id, "ip": ip},
            {
                "$set": set_doc,
                "$setOnInsert": {"id": device_id, "created_at": now_iso, "created_by": "auto-resolver"},
            },
            upsert=True,
        )
        return ip, effective_name, True

    # Fallback 2: device_id sintetico `poll_<ip-with-underscores>`
    if device_id.startswith("poll_"):
        synth_ip = device_id[len("poll_"):].replace("_", ".")
        pd = await db.device_poll_status.find_one(
            {"client_id": client_id, "device_ip": synth_ip},
            {"_id": 0, "device_ip": 1, "device_name": 1},
        )
        if pd:
            ip = pd.get("device_ip") or synth_ip
            name_candidate = pd.get("device_name") or synth_ip
            set_doc, effective_name = await _build_safe_set(ip, name_candidate)
            await db.managed_devices.update_one(
                {"client_id": client_id, "ip": ip},
                {
                    "$set": set_doc,
                    "$setOnInsert": {"id": device_id, "created_at": now_iso, "created_by": "auto-resolver"},
                },
                upsert=True,
            )
            return ip, effective_name, True

    raise HTTPException(status_code=404, detail="Device non trovato in managed_devices, devices, o device_poll_status")


@router.put("/connector/{client_id}/managed-devices/{device_id}/monitor-type")
async def update_device_monitor_type_by_id(
    client_id: str,
    device_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Aggiorna il metodo di monitoraggio di un dispositivo (snmp | ping | http | snmp+http)."""
    body = await request.json()
    check_nosql_injection(body)
    mt = body.get("monitor_type")
    if mt not in ("snmp", "ping", "http", "snmp+http"):
        raise HTTPException(status_code=400, detail="monitor_type deve essere uno di: snmp, ping, http, snmp+http")
    update = {"monitor_type": mt}
    if body.get("http_port"):
        try:
            update["http_port"] = int(body.get("http_port"))
        except Exception:
            pass
    # Multi-source resolver: gestisce device-id da managed_devices/devices/poll_<ip>
    device_ip, _, _ = await _resolve_or_upsert_managed_device(client_id, device_id)
    # FIX persistenza: aggiorna TUTTI i doc dello stesso IP (canonico + eventuali
    # duplicati legacy con solo ip_address) senza toccare il campo `ip` (nessuna
    # collisione con l'indice unico). Evita che la lettura peschi un doc stale.
    await db.managed_devices.update_many(
        {"client_id": client_id, "$or": [{"ip": device_ip}, {"ip_address": device_ip}]},
        {"$set": update},
    )
    await db.devices.update_many(
        {"client_id": client_id, "ip_address": device_ip}, {"$set": update}
    )
    return {"ok": True, "monitor_type": mt, "device_ip": device_ip}


@router.post("/connector/{client_id}/managed-devices/bulk-upgrade-snmp")
async def bulk_upgrade_snmp_monitor_type(
    client_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Per tutti i device del cliente con monitor_type='http' che hanno una community
    SNMP o snmp_version configurata, passa il monitor_type a 'snmp+http'.
    Utile per correggere device importati come http-only che però hanno SNMP attivo.
    """
    upgraded = []
    async for d in db.managed_devices.find({"client_id": client_id, "monitor_type": "http"}, {"_id": 0}):
        has_snmp = bool(d.get("community")) or d.get("snmp_version") or d.get("snmpv3_username")
        if has_snmp:
            await db.managed_devices.update_one(
                {"id": d["id"]},
                {"$set": {"monitor_type": "snmp+http"}},
            )
            upgraded.append({"id": d["id"], "name": d.get("name"), "ip": d.get("ip")})
    return {"ok": True, "upgraded_count": len(upgraded), "upgraded": upgraded}


@router.put("/connector/{client_id}/managed-devices/{device_id}/snmp")
async def update_device_snmp_config(client_id: str, device_id: str, request: Request, current_user: dict = Depends(get_current_user)):
    """Aggiorna la configurazione SNMP (v1/v2c/v3) di un dispositivo."""
    body = await request.json()
    check_nosql_injection(body)
    update = {}
    snmp_version = body.get("snmp_version", "v2c")
    update["snmp_version"] = snmp_version
    if snmp_version in ("v1", "v2c"):
        update["community"] = sanitize_string(body.get("community", "public"), 128)
        # Clear v3 fields
        for f in ("snmpv3_username", "snmpv3_auth_protocol", "snmpv3_auth_password", "snmpv3_priv_protocol", "snmpv3_priv_password", "snmpv3_security_level"):
            update[f] = None
    elif snmp_version == "v3":
        update["community"] = ""
        update["snmpv3_username"] = sanitize_string(body.get("snmpv3_username", ""), 128)
        update["snmpv3_auth_protocol"] = body.get("snmpv3_auth_protocol")  # MD5, SHA, SHA256
        update["snmpv3_auth_password"] = sanitize_string(body.get("snmpv3_auth_password", ""), 256)
        update["snmpv3_priv_protocol"] = body.get("snmpv3_priv_protocol")  # DES, AES, AES256
        update["snmpv3_priv_password"] = sanitize_string(body.get("snmpv3_priv_password", ""), 256)
        update["snmpv3_security_level"] = body.get("snmpv3_security_level", "authPriv")
    # Multi-source resolver
    device_ip, _, _ = await _resolve_or_upsert_managed_device(client_id, device_id)
    # FIX persistenza community/SNMP: aggiorna TUTTI i doc dello stesso IP (canonico
    # + duplicati legacy con solo ip_address). Il set non include `ip`, quindi
    # nessuna collisione con l'indice unico (client_id, ip). Prima l'update_one su
    # {"ip": device_ip} mancava i doc legacy → la community non veniva salvata.
    await db.managed_devices.update_many(
        {"client_id": client_id, "$or": [{"ip": device_ip}, {"ip_address": device_ip}]},
        {"$set": update}
    )
    # I device CMDB (db.devices) vengono letti dal proprio doc: scriviamo anche lì
    # (campo snmp_community) altrimenti la community non appare al riaprire il modal.
    dev_update = {"snmp_version": snmp_version}
    if snmp_version in ("v1", "v2c"):
        dev_update["snmp_community"] = update.get("community", "")
    await db.devices.update_many(
        {"client_id": client_id, "ip_address": device_ip}, {"$set": dev_update}
    )
    await audit_logger.log(
        AuditAction.UPDATE_DEVICE,
        user_id=current_user["id"], user_email=current_user["email"],
        resource_type="device", resource_id=device_id,
        details={"action": "snmp_config_updated", "version": snmp_version},
    )
    return {"status": "ok", "snmp_version": snmp_version, "device_ip": device_ip}


# ============================================================
# 2026-02-19 — Estensioni Center per il refactor "tutto da web"
# (Polling interval, Notes, CSV import/export, Test SNMP live)
# ============================================================

@router.put("/connector/{client_id}/managed-devices/{device_id}/meta")
async def update_device_meta(
    client_id: str, device_id: str, request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Aggiorna campi metadata del device: polling_interval, notes.
    Separato dall'endpoint /snmp per non rischiare di toccare credenziali
    quando si modifica solo una nota.
    """
    body = await request.json()
    check_nosql_injection(body)
    update: Dict[str, Any] = {}
    if "polling_interval" in body:
        pi = body.get("polling_interval")
        if pi in (None, ""):
            update["polling_interval"] = None
        else:
            try:
                pi_int = int(pi)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="polling_interval deve essere intero (secondi)")
            if pi_int < 15 or pi_int > 3600:
                raise HTTPException(status_code=400, detail="polling_interval deve essere tra 15s e 3600s")
            update["polling_interval"] = pi_int
    if "notes" in body:
        update["notes"] = sanitize_string(body.get("notes") or "", 1024)
    if not update:
        return {"status": "no_change"}
    device_ip, _, _ = await _resolve_or_upsert_managed_device(client_id, device_id)
    await db.managed_devices.update_one(
        {"client_id": client_id, "ip": device_ip},
        {"$set": update},
    )
    await audit_logger.log(
        AuditAction.UPDATE_DEVICE,
        user_id=current_user["id"], user_email=current_user["email"],
        resource_type="device", resource_id=device_id,
        details={"action": "meta_updated", "fields": list(update.keys())},
    )
    return {"status": "ok", "device_ip": device_ip, "updated": list(update.keys())}


@router.get("/connector/{client_id}/managed-devices/export-csv")
async def export_devices_csv(client_id: str, current_user: dict = Depends(get_current_user)):
    """Esporta la lista device del cliente in CSV (header standard).
    Utile per backup config / migrazione tra installazioni.
    Restituisce il file con Content-Type: text/csv.
    """
    devices = await db.managed_devices.find(
        {"client_id": client_id}, {"_id": 0}
    ).sort("name", 1).to_list(5000)
    import csv
    import io
    buf = io.StringIO()
    cols = [
        "name", "ip", "device_type", "monitor_type", "http_port",
        "snmp_version", "community",
        "snmpv3_username", "snmpv3_auth_protocol", "snmpv3_auth_password",
        "snmpv3_priv_protocol", "snmpv3_priv_password", "snmpv3_security_level",
        "polling_interval", "notes",
    ]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for d in devices:
        # Forziamo str e quote per i campi notes che possono avere newline
        row = {k: (d.get(k) if d.get(k) is not None else "") for k in cols}
        w.writerow(row)
    csv_data = buf.getvalue()
    filename = f"argus_devices_{client_id[:8]}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/connector/{client_id}/managed-devices/import-csv")
async def import_devices_csv(
    client_id: str, request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Importa device da CSV. Skip device con IP gia' esistente (no overwrite).
    Body: form-data con file CSV, OPPURE raw text/csv.
    Header obbligatori: name, ip (gli altri sono opzionali).
    """
    content_type = request.headers.get("content-type", "")
    if "multipart" in content_type or "form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None:
            raise HTTPException(status_code=400, detail="Manca il file CSV (campo 'file')")
        raw = (await upload.read()).decode("utf-8", errors="replace")
    else:
        raw = (await request.body()).decode("utf-8", errors="replace")
    import csv
    import io
    reader = csv.DictReader(io.StringIO(raw))
    if not reader.fieldnames or "ip" not in reader.fieldnames or "name" not in reader.fieldnames:
        raise HTTPException(status_code=400, detail="CSV deve avere almeno colonne 'name' e 'ip'")
    inserted = 0
    skipped: list[str] = []
    errors: list[str] = []
    existing_ips = {
        d["ip"] for d in await db.managed_devices.find(
            {"client_id": client_id}, {"ip": 1, "_id": 0}
        ).to_list(5000)
    }
    for line_no, row in enumerate(reader, start=2):
        ip = (row.get("ip") or "").strip()
        name = (row.get("name") or "").strip()
        if not ip or not name:
            errors.append(f"riga {line_no}: ip o name mancante")
            continue
        if ip in existing_ips:
            skipped.append(ip)
            continue
        try:
            polling = row.get("polling_interval")
            polling_int = int(polling) if polling and str(polling).strip() else None
        except ValueError:
            polling_int = None
        doc = {
            "id": str(uuid.uuid4()),
            "client_id": client_id,
            "name": sanitize_string(name, 128),
            "ip": ip,
            "community": sanitize_string(row.get("community") or "public", 128),
            "monitor_type": (row.get("monitor_type") or "snmp").strip() or "snmp",
            "device_type": (row.get("device_type") or "network").strip() or "network",
            "http_port": int(row.get("http_port") or 80) if (row.get("http_port") or "").strip().isdigit() else 80,
            "snmp_version": (row.get("snmp_version") or "v2c").strip() or "v2c",
            "snmpv3_username": row.get("snmpv3_username") or None,
            "snmpv3_auth_protocol": row.get("snmpv3_auth_protocol") or None,
            "snmpv3_auth_password": row.get("snmpv3_auth_password") or None,
            "snmpv3_priv_protocol": row.get("snmpv3_priv_protocol") or None,
            "snmpv3_priv_password": row.get("snmpv3_priv_password") or None,
            "snmpv3_security_level": row.get("snmpv3_security_level") or "authPriv",
            "polling_interval": polling_int,
            "notes": sanitize_string(row.get("notes") or "", 1024),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": f"csv-import:{current_user.get('email', 'admin')}",
        }
        try:
            await db.managed_devices.insert_one(doc)
            inserted += 1
            existing_ips.add(ip)
        except Exception as e:  # noqa: BLE001
            errors.append(f"riga {line_no}: {e}")
    await audit_logger.log(
        AuditAction.UPDATE_DEVICE,
        user_id=current_user["id"], user_email=current_user["email"],
        resource_type="client", resource_id=client_id,
        details={"action": "csv_import", "inserted": inserted, "skipped": len(skipped), "errors": len(errors)},
    )
    return {
        "status": "ok",
        "inserted": inserted,
        "skipped_ips": skipped,
        "errors": errors,
    }


@router.post("/connector/{client_id}/managed-devices/{device_id}/test-snmp")
async def test_snmp_live(
    client_id: str, device_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Esegue un test SNMP live sul device — chiede al connector di
    fare uno snmpget di sysDescr (1.3.6.1.2.1.1.1.0) + sysUpTime
    (1.3.6.1.2.1.1.3.0). Round trip via WS, timeout 8s.

    Richiede connector v4.14+ (handler `snmp_test` registrato).
    Per agent piu' vecchi ritorna `supported=false` con hint.
    """
    # Risolvi device → IP + community + version
    device_ip, _, _ = await _resolve_or_upsert_managed_device(client_id, device_id)
    dev = await db.managed_devices.find_one(
        {"client_id": client_id, "ip": device_ip},
        {"_id": 0},
    )
    if not dev:
        raise HTTPException(status_code=404, detail="device non trovato")
    # Trova un connector LIVE per questo cliente
    from .agent_ws import REGISTRY  # local import per evitare cycle
    conn = None
    target_agent_id: Optional[str] = None
    for ag in await db.managed_agents.find(
        {"client_id": client_id, "live": True}, {"agent_id": 1, "_id": 0}
    ).to_list(20):
        c = REGISTRY.get(ag["agent_id"])
        if c is not None:
            conn = c
            target_agent_id = ag["agent_id"]
            break
    if conn is None:
        raise HTTPException(
            status_code=503,
            detail="Nessun connector LIVE per questo cliente. Il test SNMP richiede un agent online.",
        )
    args = {
        "ip": device_ip,
        "community": dev.get("community") or "public",
        "snmp_version": dev.get("snmp_version") or "v2c",
        # SNMPv3 credentials se presenti
        "snmpv3_username": dev.get("snmpv3_username"),
        "snmpv3_auth_protocol": dev.get("snmpv3_auth_protocol"),
        "snmpv3_auth_password": dev.get("snmpv3_auth_password"),
        "snmpv3_priv_protocol": dev.get("snmpv3_priv_protocol"),
        "snmpv3_priv_password": dev.get("snmpv3_priv_password"),
        "snmpv3_security_level": dev.get("snmpv3_security_level") or "authPriv",
    }
    try:
        reply = await conn.send_command("snmp_test", args, timeout=8.0)
    except asyncio.TimeoutError as e:
        raise HTTPException(status_code=504, detail="connector reply timeout (8s)") from e
    if isinstance(reply, dict) and reply.get("error") and "sys_descr" not in reply and "sysDescr" not in reply:
        return {
            "supported": False,
            "device_ip": device_ip,
            "agent_id": target_agent_id,
            "error": reply.get("error"),
            "hint": "Connector troppo vecchio (richiede v4.14+) o errore di comunicazione SNMP.",
        }
    return {
        "supported": True,
        "device_ip": device_ip,
        "agent_id": target_agent_id,
        "reply": reply,
    }



@router.get(f"/{C}/fd")
@router.get("/connector/fetch-devices")
async def connector_fetch_devices(request: Request):
    client_data = await verify_connector_request(request)
    devices = await db.managed_devices.find({"client_id": client_data["id"]}, {"_id": 0}).to_list(200)
    # Filter out devices that were deleted from the web NOC
    deleted = await db.deleted_devices.find(
        {"client_id": client_data["id"]}, {"device_ip": 1, "_id": 0}
    ).to_list(500)
    deleted_ips = {d["device_ip"] for d in deleted}
    devices = [d for d in devices if d.get("ip") not in deleted_ips]
    result = []
    for d in devices:
        dev_out = {
            "ip": d["ip"],
            "community": d.get("community", "public"),
            "name": d["name"],
            "monitor_type": d.get("monitor_type", "snmp"),
            "device_type": d.get("device_type", "network"),
            "http_port": d.get("http_port", 80),
            "snmp_version": d.get("snmp_version", "v2c"),
            "snmpv3_username": d.get("snmpv3_username"),
            "snmpv3_auth_protocol": d.get("snmpv3_auth_protocol"),
            "snmpv3_auth_password": d.get("snmpv3_auth_password"),
            "snmpv3_priv_protocol": d.get("snmpv3_priv_protocol"),
            "snmpv3_priv_password": d.get("snmpv3_priv_password"),
            "snmpv3_security_level": d.get("snmpv3_security_level", "authPriv"),
        }
        # Enrich with vendor-specific OIDs (same logic as /connector/managed-devices).
        # Senza questo arricchimento il connector non sapeva quali OID vendor pollare
        # (Synology DSM, APC UPS, HPE iLO, ecc.) e le schede dispositivi restavano
        # vuote nelle sezioni HARDWARE/Sistema/RAID/Dischi nonostante il profilo
        # fosse applicato.
        try:
            pk = d.get("profile_key")
            if pk:
                from device_profiles import get_effective_profile
                profile = await get_effective_profile(db, pk)
                if profile:
                    oids = profile.get("oids") or {}
                    scalars: dict = {}
                    tables: dict = {}
                    skip_base = {
                        "sysDescr", "sysObjectID", "sysUpTime", "sysContact", "sysName",
                        "sysLocation", "ifNumber", "ifDescr", "ifOperStatus",
                        "ifInOctets", "ifOutOctets",
                    }
                    for name, oid in oids.items():
                        if not oid or not isinstance(oid, str):
                            continue
                        if name in skip_base:
                            continue
                        if oid.endswith(".0"):
                            scalars[name] = oid
                        else:
                            tables[name] = oid
                    if scalars or tables:
                        dev_out["vendor_snmp_targets"] = {
                            "profile_key": pk,
                            "vendor": profile.get("vendor"),
                            "scalars": scalars,
                            "tables": tables,
                            "poll_interval_seconds": profile.get("polling_interval_seconds", 120),
                        }
                        dev_out["profile_thresholds"] = profile.get("thresholds") or {}
        except Exception as e:
            logger.warning(f"fetch-devices vendor enrichment failed for {d.get('ip')}: {e}")
        result.append(dev_out)
    return result


@router.put("/connector/{client_id}/managed-devices/{device_id}/silence")
async def update_device_silence(
    client_id: str,
    device_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Toggle del flag `alerts_silenced`. Quando true, nessun alert verra` creato
    per questo device (gating in alert_filter.should_emit_alert applicato a tutti
    i punti di emissione). Esistenti alert NON vengono toccati — l'admin puo`
    risolverli manualmente. Il flag e` cached lato server (TTL 30s) per perf.
    """
    body = await request.json()
    check_nosql_injection(body)
    silenced = bool(body.get("silenced", False))
    silence_reason = sanitize_string(body.get("reason") or "", max_length=200)
    now_iso = datetime.now(timezone.utc).isoformat()

    update_doc = {
        "alerts_silenced": silenced,
        "alerts_silenced_updated_at": now_iso,
        "alerts_silenced_reason": silence_reason if silenced else "",
        "alerts_silenced_by": (current_user or {}).get("email") if silenced else "",
    }

    # Multi-source resolver: gestisce device-id da managed_devices/devices/poll_<ip>
    device_ip, device_name, _ = await _resolve_or_upsert_managed_device(client_id, device_id)
    await db.managed_devices.update_one(
        {"client_id": client_id, "ip": device_ip},
        {"$set": update_doc},
    )

    invalidate_silence_cache(client_id=client_id, device_ip=device_ip)

    audit_logger and await audit_logger.log(
        AuditAction.UPDATE_DEVICE,
        user_id=(current_user or {}).get("id"),
        user_email=(current_user or {}).get("email"),
        resource_type="managed_device",
        resource_id=device_id,
        details={
            "client_id": client_id,
            "alerts_silenced": silenced,
            "reason": silence_reason,
            "device_name": device_name,
            "device_ip": device_ip,
        },
    )
    return {"ok": True, "alerts_silenced": silenced, "device_id": device_id, "device_ip": device_ip}


@router.post("/connector/{client_id}/managed-devices/auto-classify")
async def bulk_auto_classify_devices(
    client_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Riclassifica automaticamente i device del cliente basandosi su sysDescr/
    sysObjectID/hostname/model. Aggiorna `device_type` solo dove la classifica
    differisce da quella corrente — non sovrascrive con None se nulla matcha.
    Utile dopo onboarding o per correggere device classificati come "server"
    quando in realta` sono stampanti, NAS, ecc.
    """
    changed = []
    async for d in db.managed_devices.find({"client_id": client_id}, {"_id": 0}):
        sys_descr = d.get("sys_descr") or d.get("vendor_telemetry", {}).get("sys_descr")
        sys_object_id = d.get("sys_object_id") or d.get("vendor_telemetry", {}).get("sys_object_id")
        new_type = classify_device_type(
            sys_descr=sys_descr,
            sys_object_id=sys_object_id,
            hostname=d.get("name"),
            model=d.get("model"),
        )
        old_type = d.get("device_type") or ""
        if new_type and new_type != old_type:
            await db.managed_devices.update_one(
                {"id": d["id"]},
                {"$set": {"device_type": new_type, "device_type_auto_classified_at": datetime.now(timezone.utc).isoformat()}},
            )
            changed.append({
                "id": d["id"],
                "name": d.get("name"),
                "ip": d.get("ip"),
                "old_type": old_type or "(none)",
                "new_type": new_type,
            })
    return {"ok": True, "changed_count": len(changed), "changed": changed}


@router.post(f"/{C}/ln")
@router.post("/connector/lldp-neighbors")
async def connector_lldp_report(request: Request):
    """Receive LLDP neighbor data from the connector."""
    client_data = await verify_connector_request(request)
    body = await request.json()
    check_nosql_injection(body)
    client_id = client_data["id"]
    neighbors = body.get("neighbors", [])
    now_iso = datetime.now(timezone.utc).isoformat()

    # Clear old LLDP data for this client and re-insert fresh
    await db.lldp_neighbors.delete_many({"client_id": client_id})

    if neighbors:
        docs = []
        for n in neighbors:
            docs.append({
                "client_id": client_id,
                "local_ip": sanitize_string(n.get("local_ip", ""), 64),
                "local_port_id": sanitize_string(n.get("local_port_id", ""), 128),
                "local_port_desc": sanitize_string(n.get("local_port_desc", ""), 256),
                "remote_ip": sanitize_string(n.get("remote_ip", ""), 64),
                "remote_sys_name": sanitize_string(n.get("remote_sys_name", ""), 256),
                "remote_port_id": sanitize_string(n.get("remote_port_id", ""), 128),
                "remote_port_desc": sanitize_string(n.get("remote_port_desc", ""), 256),
                "remote_sys_desc": sanitize_string(n.get("remote_sys_desc", ""), 512),
                "remote_chassis_id": sanitize_string(n.get("remote_chassis_id", ""), 128),
                "remote_sys_cap": int(n.get("remote_sys_cap", 0) or 0),
                "updated_at": now_iso,
            })
        await db.lldp_neighbors.insert_many(docs)

    logger.info(f"LLDP neighbors updated for {client_id}: {len(neighbors)} entries")
    return {"status": "ok", "neighbors_stored": len(neighbors)}


async def store_switch_ports(client_id: str, switches: list) -> dict:
    """Persist switch port tables. Condiviso tra l'endpoint REST del connector
    legacy e il bridge WebSocket dell'agent v4. Idempotente per-switch, con flap
    detection e valutazione alert loop. Ritorna i totali."""
    now_iso = datetime.now(timezone.utc).isoformat()
    total_stored = 0
    total_flaps = 0
    stored_per_switch: list = []
    for sw in switches:
        local_ip = sanitize_string(sw.get("local_ip", ""), 64)
        if not local_ip:
            continue
        ports = sw.get("ports", []) or []
        prev_ports = await db.switch_ports.find(
            {"client_id": client_id, "local_ip": local_ip},
            {"_id": 0, "idx": 1, "oper": 1, "admin": 1, "speed_mbps": 1}
        ).to_list(2000)
        prev_by_idx = {int(p.get("idx", 0)): p for p in prev_ports if p.get("idx") is not None}
        flap_events = []
        await db.switch_ports.delete_many({"client_id": client_id, "local_ip": local_ip})
        if ports:
            docs = []
            for p in ports:
                try:
                    idx_v = int(p.get("idx", 0))
                except Exception:
                    continue
                new_oper = int(p.get("oper", 0)) if p.get("oper") is not None else 0
                new_admin = int(p.get("admin", 0)) if p.get("admin") is not None else 0
                new_speed = int(p.get("speed_mbps", 0) or 0)
                prev = prev_by_idx.get(idx_v)
                if prev:
                    prev_oper = int(prev.get("oper", 0) or 0)
                    prev_admin = int(prev.get("admin", 0) or 0)
                    prev_speed = int(prev.get("speed_mbps", 0) or 0)
                    events = []
                    if prev_oper != new_oper:
                        events.append({"kind": "oper_change", "from": prev_oper, "to": new_oper})
                    if prev_admin != new_admin:
                        events.append({"kind": "admin_change", "from": prev_admin, "to": new_admin})
                    if prev_speed > 0 and new_speed > 0 and prev_speed != new_speed:
                        events.append({"kind": "speed_change", "from": prev_speed, "to": new_speed})
                    for ev in events:
                        flap_events.append({
                            "client_id": client_id, "local_ip": local_ip, "idx": idx_v,
                            "port_name": sanitize_string(str(p.get("name") or f"port{idx_v}"), 128),
                            "ts": now_iso, **ev,
                        })
                docs.append({
                    "client_id": client_id, "local_ip": local_ip, "idx": idx_v,
                    "name": sanitize_string(str(p.get("name") or f"port{idx_v}"), 128),
                    "descr": sanitize_string(str(p.get("descr") or ""), 128),
                    "alias": sanitize_string(str(p.get("alias") or ""), 128),
                    "oper": new_oper, "admin": new_admin, "speed_mbps": new_speed,
                    "last_change_s": int(p.get("last_change_s", 0) or 0),
                    "in_octets": str(p.get("in_octets") or "0"),
                    "out_octets": str(p.get("out_octets") or "0"),
                    "rx_bps": int(p.get("rx_bps", 0) or 0), "tx_bps": int(p.get("tx_bps", 0) or 0),
                    "rx_pps": int(p.get("rx_pps", 0) or 0), "tx_pps": int(p.get("tx_pps", 0) or 0),
                    "poe_admin": int(p.get("poe_admin", 0) or 0),
                    "poe_status": int(p.get("poe_status", 0) or 0),
                    "poe_class": int(p.get("poe_class", 0) or 0),
                    "poe_watt": float(p.get("poe_watt", 0) or 0),
                    "updated_at": now_iso,
                })
            if docs:
                await db.switch_ports.insert_many(docs)
                total_stored += len(docs)
        if flap_events:
            await db.port_flap_events.insert_many(flap_events)
            total_flaps += len(flap_events)
            cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            await db.port_flap_events.delete_many({
                "client_id": client_id, "local_ip": local_ip, "ts": {"$lt": cutoff}
            })
        stored_per_switch.append({"local_ip": local_ip, "ports_count": len(ports)})
        try:
            from .loop_detection import evaluate_and_alert
            await evaluate_and_alert(db, client_id, local_ip, ports)
        except Exception:
            pass
        # Memoria porte: abitudini (istogramma ora-settimana), ultimo device, PoE/velocità
        try:
            from port_memory import record_ports
            await record_ports(db, client_id, local_ip, ports)
        except Exception as _e:  # noqa: BLE001
            logger.debug(f"port_memory record {local_ip}: {_e}")
        # Porte critiche giù (verso device vitali / uplink) — modello 1+1
        try:
            from port_link_alerts import evaluate_port_links
            await evaluate_port_links(db, client_id, local_ip, prev_by_idx, ports)
        except Exception:
            pass
    return {"total_ports": total_stored, "flap_events": total_flaps, "per_switch": stored_per_switch}


async def store_switch_topo(client_id: str, switches: list) -> dict:
    """Persist LLDP neighbors + bridge FDB collected by the v4 Go agent.

    Shared by the WebSocket bridge (agent v4 >= 4.27.0). Idempotent per-switch
    (delete + insert by local_ip / switch_ip) so multiple agents of the same
    tenant do not clobber each other. FDB entries are enriched with a MAC->IP
    map (best effort) so the topology page can render "Connesso a".
    """
    now_iso = datetime.now(timezone.utc).isoformat()

    # --- best-effort MAC -> IP + IP -> hostname resolution ---
    mac_to_ip: dict = {}
    ip_to_hostname: dict = {}
    managed_ips: set = set()
    try:
        from routes.oui_lookup import lookup_oui as _oui
    except Exception:
        _oui = lambda m: ""  # noqa: E731
    try:
        md = await db.managed_devices.find(
            {"client_id": client_id}, {"_id": 0, "ip": 1, "device_name": 1}
        ).to_list(5000)
        managed_ips = {d.get("ip") for d in md if d.get("ip")}
        for d in md:
            if d.get("ip") and d.get("device_name"):
                ip_to_hostname.setdefault(d["ip"], d["device_name"])
        nd = await db.network_discovery.find_one(
            {"client_id": client_id}, {"_id": 0, "device_macs": 1},
            sort=[("updated_at", -1)],
        )
        for dm in ((nd or {}).get("device_macs") or []):
            dip = dm.get("ip", "")
            host = dm.get("hostname") or dm.get("ptr") or dm.get("name") or ""
            if dip and host:
                ip_to_hostname.setdefault(dip, host)
            for m in (dm.get("macs") or []):
                if m and dip:
                    mac_to_ip.setdefault(str(m).upper(), dip)
        # existing endpoints with a resolved ip (e.g. ARP scanner)
        async for e in db.discovered_endpoints.find(
            {"client_id": client_id, "ip": {"$ne": ""}}, {"_id": 0, "mac": 1, "ip": 1, "hostname": 1}
        ):
            if e.get("mac") and e.get("ip"):
                mac_to_ip.setdefault(str(e["mac"]).upper(), e["ip"])
            if e.get("ip") and e.get("hostname"):
                ip_to_hostname.setdefault(e["ip"], e["hostname"])
    except Exception:
        pass

    total_neighbors = 0
    total_endpoints = 0
    inserted_eps: list = []
    for sw in switches:
        local_ip = sanitize_string(sw.get("local_ip", ""), 64)
        if not local_ip:
            continue

        # ---- LLDP neighbors (replace this switch's set) ----
        neighbors = sw.get("neighbors", []) or []
        await db.lldp_neighbors.delete_many({"client_id": client_id, "local_ip": local_ip})
        if neighbors:
            ndocs = []
            for n in neighbors:
                ndocs.append({
                    "client_id": client_id,
                    "local_ip": local_ip,
                    "local_port_id": sanitize_string(str(n.get("local_port_id", "")), 128),
                    "local_port_desc": sanitize_string(str(n.get("local_port_desc", "")), 256),
                    "remote_ip": sanitize_string(str(n.get("remote_ip", "")), 64),
                    "remote_sys_name": sanitize_string(str(n.get("remote_sys_name", "")), 256),
                    "remote_port_id": sanitize_string(str(n.get("remote_port_id", "")), 128),
                    "remote_port_desc": sanitize_string(str(n.get("remote_port_desc", "")), 256),
                    "remote_sys_desc": sanitize_string(str(n.get("remote_sys_desc", "")), 512),
                    "remote_chassis_id": sanitize_string(str(n.get("remote_chassis_id", "")), 128),
                    "remote_sys_cap": int(n.get("remote_sys_cap", 0) or 0),
                    "updated_at": now_iso,
                })
            if ndocs:
                await db.lldp_neighbors.insert_many(ndocs)
                total_neighbors += len(ndocs)

        # ---- FDB / MAC table -> discovered_endpoints (replace this switch's set) ----
        fdb = sw.get("fdb", []) or []
        # Only replace endpoints attributed to THIS switch (FDB source), never
        # the ARP/scanner endpoints (which carry switch_ip="").
        await db.discovered_endpoints.delete_many({"client_id": client_id, "switch_ip": local_ip})
        if fdb:
            edocs = []
            seen = set()
            for f in fdb:
                mac = str(f.get("mac", "")).upper().strip()
                if not mac:
                    continue
                try:
                    port = int(f.get("port", 0))
                except Exception:
                    continue
                key = (mac, port)
                if key in seen:
                    continue
                seen.add(key)
                ep_ip = mac_to_ip.get(mac, "")
                edocs.append({
                    "client_id": client_id,
                    "switch_ip": local_ip,
                    "port": port,
                    "mac": mac,
                    "ip": ep_ip,
                    "vlan": int(f.get("vlan", 0) or 0),
                    "hostname": ip_to_hostname.get(ep_ip, "") if ep_ip else "",
                    "vendor": _oui(mac) or "",
                    "is_managed": ep_ip in managed_ips if ep_ip else False,
                    "source": "agent_fdb",
                    "updated_at": now_iso,
                })
            if edocs:
                await db.discovered_endpoints.insert_many(edocs)
                total_endpoints += len(edocs)
                inserted_eps.extend(edocs)

    # Re-apply Datto RMM matching on the freshly inserted FDB endpoints so the
    # "Connesso a" column shows Datto device names (same logic as the legacy
    # CAM report path). Without this the v4 agent FDB shows only IP+MAC.
    if inserted_eps:
        try:
            from pymongo import UpdateOne
            datto_devs = await db.datto_devices.find(
                {"client_id": client_id},
                {"_id": 0, "uid": 1, "name": 1, "mac_list": 1, "ip_list": 1},
            ).to_list(20000)
            if datto_devs:
                mac_to_dev: dict = {}
                ip_to_dev: dict = {}
                for d in datto_devs:
                    for m in d.get("mac_list") or []:
                        if m:
                            mac_to_dev.setdefault(m.upper(), d)
                    for ip in d.get("ip_list") or []:
                        if ip:
                            ip_to_dev.setdefault(ip, d)
                ops_dm = []
                matched_uids: set = set()
                for ep in inserted_eps:
                    ep_mac = (ep.get("mac") or "").upper()
                    ep_ip = ep.get("ip") or ""
                    d = mac_to_dev.get(ep_mac) if ep_mac else None
                    mt = "mac" if d else None
                    if not d and ep_ip:
                        d = ip_to_dev.get(ep_ip)
                        mt = "ip" if d else None
                    if d:
                        matched_uids.add(d["uid"])
                        ops_dm.append(UpdateOne(
                            {"client_id": client_id, "switch_ip": ep["switch_ip"],
                             "port": ep["port"], "mac": ep["mac"]},
                            {"$set": {"datto_name": d["name"], "datto_match": mt,
                                      "datto_matched_at": now_iso}},
                        ))
                if ops_dm:
                    await db.discovered_endpoints.bulk_write(ops_dm, ordered=False)
                if matched_uids:
                    await db.datto_devices.update_many(
                        {"client_id": client_id, "uid": {"$in": list(matched_uids)}},
                        {"$set": {"matched": True, "matched_at": now_iso}},
                    )
        except Exception as _e_dm:
            logger.warning(f"datto re-match after switch_topo failed: {type(_e_dm).__name__}: {_e_dm}")

    return {"neighbors": total_neighbors, "endpoints": total_endpoints}




@router.post(f"/{C}/sp")
@router.post("/connector/switch-ports")
async def connector_switch_ports_report(request: Request):
    """Riceve la tabella completa delle porte degli switch dal connector.

    Body:
    {
      "switches": [
        { "local_ip": "192.168.1.2", "device_mac": "...",
          "ports": [
            {"idx": 1, "name": "Gi1/0/1", "oper": 1, "admin": 1, "speed_mbps": 1000, "last_change_s": 12345},
            ...
          ]
        }
      ]
    }
    Oper/Admin: 1=up, 2=down, 3=testing, 5=dormant, 6=notPresent, 7=lowerLayerDown
    """
    client_data = await verify_connector_request(request)
    body = await request.json()
    check_nosql_injection(body)
    client_id = client_data["id"]
    enforce_connector_tenant(body, client_id)
    switches = body.get("switches", []) or []
    result = await store_switch_ports(client_id, switches)
    logger.info(f"Switch ports updated for {client_id}: {len(switches)} switch, {result['total_ports']} porte totali, {result['flap_events']} eventi flap")
    return {"status": "ok", "switches_stored": len(switches), "total_ports": result["total_ports"], "flap_events": result["flap_events"], "per_switch": result["per_switch"]}


@router.post(f"/{C}/nd")
@router.post("/connector/network-discovery")
async def connector_network_discovery(request: Request):
    """Receive MAC tables, port speeds and device MACs for topology reconstruction."""
    client_data = await verify_connector_request(request)
    body = await request.json()
    check_nosql_injection(body)
    client_id = client_data["id"]
    enforce_connector_tenant(body, client_id)
    now_iso = datetime.now(timezone.utc).isoformat()

    mac_tables = body.get("mac_tables", [])
    port_speeds = body.get("port_speeds", [])
    device_macs = body.get("device_macs", [])
    ip_port_probes = body.get("ip_port_probes", [])  # v3.6.13: TCP fingerprint
    bmc_candidates = body.get("bmc_candidates", [])  # v3.6.14: Redfish BMC auto-discovery

    # Build IP -> listening_ports map from probes
    ip_ports_map = {}
    for probe in ip_port_probes:
        pip = probe.get("ip", "")
        ports = probe.get("ports", []) or []
        if pip and ports:
            ip_ports_map[pip] = sorted(set(int(p) for p in ports if str(p).isdigit()))

    # Build IP -> BMC info map
    ip_bmc_map = {}
    for bmc in bmc_candidates:
        bip = bmc.get("ip", "")
        if bip and bmc.get("bmc_kind"):
            ip_bmc_map[bip] = {
                "bmc_kind": bmc.get("bmc_kind", ""),
                "redfish_version": bmc.get("redfish_version", ""),
                "oem_hint": bmc.get("oem_hint", ""),
            }

    # Store discovery data (replace old data for this client)
    await db.network_discovery.delete_many({"client_id": client_id})
    if mac_tables or port_speeds or device_macs or ip_port_probes or bmc_candidates:
        await db.network_discovery.insert_one({
            "client_id": client_id,
            "mac_tables": mac_tables,
            "port_speeds": port_speeds,
            "device_macs": device_macs,
            "ip_port_probes": ip_port_probes,
            "bmc_candidates": bmc_candidates,
            "updated_at": now_iso,
        })

    # Upsert BMC candidates into dedicated collection (for admin "Add server" UI)
    # Keep only non-managed BMCs so the admin sees real suggestions.
    # v3.6.17 PERF: bulk_write invece di N awaits separate.
    managed_ip_set_for_bmc = set()
    _mdev_for_bmc = await db.managed_devices.find({"client_id": client_id}, {"_id": 0, "ip": 1}).to_list(2000)
    for _md in _mdev_for_bmc:
        if _md.get("ip"):
            managed_ip_set_for_bmc.add(_md["ip"])
    bmc_ops = []
    from pymongo import UpdateOne
    for bmc in bmc_candidates:
        bip = bmc.get("ip", "")
        if not bip or not bmc.get("bmc_kind"):
            continue
        if bip in managed_ip_set_for_bmc:
            continue  # gia' censito
        bmc_ops.append(UpdateOne(
            {"client_id": client_id, "ip": bip},
            {"$set": {
                "client_id": client_id, "ip": bip,
                "bmc_kind": bmc.get("bmc_kind", ""),
                "redfish_version": bmc.get("redfish_version", ""),
                "oem_hint": bmc.get("oem_hint", ""),
                "server_header": bmc.get("server_header", ""),
                "last_seen": now_iso,
            }, "$setOnInsert": {"first_seen": now_iso, "dismissed": False}},
            upsert=True,
        ))
    if bmc_ops:
        await db.bmc_candidates.bulk_write(bmc_ops, ordered=False)
    # Drop BMC candidates not seen in last 24h or already managed
    if managed_ip_set_for_bmc:
        await db.bmc_candidates.delete_many({
            "client_id": client_id, "ip": {"$in": list(managed_ip_set_for_bmc)}
        })

    # Build MAC -> IP mapping from device_macs and managed devices
    device_mac_map = {}  # MAC -> IP mapping
    managed_ips = set()
    for dm in device_macs:
        ip = dm.get("ip", "")
        if ip:
            managed_ips.add(ip)
        for mac in dm.get("macs", []):
            if mac:
                device_mac_map[mac.upper()] = ip

    # Also build IP -> name mapping from managed devices
    managed_devices = await db.device_poll_status.find(
        {"client_id": client_id}, {"_id": 0, "device_ip": 1, "device_name": 1}
    ).to_list(500)
    managed_ip_names = {d["device_ip"]: d.get("device_name", "") for d in managed_devices}
    managed_ips.update(managed_ip_names.keys())

    # Build inferred connections AND discovered endpoints from MAC tables
    inferred_connections = []
    discovered_endpoints = []

    for mt in mac_tables:
        switch_ip = mt.get("switch_ip", "")
        for entry in mt.get("entries", []):
            mac = entry.get("mac", "").upper()
            port = entry.get("port", 0)
            resolved_ip = device_mac_map.get(mac, "")
            vlan = entry.get("vlan", "")

            if resolved_ip and resolved_ip != switch_ip:
                # Known device: create connection
                inferred_connections.append({
                    "from_ip": switch_ip,
                    "from_port": port,
                    "to_ip": resolved_ip,
                    "source": "mac_table",
                })
            # Store ALL MAC entries as discovered endpoints
            ep_ip = resolved_ip or entry.get("ip", "")
            ep_bmc = ip_bmc_map.get(ep_ip, {}) if ep_ip else {}
            discovered_endpoints.append({
                "client_id": client_id,
                "switch_ip": switch_ip,
                "port": port,
                "mac": mac,
                "ip": ep_ip,
                "vlan": vlan,
                "hostname": entry.get("hostname", ""),
                "is_managed": resolved_ip in managed_ips,
                "listening_ports": ip_ports_map.get(ep_ip, []),  # v3.6.13
                "bmc_kind": ep_bmc.get("bmc_kind", ""),  # v3.6.14: ilo/idrac/ipmi/xcc
                "bmc_version": ep_bmc.get("redfish_version", ""),
                "updated_at": now_iso,
            })

    # Store inferred connections
    await db.mac_connections.delete_many({"client_id": client_id})
    if inferred_connections:
        for conn in inferred_connections:
            conn["client_id"] = client_id
            conn["updated_at"] = now_iso
        await db.mac_connections.insert_many(inferred_connections)

    # Store ALL discovered endpoints (for full tree view)
    # BEFORE replacing, capture previous IP<->MAC bindings so we can detect changes.
    prev_endpoints = await db.discovered_endpoints.find(
        {"client_id": client_id}, {"_id": 0, "ip": 1, "mac": 1, "switch_ip": 1, "port": 1}
    ).to_list(10000)
    prev_ip_mac = {}  # ip -> set(mac)
    prev_mac_ip = {}  # mac -> ip
    for p in prev_endpoints:
        if p.get("ip") and p.get("mac"):
            prev_ip_mac.setdefault(p["ip"], set()).add(p["mac"].upper())
            prev_mac_ip[p["mac"].upper()] = p["ip"]

    await db.discovered_endpoints.delete_many({"client_id": client_id})
    if discovered_endpoints:
        await db.discovered_endpoints.insert_many(discovered_endpoints)

    # Aggancio MAC: i device gestiti in DHCP che cambiano IP vengono seguiti (niente alert "roam" per questi)
    followed_macs: set = set()
    try:
        from mac_follow import apply_mac_follow
        followed_macs = {c["mac"].upper() for c in await apply_mac_follow(client_id, discovered_endpoints, source="connector")}
    except Exception as _e_mf:
        logger.warning(f"mac_follow skip client={client_id}: {_e_mf}")

    # v3.7.1: Re-apply Datto RMM matching immediately after replacing discovered_endpoints.
    # Senza questo, il `datto_name` scritto dall'ultimo sync Datto viene perso ad ogni
    # polling del connector (~60s), dando l'illusione che il matching "scompaia".
    try:
        from pymongo import UpdateOne
        datto_devs = await db.datto_devices.find(
            {"client_id": client_id},
            {"_id": 0, "uid": 1, "name": 1, "mac_list": 1, "ip_list": 1},
        ).to_list(20000)
        if datto_devs:
            mac_to_dev: dict = {}
            ip_to_dev: dict = {}
            for d in datto_devs:
                for m in d.get("mac_list") or []:
                    if m:
                        mac_to_dev.setdefault(m.upper(), d)
                for ip in d.get("ip_list") or []:
                    if ip:
                        ip_to_dev.setdefault(ip, d)
            ops_dm = []
            matched_uids: set = set()
            now_dm = datetime.now(timezone.utc).isoformat()
            for ep in discovered_endpoints:
                ep_mac = (ep.get("mac") or "").upper()
                ep_ip = ep.get("ip") or ""
                d = mac_to_dev.get(ep_mac) if ep_mac else None
                match_type = "mac" if d else None
                if not d and ep_ip:
                    d = ip_to_dev.get(ep_ip)
                    match_type = "ip" if d else None
                if d:
                    matched_uids.add(d["uid"])
                    ops_dm.append(UpdateOne(
                        {"client_id": client_id, "switch_ip": ep["switch_ip"],
                         "port": ep["port"], "mac": ep["mac"]},
                        {"$set": {"datto_name": d["name"], "datto_match": match_type,
                                  "datto_matched_at": now_dm}},
                    ))
            if ops_dm:
                await db.discovered_endpoints.bulk_write(ops_dm, ordered=False)

            # Match anche su managed_devices (switch, firewall, UPS gestiti dal Center)
            managed_list = await db.managed_devices.find(
                {"client_id": client_id},
                {"_id": 0, "id": 1, "ip_address": 1, "mac_address": 1},
            ).to_list(5000)
            md_ops_dm = []
            for md in managed_list:
                ip = md.get("ip_address") or ""
                mac = (md.get("mac_address") or "").upper()
                d = None
                mt = None
                if mac and mac in mac_to_dev:
                    d, mt = mac_to_dev[mac], "mac"
                elif ip and ip in ip_to_dev:
                    d, mt = ip_to_dev[ip], "ip"
                if d:
                    matched_uids.add(d["uid"])
                    md_ops_dm.append(UpdateOne(
                        {"id": md["id"]},
                        {"$set": {
                            "datto_name": d["name"],
                            "datto_match": mt,
                            "datto_matched_at": now_dm,
                        }},
                    ))
            if md_ops_dm:
                await db.managed_devices.bulk_write(md_ops_dm, ordered=False)

            if matched_uids:
                await db.datto_devices.update_many(
                    {"client_id": client_id, "uid": {"$in": list(matched_uids)}},
                    {"$set": {"matched": True, "matched_at": now_dm}},
                )
                await db.datto_client_links.update_one(
                    {"client_id": client_id},
                    {"$set": {"matched_count": len(matched_uids)}},
                )
    except Exception as _e_dm:
        logger.warning(f"datto re-match after discovery failed: {type(_e_dm).__name__}: {_e_dm}")

    # Detect IP/MAC binding changes (possible spoofing / device replacement / roaming)
    curr_ip_mac = {}
    curr_mac_ip = {}
    for e in discovered_endpoints:
        if e.get("ip") and e.get("mac"):
            curr_ip_mac.setdefault(e["ip"], set()).add(e["mac"].upper())
            curr_mac_ip[e["mac"].upper()] = e["ip"]

    identity_alerts = []
    now_iso_alerts = datetime.now(timezone.utc).isoformat()

    # Case A: same IP, different MAC(s) (ARP spoofing, device replaced)
    for ip, new_macs in curr_ip_mac.items():
        old_macs = prev_ip_mac.get(ip, set())
        if old_macs and not old_macs.intersection(new_macs):
            identity_alerts.append({
                "severity": "critical",
                "title": f"IP con MAC CAMBIATO: {ip}",
                "message": f"L'IP {ip} ora risponde con un MAC diverso. Prima: {', '.join(sorted(old_macs))[:80]}. Ora: {', '.join(sorted(new_macs))[:80]}. Possibile ARP spoofing o sostituzione HW.",
                "device_ip": ip,
                "source_type": "security_ip_mac_change",
            })

    # Case B: same MAC, different IP (DHCP reassignment or device moved, lower severity)
    for mac, new_ip in curr_mac_ip.items():
        old_ip = prev_mac_ip.get(mac)
        if old_ip and old_ip != new_ip and mac not in followed_macs:
            # Only alert for managed/known devices to avoid spam from dynamic clients
            if old_ip in managed_ips or new_ip in managed_ips:
                identity_alerts.append({
                    "severity": "high",
                    "title": f"Dispositivo {mac} cambiato IP: {old_ip} → {new_ip}",
                    "message": f"Il MAC {mac} è stato visto prima su {old_ip} e ora su {new_ip}. DHCP lease cambiato o dispositivo spostato.",
                    "device_ip": new_ip,
                    "source_type": "security_mac_ip_roam",
                })

    # Insert identity alerts (dedup)
    for a in identity_alerts:
        existing = await db.alerts.find_one({
            "client_id": client_id, "title": a["title"], "status": "active"
        })
        if not existing:
            _conn2_alert = {
                "id": str(uuid.uuid4()),
                "client_id": client_id,
                "device_ip": a["device_ip"],
                "device_name": managed_ip_names.get(a["device_ip"], a["device_ip"]),
                "device_type": "network",
                "severity": a["severity"],
                "source_type": a["source_type"],
                "title": a["title"],
                "message": a["message"],
                "status": "active",
                "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None,
                "created_at": now_iso_alerts,
            }
            await insert_alert_if_emit(db, _conn2_alert)
            try:
                import webpush as _wp
                await _wp.notify_new_alert(db, _conn2_alert)
            except Exception:
                pass

    # Store high-speed port info
    await db.port_speeds.delete_many({"client_id": client_id})
    if port_speeds:
        for ps in port_speeds:
            ps["client_id"] = client_id
            ps["updated_at"] = now_iso
        await db.port_speeds.insert_many(port_speeds)

    # ==================================================================
    # v3.6.21: Device Movement Tracking & Anomaly Detection
    # Per ogni endpoint ricevuto, mantieni un histogram (client_id, mac) ->
    # {(switch_ip, port): count}. Se il MAC viene visto su una porta diversa
    # dalla "home" stabilita (count >= NORMAL_THRESHOLD) -> genera alert.
    # ==================================================================
    NORMAL_THRESHOLD = 50  # quanti hit servono per "stabilire" una home
    movement_alerts: list[dict] = []
    if discovered_endpoints:
        from pymongo import UpdateOne
        history_ops = []
        # Mappa MAC -> nome managed (per label nell'alert)
        mac_to_name: dict[str, str] = {}
        for ep in discovered_endpoints:
            mac = (ep.get("mac") or "").upper()
            if not mac:
                continue
            name = (
                ep.get("datto_name") or ep.get("manual_binding_name")
                or ep.get("hostname") or mac
            )
            mac_to_name[mac] = name
            switch_ip = ep.get("switch_ip", "")
            port = ep.get("port", "")
            if not switch_ip or port == "":
                continue
            loc_key = f"{switch_ip}|{port}"
            history_ops.append(UpdateOne(
                {"client_id": client_id, "mac": mac},
                {"$set": {
                    "client_id": client_id, "mac": mac,
                    "current_location": {"switch_ip": switch_ip, "port": port},
                    "last_seen": now_iso,
                    "device_name": name,
                }, "$inc": {f"locations.{loc_key}": 1}},
                upsert=True,
            ))
        if history_ops:
            await db.device_port_history.bulk_write(history_ops, ordered=False)

        # Detect movement anomalies: per ciascun MAC trova la location TOP
        # e confronta con current. Se differenti AND TOP ha >= THRESHOLD -> alert.
        history_docs = await db.device_port_history.find(
            {"client_id": client_id, "mac": {"$in": list(mac_to_name.keys())}},
            {"_id": 0},
        ).to_list(50000)
        for h in history_docs:
            locs = h.get("locations", {}) or {}
            cur = h.get("current_location", {}) or {}
            cur_key = f"{cur.get('switch_ip','')}|{cur.get('port','')}"
            if not cur_key or cur_key == "|":
                continue
            # Top location escluse current
            top_key, top_count = None, 0
            for k, c in locs.items():
                c = (c.get("count") or 0) if isinstance(c, dict) else (c or 0)
                if c > top_count:
                    top_key, top_count = k, c
            if not top_key or top_count < NORMAL_THRESHOLD or top_key == cur_key:
                continue
            # Movement detected: solo se non gia' alertato per stessa coppia
            already = await db.alerts.find_one({
                "client_id": client_id, "kind": "device_moved",
                "mac": h["mac"], "from_location": top_key, "to_location": cur_key,
                "status": "active",
            }, {"_id": 0, "id": 1})
            if already:
                continue
            top_sw, top_pt = top_key.split("|", 1)
            cur_sw, cur_pt = cur_key.split("|", 1)
            mv_alert = {
                "id": str(uuid.uuid4()),
                "client_id": client_id, "kind": "device_moved",
                "mac": h["mac"], "device_name": h.get("device_name") or h["mac"],
                "from_location": top_key, "to_location": cur_key,
                "from_switch": top_sw, "from_port": top_pt,
                "to_switch": cur_sw, "to_port": cur_pt,
                "device_ip": cur_sw,  # alert points to the switch where the device is now
                "device_type": "endpoint",
                "severity": "warning",
                "source_type": "movement_anomaly",
                "title": "Spostamento dispositivo rilevato",
                "message": (
                    f"{h.get('device_name') or h['mac']} (MAC {h['mac']}) e' stato visto "
                    f"sulla porta {cur_pt} dello switch {cur_sw}, ma di solito e' su "
                    f"{top_pt} dello switch {top_sw} (visto {top_count} volte)."
                ),
                "status": "active",
                "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None,
                "created_at": now_iso,
            }
            await insert_alert_if_emit(db, mv_alert)
            movement_alerts.append(mv_alert)
            try:
                import webpush as _wp_mv
                await _wp_mv.notify_new_alert(db, mv_alert)
            except Exception:
                pass

    total_mac = sum(len(mt.get("entries", [])) for mt in mac_tables)
    logger.info(f"Network discovery for {client_id}: {total_mac} MAC entries, {len(inferred_connections)} connections, {len(discovered_endpoints)} endpoints, {len(port_speeds)} speed reports, {len(movement_alerts)} movement anomalies")
    return {
        "status": "ok",
        "mac_entries": total_mac,
        "inferred_connections": len(inferred_connections),
        "discovered_endpoints": len(discovered_endpoints),
        "port_speed_reports": len(port_speeds),
    }


@router.post("/maintenance/backfill-client-id")
async def backfill_orphan_records(current_user: dict = Depends(get_current_user)):
    """
    Find records without client_id (alerts, device_poll_status, vault credentials)
    and assign them to the correct client by resolving their device_ip.
    Safe idempotent operation for admins.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Solo admin")

    # Build an IP -> client_id mapping from all authoritative sources
    ip_to_client = {}
    async for md in db.managed_devices.find({}, {"_id": 0, "ip": 1, "client_id": 1}):
        if md.get("ip") and md.get("client_id"):
            ip_to_client[md["ip"]] = md["client_id"]
    async for ps in db.device_poll_status.find({"client_id": {"$ne": None}}, {"_id": 0, "device_ip": 1, "client_id": 1}):
        if ps.get("device_ip") and ps.get("client_id") and ps["device_ip"] not in ip_to_client:
            ip_to_client[ps["device_ip"]] = ps["client_id"]
    async for ep in db.discovered_endpoints.find({}, {"_id": 0, "ip": 1, "client_id": 1}):
        if ep.get("ip") and ep.get("client_id") and ep["ip"] not in ip_to_client:
            ip_to_client[ep["ip"]] = ep["client_id"]

    # If single-client installation, fall back to that client for everything
    all_clients = await db.clients.find({}, {"_id": 0, "id": 1}).to_list(50)
    single_client_id = all_clients[0]["id"] if len(all_clients) == 1 else None

    stats = {"alerts_fixed": 0, "poll_status_fixed": 0, "credentials_fixed": 0, "orphans_remaining": 0}

    async for a in db.alerts.find({"$or": [{"client_id": None}, {"client_id": ""}, {"client_id": {"$exists": False}}]}, {"_id": 0, "id": 1, "device_ip": 1}):
        new_cid = ip_to_client.get(a.get("device_ip")) or single_client_id
        if new_cid:
            await db.alerts.update_one({"id": a["id"]}, {"$set": {"client_id": new_cid}})
            stats["alerts_fixed"] += 1
        else:
            stats["orphans_remaining"] += 1

    async for ps in db.device_poll_status.find({"$or": [{"client_id": None}, {"client_id": ""}, {"client_id": {"$exists": False}}]}, {"_id": 0, "device_ip": 1}):
        new_cid = ip_to_client.get(ps.get("device_ip")) or single_client_id
        if new_cid:
            await db.device_poll_status.update_one({"device_ip": ps["device_ip"]}, {"$set": {"client_id": new_cid}})
            stats["poll_status_fixed"] += 1

    async for c in db.device_credentials.find({"$or": [{"client_id": None}, {"client_id": ""}, {"client_id": {"$exists": False}}]}, {"_id": 0, "id": 1, "device_ip": 1}):
        new_cid = ip_to_client.get(c.get("device_ip")) or single_client_id
        if new_cid:
            await db.device_credentials.update_one({"id": c["id"]}, {"$set": {"client_id": new_cid}})
            stats["credentials_fixed"] += 1

    return {
        "status": "ok",
        "message": f"Backfill completato: {stats['alerts_fixed']} alert, {stats['poll_status_fixed']} device, {stats['credentials_fixed']} credenziali aggiornate.",
        **stats,
    }


# ==================== BMC CANDIDATES (v3.6.14) ====================
# Redfish/BMC auto-discovery: il connector trova iLO/iDRAC/IPMI/XCC sulla rete
# e li propone come nuovi device da censire (con un click lato UI).

@router.get("/bmc-candidates")
async def list_bmc_candidates(
    client_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Lista dei BMC scoperti dal connector e non ancora censiti/scartati."""
    q = {"dismissed": {"$ne": True}}
    if client_id:
        q["client_id"] = client_id
    items = await db.bmc_candidates.find(q, {"_id": 0}).sort("last_seen", -1).to_list(500)
    # Enrich with switch_ip/port if available from discovered_endpoints
    ips = [i.get("ip") for i in items if i.get("ip")]
    ep_map: dict = {}
    if ips:
        async for e in db.discovered_endpoints.find(
            {"ip": {"$in": ips}},
            {"_id": 0, "ip": 1, "switch_ip": 1, "port": 1, "mac": 1, "vlan": 1},
        ):
            ep_map[e["ip"]] = e
    for i in items:
        ep = ep_map.get(i.get("ip"), {})
        i["switch_ip"] = ep.get("switch_ip", "")
        i["switch_port"] = ep.get("port", "")
        i["mac"] = ep.get("mac", "")
        i["vlan"] = ep.get("vlan", "")
    return {"items": items, "count": len(items)}


# ==================== DEVICE MOVEMENT ANOMALIES (v3.6.21) ====================
# Endpoint per dashboard "Spostamenti recenti" sulla SecurityPage o ClientOverview.

@router.get("/security/device-movements")
async def list_device_movements(
    client_id: str | None = None,
    days: int = 7,
    current_user: dict = Depends(get_current_user),
):
    """Lista alert di movimento dispositivi negli ultimi N giorni (default 7)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 90)))).isoformat()
    q: dict = {"kind": "device_moved", "created_at": {"$gte": cutoff}}
    if client_id:
        q["client_id"] = client_id
    items = await db.alerts.find(q, {"_id": 0}).sort("created_at", -1).limit(500).to_list(500)
    active = sum(1 for a in items if a.get("status") == "active")
    return {"items": items, "count": len(items), "active": active, "days_window": days}


@router.get("/security/device-history/{client_id}/{mac}")
async def get_device_port_history(
    client_id: str, mac: str,
    current_user: dict = Depends(get_current_user),
):
    """Ritorna l'histogram delle location storiche di un MAC (per debug/forensics)."""
    mac_norm = mac.upper().strip()
    h = await db.device_port_history.find_one(
        {"client_id": client_id, "mac": mac_norm}, {"_id": 0}
    )
    if not h:
        raise HTTPException(status_code=404, detail="MAC non tracciato")
    locations = h.get("locations", {}) or {}
    sorted_locs = sorted(
        [{"location": k, "count": v, "switch_ip": k.split("|", 1)[0],
          "port": k.split("|", 1)[1] if "|" in k else ""} for k, v in locations.items()],
        key=lambda x: -x["count"],
    )
    return {
        "client_id": client_id, "mac": mac_norm,
        "device_name": h.get("device_name", ""),
        "current_location": h.get("current_location"),
        "last_seen": h.get("last_seen"),
        "locations": sorted_locs,
        "total_observations": sum(locations.values()),
    }


@router.post("/bmc-candidates/{client_id}/{ip}/dismiss")
async def dismiss_bmc_candidate(
    client_id: str, ip: str,
    current_user: dict = Depends(get_current_user),
):
    """Nascondi un BMC candidato (non proporlo piu' nella UI)."""
    r = await db.bmc_candidates.update_one(
        {"client_id": client_id, "ip": ip},
        {"$set": {"dismissed": True, "dismissed_at": datetime.now(timezone.utc).isoformat(),
                  "dismissed_by": current_user.get("email", "")}},
    )
    if r.matched_count == 0:
        raise HTTPException(status_code=404, detail="Candidate non trovato")
    return {"status": "ok"}


@router.post("/bmc-candidates/{client_id}/{ip}/import")
async def import_bmc_candidate(
    client_id: str, ip: str,
    current_user: dict = Depends(get_current_user),
):
    """Importa un BMC candidato come managed device (Redfish-enabled).
    Crea un record in db.devices con device_type='server' e redfish_enabled=True.
    Le credenziali vanno aggiunte in un secondo step dal Vault.
    """
    cand = await db.bmc_candidates.find_one({"client_id": client_id, "ip": ip}, {"_id": 0})
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate non trovato")
    client = await db.clients.find_one({"id": client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=404, detail="Client non trovato")
    # Nome suggerito dal vendor BMC
    bmc_kind = cand.get("bmc_kind", "")
    kind_label = {
        "ilo": "HPE iLO", "idrac": "Dell iDRAC", "ipmi": "Supermicro IPMI",
        "xcc": "Lenovo XCC", "redfish_generic": "Redfish BMC",
    }.get(bmc_kind, "BMC")
    device_name = f"{kind_label} {ip}"
    # Skip se gia' esiste
    existing = await db.devices.find_one({"client_id": client_id, "ip_address": ip}, {"_id": 0})
    if existing:
        # Marca come imported cosi' sparisce dalla lista
        await db.bmc_candidates.update_one(
            {"client_id": client_id, "ip": ip},
            {"$set": {"dismissed": True, "imported_as": existing.get("id"),
                      "dismissed_at": datetime.now(timezone.utc).isoformat()}},
        )
        return {"status": "already_exists", "device_id": existing.get("id")}
    device_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    await db.devices.insert_one({
        "id": device_id,
        "client_id": client_id,
        "name": device_name,
        "device_type": "server",
        "ip_address": ip,
        "hostname": "",
        "location": "",
        "status": "active",
        "redfish_enabled": True,
        "last_poll": None,
        "health_status": None,
        "created_at": now,
        "created_via": "bmc_auto_discovery",
        "bmc_kind": bmc_kind,
        "bmc_redfish_version": cand.get("redfish_version", ""),
    })
    await db.bmc_candidates.update_one(
        {"client_id": client_id, "ip": ip},
        {"$set": {"dismissed": True, "imported_as": device_id, "dismissed_at": now,
                  "dismissed_by": current_user.get("email", "")}},
    )
    try:
        await audit_logger.log(
            AuditAction.CREATE_DEVICE, user_id=current_user["id"], user_email=current_user["email"],
            resource_type="device", resource_id=device_id,
            details={"name": device_name, "type": "server", "source": "bmc_auto_discovery",
                     "bmc_kind": bmc_kind, "ip": ip},
        )
    except Exception:
        pass
    return {"status": "imported", "device_id": device_id, "name": device_name}


# ============================================================================
# v3.8.21 — ADMIN CLEANUP ENDPOINT
# Permette di rimuovere in massa i dispositivi/endpoint/alert auto-aggiunti
# dallo Scanner in una finestra temporale. Idempotente: si puo' eseguire piu'
# volte senza danni. Default dry-run: deve essere chiamato con `confirm=True`
# per cancellare davvero. Solo admin.
# ============================================================================
@router.post("/admin/cleanup-scanner-rogue-devices")
async def cleanup_scanner_rogue_devices(
    payload: dict,
    current_user: dict = Depends(get_current_user),
):
    """Cleanup retroattivo dei device/endpoint/alert auto-aggiunti dallo Scanner.

    Body JSON:
      - since_iso (str, default: 24h fa): ISO timestamp; cancella documenti con
        auto_added_at/last_seen_at/created_at >= since_iso
      - client_id (str, optional): se presente limita al singolo cliente
      - confirm (bool, default false): se False fa solo dry-run (count); se True cancella

    Risposta: count per ogni collezione + dry_run flag.
    """
    if current_user.get("role") not in ["admin", "security_admin"]:
        raise HTTPException(status_code=403, detail="Admin role required")
    since_iso = payload.get("since_iso") or (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    client_id = payload.get("client_id")
    confirm = bool(payload.get("confirm", False))

    base_filter_md = {"source": "connector-scanner"}
    base_filter_de = {"source_connector_mode": "scanner"}
    base_filter_al = {"category": "discovery"}
    if client_id:
        base_filter_md["client_id"] = client_id
        base_filter_de["client_id"] = client_id
        base_filter_al["client_id"] = client_id

    md_filter = {**base_filter_md, "$or": [
        {"auto_added_at": {"$gte": since_iso}},
        {"created_at": {"$gte": since_iso}},
    ]}
    de_filter = {**base_filter_de, "last_seen_at": {"$gte": since_iso}}
    al_filter = {**base_filter_al, "created_at": {"$gte": since_iso}}

    md_count = await db.managed_devices.count_documents(md_filter)
    de_count = await db.discovered_endpoints.count_documents(de_filter)
    al_count = await db.alerts.count_documents(al_filter)

    if not confirm:
        return {
            "dry_run": True,
            "since_iso": since_iso,
            "client_id": client_id,
            "would_delete": {
                "managed_devices": md_count,
                "discovered_endpoints": de_count,
                "alerts": al_count,
                "total": md_count + de_count + al_count,
            },
            "hint": "Re-invia con confirm=true per cancellare davvero.",
        }

    md_res = await db.managed_devices.delete_many(md_filter)
    de_res = await db.discovered_endpoints.delete_many(de_filter)
    al_res = await db.alerts.delete_many(al_filter)

    try:
        await audit_logger.log(
            AuditAction.DELETE_DEVICE,
            user_id=current_user["id"], user_email=current_user["email"],
            resource_type="scanner_rogue_cleanup", resource_id="bulk",
            details={
                "since_iso": since_iso, "client_id": client_id,
                "deleted_managed_devices": md_res.deleted_count,
                "deleted_discovered_endpoints": de_res.deleted_count,
                "deleted_alerts": al_res.deleted_count,
            },
        )
    except Exception:
        pass

    logger.warning(
        f"[CLEANUP-SCANNER-ROGUE] admin={current_user.get('email')} since={since_iso} "
        f"client_id={client_id or 'ALL'} "
        f"md={md_res.deleted_count} de={de_res.deleted_count} al={al_res.deleted_count}"
    )
    return {
        "dry_run": False,
        "since_iso": since_iso,
        "client_id": client_id,
        "deleted": {
            "managed_devices": md_res.deleted_count,
            "discovered_endpoints": de_res.deleted_count,
            "alerts": al_res.deleted_count,
            "total": md_res.deleted_count + de_res.deleted_count + al_res.deleted_count,
        },
    }
