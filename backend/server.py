"""
NOC Alert Command Center - Main Server
Enterprise-grade security with AES-256-GCM, Argon2id, 2FA, Rate Limiting, and Audit Logging

Refactored: Routes are now in /app/backend/routes/
"""
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from slowapi.errors import RateLimitExceeded
from slowapi import _rate_limit_exceeded_handler
import os
import logging
import jwt
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Load .env BEFORE local imports (security.py needs ENCRYPTION_KEY)
ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Core dependencies
from database import db, mongo_client
from deps import (
    limiter, manager, redfish_poller,
    JWT_SECRET, JWT_ALGORITHM
)

# Create the main app
app = FastAPI(
    title="NOC Alert Command Center API",
    description="Enterprise-grade alert management system with military-grade security",
    version="2.0.0"
)

# Add rate limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# ==================== SECURITY HEADERS MIDDLEWARE ====================

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add enterprise security headers to all responses.

    Exception: /api/web-proxy/live/* (Web Console iframe) needs to be embeddable
    inside the ARGUS app iframe, so X-Frame-Options and CSP frame-ancestors are
    explicitly relaxed for these paths only.
    """
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        path = request.url.path or ""
        is_web_console_live = path.startswith("/api/web-proxy/live/")

        # X-Frame-Options: DENY bloccherebbe l'iframe Web Console.
        # Per il proxy LIVE permettiamo SAMEORIGIN (iframe dentro argus.86bit.it).
        response.headers["X-Frame-Options"] = "SAMEORIGIN" if is_web_console_live else "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"

        if is_web_console_live:
            # CSP rilassata per iframe: permette script/style inline del device remoto,
            # frame-ancestors 'self' (solo dentro ARGUS). NIENTE upgrade-insecure-requests
            # perche' il content proxato passa gia' via HTTPS.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
                "style-src 'self' 'unsafe-inline' data:; "
                "img-src 'self' data: blob: https: http:; "
                "font-src 'self' data: https: http:; "
                "connect-src 'self' https: http: wss: ws:; "
                "frame-src 'self' data: blob:; "
                "frame-ancestors 'self';"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob: https:; "
                "font-src 'self' data: https:; "
                "connect-src 'self' wss: ws: https:; "
                "frame-ancestors 'none';"
            )
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        # Cache Control differenziato
        if is_web_console_live:
            # La Web Console LIVE imposta gia' i propri header Cache-Control nella route.
            # Non sovrascriverli qui.
            pass
        elif request.url.path.startswith("/api/auth") or request.url.path.startswith("/api/admin"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            response.headers["Pragma"] = "no-cache"
        elif request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "private, max-age=0"
        return response


# ==================== WEBSOCKET ====================

@app.websocket("/ws/alerts")
async def websocket_alerts(websocket: WebSocket):
    token = websocket.query_params.get("token")
    if token:
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            if payload.get("requires_2fa"):
                await websocket.close(code=4001, reason="2FA required")
                return
        except jwt.InvalidTokenError:
            await websocket.close(code=4001, reason="Invalid token")
            return
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)

# ==================== WEBHOOK ROUTES ====================

import subprocess
import hmac as _hmac
from fastapi import Depends, HTTPException
import deploy_status as _deploy_status
from deps import get_current_user as _deploy_current_user


def _webhook_token_ok(token) -> bool:
    """Token del webhook di deploy: nessun default, confronto a tempo costante. 503 se WEBHOOK_SECRET manca."""
    secret = os.environ.get("WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="WEBHOOK_SECRET non configurato nel backend .env")
    return _hmac.compare_digest(str(token or ""), secret)


@app.post("/api/webhooks/github-deploy")
async def github_webhook_deploy(request: Request):
    token = request.query_params.get("token")
    if not _webhook_token_ok(token):
        return Response(content='{"detail":"Invalid or missing webhook token"}', status_code=403, media_type="application/json")
    
    # Run the deployment bash script in a detached background process so it doesn't block
    script_path = "/home/arslan/86NOCConnectorCenter/deploy.sh"
    try:
        subprocess.Popen(["/bin/bash", script_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"message": "Deployment script started in the background"}
    except Exception as e:
        logger.error(f"Failed to start deploy script: {e}")
        return Response(content='{"detail":"Internal Server Error starting script"}', status_code=500, media_type="application/json")


@app.get("/api/webhooks/github-deploy/status")
async def github_deploy_status(request: Request):
    """deploy_status.json (commit, ora, step, esito) per GitHub Actions: protetto dallo stesso token."""
    if not _webhook_token_ok(request.query_params.get("token")):
        return Response(content='{"detail":"Invalid or missing webhook token"}', status_code=403, media_type="application/json")
    return {"deploy_status": _deploy_status.read_status(), "running_commit": _deploy_status.BOOT_COMMIT,
            "started_at": _deploy_status.STARTED_AT}


@app.post("/api/webhooks/github-deploy/report")
async def github_deploy_report(request: Request):
    """Chiamato da deploy.sh quando uno step fallisce: alert HIGH al NOC (letto da deploy_status.json)."""
    if not _webhook_token_ok(request.headers.get("X-Deploy-Token")):
        return Response(content='{"detail":"Invalid or missing webhook token"}', status_code=403, media_type="application/json")
    return {"alert_sent": await _deploy_status.alert_if_failed(db)}


@app.get("/api/version")
async def running_version():
    """Commit git in esecuzione (letto all'avvio del backend) e ora di avvio del processo."""
    return {"commit": _deploy_status.BOOT_COMMIT, "started_at": _deploy_status.STARTED_AT}

from fastapi.responses import HTMLResponse

@app.get("/api/webhooks/github-deploy-logs")
async def github_deploy_logs(current_user: dict = Depends(_deploy_current_user)):
    if (current_user.get("role") or "").lower() not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="admin only")
    log_path = "/home/arslan/86NOCConnectorCenter/deploy.log"
    content = "Log file not found."
    if os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            content = f"Error reading log: {e}"
            
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>Deploy Logs</title>
        <meta http-equiv="refresh" content="3">
        <style>
            body {{ background-color: #1e1e1e; color: #00ff00; font-family: monospace; padding: 20px; }}
            pre {{ white-space: pre-wrap; word-wrap: break-word; }}
        </style>
        <script>
            window.onload = function() {{
                window.scrollTo(0, document.body.scrollHeight);
            }}
        </script>
    </head>
    <body>
        <h2>Deployment Logs (auto-refreshing)</h2>
        <pre>{content}</pre>
    </body>
    </html>
    """
    return HTMLResponse(content=html)

# ==================== ROOT ROUTES ====================

import hashlib

@app.get("/ping")
async def ping():
    hasher = hashlib.md5()
    # Walk through the ROOT_DIR to compute the checksum of all project files
    for root_dir, dirs, files in os.walk(ROOT_DIR):
        # Exclude common cache and version control directories to avoid unstable checksums
        dirs[:] = [d for d in dirs if d not in ('.git', '__pycache__', 'venv', 'env', 'node_modules', '.pytest_cache')]
        for file in sorted(files):
            filepath = os.path.join(root_dir, file)
            try:
                with open(filepath, 'rb') as f:
                    hasher.update(f.read())
            except Exception:
                pass
    
    return {
        "message": "pong",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checksum": hasher.hexdigest()
    }

@app.get("/api/")
async def root():
    return {
        "message": "NOC Alert Command Center API",
        "version": "2.0.0",
        "security": "Enterprise-grade (AES-256-GCM, Argon2id, 2FA)"
    }

@app.get("/api/health")
@limiter.limit("120/minute")
async def health(request: Request):
    """BLOCCO 1a: pubblico, per UptimeRobot (parola chiave "ok":true). 503 se DB o Alert Engine fermi."""
    import health as _health
    from fastapi.responses import JSONResponse
    h = await _health.compute(db)
    return JSONResponse(h, status_code=200 if h["ok"] else 503)


@app.get("/api/health/detailed")
async def health_detailed():
    """Health check avanzato con metriche sistema per monitoring infrastruttura."""
    import psutil
    import time

    start = time.monotonic()

    # MongoDB check
    mongo_ok = False
    mongo_latency = None
    try:
        t0 = time.monotonic()
        await db.command("ping")
        mongo_latency = round((time.monotonic() - t0) * 1000, 1)
        mongo_ok = True
    except Exception:
        pass

    # System metrics
    cpu_pct = psutil.cpu_percent(interval=0.1)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")

    # Collection stats
    try:
        col_count = len(await db.list_collection_names())
    except Exception:
        col_count = 0

    # Worker info
    import os
    worker_pid = os.getpid()

    elapsed = round((time.monotonic() - start) * 1000, 1)

    return {
        "status": "healthy" if mongo_ok else "degraded",
        "response_ms": elapsed,
        "mongodb": {
            "connected": mongo_ok,
            "latency_ms": mongo_latency,
            "collections": col_count,
        },
        "system": {
            "cpu_percent": cpu_pct,
            "memory_used_mb": round(mem.used / 1024 / 1024),
            "memory_total_mb": round(mem.total / 1024 / 1024),
            "memory_percent": mem.percent,
            "disk_used_gb": round(disk.used / 1024 / 1024 / 1024, 1),
            "disk_total_gb": round(disk.total / 1024 / 1024 / 1024, 1),
            "disk_percent": round(disk.percent, 1),
        },
        "worker": {
            "pid": worker_pid,
        },
    }


# ==================== INCLUDE ALL ROUTE MODULES ====================

from routes.auth import router as auth_router
from routes.webauthn_routes import router as webauthn_router
from routes.admin import router as admin_router
from routes.clients import router as clients_router
from routes.devices import router as devices_router
from routes.situation import router as situation_router
from routes.diagnosis_catalog import router as diagnosis_catalog_router
from routes.cmdb_entities import router as cmdb_entities_router
from routes.alerts import router as alerts_router
from routes.audit_routes import router as audit_router
from routes.vault import router as vault_router
from routes.redfish_routes import router as redfish_router
from routes.settings import router as settings_router
from routes.ingestion import router as ingestion_router
from routes.connector import router as connector_router
from routes.preview_releases import router as preview_releases_router
from routes.install_setup import router as install_setup_router
from routes.discovery import router as discovery_router
from routes.web_proxy import router as web_proxy_router
from routes.web_console_live import router as web_console_live_router
from routes.web_console_enterprise import router as web_console_enterprise_router
from routes.cmdb import router as cmdb_router
from routes.runbooks import router as runbooks_router
from routes.sla import router as sla_router
from routes.customer_portal import router as customer_portal_router
from routes.itsm import router as itsm_router
from routes.topology import router as topology_router
from routes.metrics import router as metrics_router
from routes.reports import router as reports_router
from routes.inventory import router as inventory_router
from routes.incidents import router as incidents_router
from routes.port_monitor import router as port_monitor_router
from routes.public_dashboard import router as public_dashboard_router
from routes.notification_config import router as notification_config_router
from routes.printers import router as printers_router
from routes.printer_discovery import router as printer_discovery_router
from routes.printer_advanced import router as printer_advanced_router
from routes.tv_dashboard import router as tv_dashboard_router, admin_router as tv_keys_router
from routes.ai_status import router as ai_status_router
from routes.system_status import router as system_status_router
from routes.backup_settings import router as backup_settings_router
from routes.telegram_bot import router as telegram_bot_router
from routes.vulnerability import router as vulnerability_router
from routes.advanced_features import router as advanced_features_router
from routes.backup import router as backup_router
from routes.soc_ai import router as soc_ai_router
from routes.security_status import router as security_status_router
from routes.security_advanced import router as security_advanced_router
from routes.external_monitor import router as external_monitor_router
from routes.wan_advanced import router as wan_advanced_router
from routes.server_intelligence import router as server_intel_router
from routes.push import router as push_router
from routes.oncall import router as oncall_router
from routes.escalation import router as escalation_router
from routes.alert_engine import router as alert_engine_router
from routes.app_version import router as app_version_router
from routes.overview import router as overview_router
from routes.remediation import router as remediation_router
from routes.lifecycle import router as lifecycle_router
from routes.intelligence import router as intelligence_router
from routes.auto_dispatch import router as auto_dispatch_router
from routes.firmware_catalog import router as firmware_catalog_router
from routes.web_console_v4 import router as web_console_v4_router
from routes.device_profiles import router as device_profiles_router
from routes.connector_settings import router as connector_settings_router
from routes.hornetsecurity_backup import router as hornetsecurity_backup_router
from routes.hornetsecurity_vmbackup import router as hornetsecurity_vmbackup_router
from routes.datto_rmm import router as datto_rmm_router
from routes.zyxel_nebula import router as zyxel_nebula_router
from routes.security_admin import router as security_admin_router
from routes.agent_ws import router as agent_ws_router  # 86NocAgent v4 WS+control plane
from routes.github_deploy import router as github_deploy_router  # Auto-deploy webhook
from routes.lan_scanner import router as lan_scanner_router  # Scanner LAN via WS
from routes.freshness_audit import router as freshness_audit_router  # Audit pipeline telemetria
from routes.snmp_diagnostics import router as snmp_diagnostics_router  # Diagnosi SNMP per device

app.include_router(auth_router)
app.include_router(webauthn_router)
app.include_router(admin_router)
app.include_router(clients_router)
app.include_router(devices_router)
app.include_router(situation_router)
app.include_router(diagnosis_catalog_router)
app.include_router(cmdb_entities_router)
app.include_router(alerts_router)
app.include_router(audit_router)
app.include_router(vault_router)
app.include_router(redfish_router)
app.include_router(settings_router)
app.include_router(ingestion_router)
app.include_router(connector_router)
app.include_router(preview_releases_router)  # TEMP: mirror download Connector pre-release per GitHub Release
app.include_router(install_setup_router)     # ZIP setup.exe pre-configurato per nuovo cliente (no PowerShell)
app.include_router(agent_ws_router)  # 86NocAgent v4
app.include_router(github_deploy_router)  # Auto-deploy webhook GitHub
app.include_router(lan_scanner_router)  # Scanner LAN on-demand via WS
app.include_router(freshness_audit_router)  # GET /api/admin/freshness-audit
app.include_router(snmp_diagnostics_router)  # SNMP diagnosis + force poll
from routes.consistency_audit import router as consistency_audit_router
app.include_router(consistency_audit_router)  # GET /api/admin/consistency-audit
app.include_router(discovery_router)
app.include_router(web_proxy_router)
app.include_router(web_console_live_router)
app.include_router(web_console_enterprise_router)
app.include_router(cmdb_router)
app.include_router(runbooks_router)
app.include_router(sla_router)
app.include_router(customer_portal_router)
app.include_router(itsm_router)
app.include_router(topology_router)
app.include_router(metrics_router)
app.include_router(reports_router)
app.include_router(inventory_router)
app.include_router(incidents_router)
app.include_router(port_monitor_router)
app.include_router(public_dashboard_router)
app.include_router(notification_config_router)
app.include_router(printer_advanced_router)  # DEVE essere registrato PRIMA di printers_router perche' altrimenti /{client_id}/{device_ip} catch-all matcha /{client_id}/dashboard-extended
app.include_router(printers_router)
app.include_router(printer_discovery_router)
app.include_router(tv_dashboard_router)
app.include_router(tv_keys_router)
app.include_router(ai_status_router)
app.include_router(system_status_router)
app.include_router(backup_settings_router)
app.include_router(telegram_bot_router)
app.include_router(vulnerability_router)
app.include_router(advanced_features_router)
app.include_router(backup_router)
app.include_router(soc_ai_router)
app.include_router(security_status_router)
app.include_router(security_advanced_router)
app.include_router(external_monitor_router)
app.include_router(wan_advanced_router)
app.include_router(server_intel_router)
app.include_router(push_router)
app.include_router(oncall_router)
app.include_router(escalation_router)
app.include_router(alert_engine_router)
app.include_router(app_version_router)
app.include_router(overview_router)
app.include_router(remediation_router)
app.include_router(lifecycle_router)
app.include_router(intelligence_router)
app.include_router(auto_dispatch_router)
app.include_router(firmware_catalog_router)
app.include_router(web_console_v4_router)
app.include_router(device_profiles_router)
app.include_router(connector_settings_router)
app.include_router(hornetsecurity_backup_router)
app.include_router(hornetsecurity_vmbackup_router)
app.include_router(datto_rmm_router)
app.include_router(zyxel_nebula_router)
app.include_router(security_admin_router)
from routes.security_admin import audit_router as audit_dashboard_router
app.include_router(audit_dashboard_router)
from routes.device_probe import router as device_probe_router
app.include_router(device_probe_router)
from routes.console_rmt import router as console_rmt_router
app.include_router(console_rmt_router)
from routes.console_rmt_http import router as console_rmt_http_router
app.include_router(console_rmt_http_router)
from routes.console_rmt_v2 import router as console_rmt_v2_router
app.include_router(console_rmt_v2_router)
from routes.security_allowlist import router as security_allowlist_router, IPAllowlistMiddleware
app.include_router(security_allowlist_router)
from routes.system_admin import router as system_admin_router
app.include_router(system_admin_router)# IP Allowlist middleware: blocca admin endpoints da IP non autorizzati.
# Posizionato dopo il routing setup in modo da intercettare ogni request.
app.add_middleware(IPAllowlistMiddleware)
from routes.metric_history import router as metric_history_router, ensure_index as ensure_metric_idx
app.include_router(metric_history_router)
from routes.syslog_trap import router as syslog_trap_router, _ensure_indexes as ensure_syslog_idx
app.include_router(syslog_trap_router)
from routes.device_info_card import router as device_info_card_router
app.include_router(device_info_card_router)
from routes.temperature import router as temperature_router
app.include_router(temperature_router)
from routes.shutdown_diagnosis import router as shutdown_diagnosis_router
app.include_router(shutdown_diagnosis_router)
from routes.kpi import router as kpi_router
app.include_router(kpi_router)
from routes.ilo_ai import router as ilo_ai_router
app.include_router(ilo_ai_router)
from routes.port_ai import router as port_ai_router
app.include_router(port_ai_router)
from routes.fusion import router as fusion_router
app.include_router(fusion_router)
from routes.port_memory_api import router as port_memory_api_router
app.include_router(port_memory_api_router)
from routes.ai_knowledge_api import router as ai_knowledge_router
app.include_router(ai_knowledge_router)
from routes.omada import router as omada_router
app.include_router(omada_router)
from routes.security_log import router as seclog_router
app.include_router(seclog_router)
from routes.alert_rules import router as alert_rules_router
app.include_router(alert_rules_router)
from routes.ip_interfaces import router as ip_interfaces_router
app.include_router(ip_interfaces_router)
from routes.user_search import router as user_search_router
app.include_router(user_search_router)
from routes.soc import router as soc_router
app.include_router(soc_router)
from routes.mobile_access import router as mobile_access_router
app.include_router(mobile_access_router)
from routes.path_trace_history import router as path_trace_history_router
app.include_router(path_trace_history_router)
from routes.connectivity import router as connectivity_router, ensure_index as ensure_connectivity_idx
app.include_router(connectivity_router)
from routes.admin_integrations import router as admin_integrations_router
app.include_router(admin_integrations_router)
from routes.arp_cache import router as arp_cache_router, ensure_arp_idx
app.include_router(arp_cache_router)
from routes.osint import router as osint_router
app.include_router(osint_router)  # OSINT / Threat Intelligence
from routes.security_rogue import router as rogue_router
app.include_router(rogue_router)  # Rogue / New Device Detection
from routes.security_traffic import router as traffic_router
app.include_router(traffic_router)  # Traffic Anomaly Detection

# Include enterprise routes
from enterprise_routes import create_enterprise_router
from deps import get_current_user, audit_logger
enterprise_router = create_enterprise_router(db, get_current_user, audit_logger)
app.include_router(enterprise_router)
from routes.agent_devices import router as agent_devices_router, install_log_masking  # noqa: E402
app.include_router(agent_devices_router)  # elenco dispositivi per nocui-v5 (token agent in header)
install_log_masking()


# ==================== MIDDLEWARE (order matters: bottom-up in Starlette) ====================

from middleware.global_rate_limiter import GlobalRateLimitMiddleware
from middleware.request_timeout import RequestTimeoutMiddleware
from middleware.body_size_limit import BodySizeLimitMiddleware
from middleware.origin_verify import OriginVerifyMiddleware

# Build CORS origins - mai wildcard quando credentials=True
_cors_raw = os.environ.get('CORS_ORIGINS', '')
_cors_origins = [o.strip() for o in _cors_raw.split(',') if o.strip()]
if not _cors_origins:
    _cors_origins = ["http://localhost:3000"]
# Domini ammessi oltre a CORS_ORIGINS: di default solo *.86bit.it.
# Per riattivare un ambiente esterno (es. anteprime Emergent) impostare CORS_ORIGIN_REGEX nel .env.
_cors_regex = os.environ.get("CORS_ORIGIN_REGEX", r"https://([a-z0-9-]+\.)*86bit\.it")

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=_cors_origins,
    allow_origin_regex=_cors_regex,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-CSRF-Token"],
    expose_headers=["X-CSRF-Token", "X-RateLimit-Limit", "X-RateLimit-Remaining",
                    "X-Total-Count", "X-Total-Pages", "X-Page", "X-Page-Size"],
    max_age=600,
)
app.add_middleware(SecurityHeadersMiddleware)
# v3.8.21: GlobalRateLimitMiddleware DISABILITATO. Causava 429 a cascata in produzione
# perche' dietro proxy (Emergent ingress / nginx) request.client.host punta all'IP del
# proxy stesso, non al client reale: tutte le request finiscono nello stesso bucket
# e dopo ~600 req/min totali (UI admin + connector heartbeat + device-report + web-proxy
# long-poll + network-discovery + ecc.) tutti i client vengono rate-limited insieme.
# L'utente aveva gia' richiesto la rimozione il 10/02/2026 (vedi PRD.md).
# app.add_middleware(GlobalRateLimitMiddleware)
app.add_middleware(RequestTimeoutMiddleware)
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(OriginVerifyMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500)  # Comprimi risposte >500 bytes


# ==================== LOGGING ====================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# SECURITY: silenzia logger di librerie HTTP che stampano URL completi con
# query string (api_key, userId, token in chiaro). Livello WARNING cattura
# solo errori reali, non le request di routine.
for _noisy in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection",
               "httpx._client", "urllib3.connectionpool"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


# ==================== LIFECYCLE ====================

@app.on_event("startup")
async def startup_event():
    """Start background services and ensure DB indexes on application startup."""
    try:
        await _deploy_status.finalize_on_boot(db)
    except Exception as _e_dep:  # noqa: BLE001
        logger.warning(f"deploy status on boot: {_e_dep}")
    # Create MongoDB indexes for performance
    try:
        await db.alerts.create_index([("client_id", 1), ("created_at", -1)])
        await db.alerts.create_index([("client_id", 1), ("status", 1)])
        await db.alerts.create_index([("device_ip", 1)])

        await db.device_poll_status.create_index([("client_id", 1)])
        await db.device_poll_status.create_index([("client_id", 1), ("device_ip", 1)], unique=True)

        await db.managed_devices.create_index([("client_id", 1)])
        # Unicità (client, ip) SOLO per ip valorizzato: i device agganciati via MAC in attesa di IP hanno ip=None
        try:
            _mi = await db.managed_devices.index_information()
            if "client_id_1_ip_1" in _mi and not _mi["client_id_1_ip_1"].get("partialFilterExpression"):
                await db.managed_devices.drop_index("client_id_1_ip_1")
        except Exception as _e_idx:  # noqa: BLE001
            logger.warning(f"managed_devices index migration: {_e_idx}")
        await db.managed_devices.create_index([("client_id", 1), ("ip", 1)], unique=True,
                                              partialFilterExpression={"ip": {"$type": "string"}})

        await db.metrics_history.create_index([("client_id", 1), ("timestamp", -1)])
        await db.metrics_history.create_index([("client_id", 1), ("device_ip", 1), ("timestamp", -1)])
        await db.metrics_history.create_index([("device_ip", 1), ("timestamp", -1)])

        await db.device_metrics_history.create_index([("client_id", 1), ("device_ip", 1), ("timestamp", -1)])

        # Time-series + syslog/trap TTL indexes
        await ensure_metric_idx()
        await ensure_syslog_idx()
        try:
            from security_log import ensure_indexes as _ensure_seclog_idx
            await _ensure_seclog_idx()
        except Exception as _e_sl:  # noqa: BLE001
            logger.warning(f"seclog indexes: {_e_sl}")
        await ensure_arp_idx()
        await ensure_connectivity_idx()
        import silent_errors as _silent_errors
        await _silent_errors.ensure_indexes(db)
        import backup_aggregation as _bk_agg
        await _bk_agg.ensure_indexes(db)
        from routes.hornetsecurity_vmbackup import ensure_vm_indexes as _vm_idx
        await _vm_idx()
        await db.llm_usage.create_index("expire_at", expireAfterSeconds=0)
        await db.llm_usage.create_index("at")

        await db.network_changes.create_index([("client_id", 1), ("timestamp", -1)])

        # sys_metrics — telemetria nativa CPU/RAM/Disk dei server con agent
        await db.sys_metrics_latest.create_index([("agent_id", 1)], unique=True)
        await db.sys_metrics_history.create_index([("agent_id", 1), ("sampled_at", -1)])
        try:
            # TTL su sampled_at: 30gg = 2592000s. sampled_at è ISO string,
            # MongoDB richiede BSON date per il TTL → manteniamo solo
            # l'indice composito; per ora pulizia via job (cleanup_old).
            # Indice secondario per query per client
            await db.sys_metrics_history.create_index([("client_id", 1), ("sampled_at", -1)])
        except Exception:
            pass

        await db.incidents.create_index([("client_id", 1), ("status", 1)])
        await db.incidents.create_index([("status", 1), ("priority", 1)])
        await db.incidents.create_index([("created_at", -1)])

        # v3.8.1: chiave composita su (client_id, hostname, mode) per supportare:
        # - 1 master + N scanner su VLAN diverse (hostname differenti)
        # - Master + Scanner sulla STESSA macchina (stesso hostname, mode diverso)
        # Drop+recreate per upgrade in-place.
        try:
            existing_idx = await db.connector_status.list_indexes().to_list(20)
            for idx in existing_idx:
                name = idx.get("name", "")
                if (name == "client_id_1" and idx.get("unique")) or name == "client_hostname_unique":
                    await db.connector_status.drop_index(name)
        except Exception:
            pass
        await db.connector_status.create_index(
            [("client_id", 1), ("hostname", 1), ("mode", 1)],
            unique=True,
            name="client_hostname_mode_unique",
        )
        await db.connector_status.create_index([("hostname", 1)])

        await db.discovered_endpoints.create_index([("client_id", 1)])
        await db.discovered_endpoints.create_index([("client_id", 1), ("ip", 1)])

        await db.lldp_neighbors.create_index([("client_id", 1), ("local_device_ip", 1)])
        await db.mac_connections.create_index([("client_id", 1), ("switch_ip", 1)])
        await db.port_speeds.create_index([("client_id", 1), ("device_ip", 1)])

        await db.port_monitors.create_index([("client_id", 1)])
        await db.deleted_devices.create_index([("client_id", 1), ("device_ip", 1)], unique=True)
        await db.notification_templates.create_index([("id", 1)], unique=True)
        await db.public_dashboards.create_index([("token", 1)], unique=True)
        await db.public_dashboards.create_index([("client_id", 1)], unique=True)

        # Printer indexes
        await db.printer_status.create_index([("client_id", 1)])
        await db.printer_status.create_index([("client_id", 1), ("device_ip", 1)], unique=True)
        await db.printer_history.create_index([("client_id", 1), ("device_ip", 1), ("timestamp", -1)])
        await db.printer_history.create_index("timestamp", expireAfterSeconds=86400 * 90)  # TTL 90 giorni

        # Notification delivery log indexes (admin audit)
        await db.notification_delivery_log.create_index([("alert_id", 1), ("created_at_ts", 1)])
        await db.notification_delivery_log.create_index(
            "created_at_ts", expireAfterSeconds=86400 * 90
        )  # TTL 90 giorni

        # === Enterprise performance indexes (push, quiet hours, on-call, escalation) ===
        # push_subscriptions: lookup by user_id on every alert
        await db.push_subscriptions.create_index("user_id")
        await db.push_subscriptions.create_index("subscription.endpoint")
        # user_notification_prefs: lookup by user_id on every notification
        await db.user_notification_prefs.create_index("user_id", unique=True)
        # users.role: used in send_to_roles + oncall/users
        await db.users.create_index("role")
        # users.id: not unique (legacy docs may have null id in some deploys)
        await db.users.create_index("id")
        # web_proxy_requests: long-poll query + lookup by request_id
        await db.web_proxy_requests.create_index([("client_id", 1), ("status", 1)])
        await db.web_proxy_requests.create_index("request_id")
        # Web Console Enterprise B: metrics + session cookie jar
        await db.web_proxy_metrics.create_index([("client_id", 1), ("timestamp", -1)])
        await db.web_proxy_metrics.create_index("timestamp", expireAfterSeconds=86400 * 30)  # TTL 30gg
        await db.web_proxy_sessions.create_index(
            [("session_id", 1), ("client_id", 1), ("device_ip", 1)], unique=True
        )
        await db.web_proxy_sessions.create_index("created_at", expireAfterSeconds=3600 * 8)  # TTL 8h
        # Web Console LIVE token (capability) — TTL 8h
        await db.web_console_tokens.create_index("session_id", unique=True)
        await db.web_console_tokens.create_index("expires_at", expireAfterSeconds=0)
        # Web Console ENTERPRISE
        await db.web_console_history.create_index([("user_email", 1), ("started_at", -1)])
        await db.web_console_history.create_index([("device_ip", 1), ("started_at", -1)])
        await db.web_console_history.create_index("session_id")
        # History TTL 90 giorni
        await db.web_console_history.create_index("started_at", expireAfterSeconds=86400 * 90)
        await db.web_console_favorites.create_index([("user_email", 1), ("device_ip", 1)], unique=True)
        await db.web_console_shares.create_index("share_token", unique=True)
        await db.web_console_shares.create_index("expires_at", expireAfterSeconds=0)

        # iLO Telemetry time-series (enterprise real-time stats)
        await db.ilo_telemetry.create_index([("device_ip", 1), ("timestamp", -1)])
        # TTL 7 giorni (grafici short-term)
        await db.ilo_telemetry.create_index("timestamp", expireAfterSeconds=86400 * 7)

        # INOC-like ITIL collections
        await db.cmdb_assets.create_index("device_ip", unique=True)
        await db.cmdb_assets.create_index("client_id")
        await db.cmdb_assets.create_index("warranty_end")
        await db.runbooks.create_index("id", unique=True)
        await db.runbooks.create_index("device_types")
        await db.sla_targets.create_index("client_id", unique=True)
        await db.customer_users.create_index("email", unique=True)
        await db.customer_users.create_index("client_id")
        await db.changes.create_index("id", unique=True)
        await db.changes.create_index([("status", 1), ("created_at", -1)])
        await db.problems.create_index("id", unique=True)
        await db.problems.create_index("status")

        # Remediation Engine + Hardware Lifecycle + Intelligence (2026-02)
        try:
            from routes.remediation import init_indexes as _rem_idx
            from routes.lifecycle import init_indexes as _lc_idx
            from routes.intelligence import init_indexes as _intel_idx
            from routes.firmware_catalog import init_indexes as _fw_idx
            await _rem_idx()
            await _lc_idx()
            await _intel_idx()
            await _fw_idx()
        except Exception as _ix_err:
            logging.getLogger(__name__).warning(f"remediation/lifecycle/intelligence indexes: {_ix_err}")

        # v2026-08 FIX PERSISTENZA device: fonde i doc duplicati di
        # managed_devices (canonico `ip` + legacy `ip_address`) cosi' le
        # impostazioni salvate (Tipo Macchina, categoria/device_type, SNMP,
        # is_vital, silence) non vengono piu' perse. Idempotente: no-op se il
        # DB e' gia' pulito.
        try:
            from managed_device_dedup import merge_duplicate_managed_devices
            _dedup_res = await merge_duplicate_managed_devices(db)
            if _dedup_res.get("deleted_docs") or _dedup_res.get("promoted"):
                logging.getLogger(__name__).info(
                    f"managed_devices dedup: {_dedup_res}"
                )
        except Exception as _dd_err:
            logging.getLogger(__name__).warning(f"managed_devices dedup: {_dd_err}")
        # alerts: escalation scan (active + severity + ack + time)
        await db.alerts.create_index(
            [("status", 1), ("severity", 1), ("escalated", 1), ("created_at", 1)]
        )
        # P3.0-B2: indici mancanti in produzione (solo _id)
        await db.managed_agents.create_index("agent_id")
        await db.managed_agents.create_index([("client_id", 1), ("role", 1)])
        await db.managed_agents.create_index("last_heartbeat_at")
        await db.vital_offline_state.create_index([("client_id", 1), ("ip", 1)])
        # alerts.id: not unique (legacy docs with null id)
        await db.alerts.create_index("id")

        # Vulnerability Assessment indexes
        await db.vulnerability_scans.create_index([("client_id", 1), ("timestamp", -1)])
        await db.vulnerability_scans.create_index("timestamp", expireAfterSeconds=86400 * 365)  # TTL 1 anno

        await db.audit_logs.create_index([("timestamp", -1)])
        await db.audit_logs.create_index([("user", 1), ("timestamp", -1)])

        await db.users.create_index([("email", 1)], unique=True)
        await db.clients.create_index([("id", 1)], unique=True)

        # TTL indexes for auto-cleanup
        from pymongo import ASCENDING
        await db.refresh_tokens.create_index("created_at", expireAfterSeconds=86400 * 30)
        await db.web_proxy_requests.create_index("created_at", expireAfterSeconds=300)
        # BLOCCO T: filo Telegram per alert, raggruppamento per cliente, silenzia 1h
        await db.telegram_messages.create_index([("alert_ids", 1), ("kind", 1)])
        await db.telegram_messages.create_index([("client_id", 1), ("chat_id", 1), ("sent_at", -1)])
        await db.telegram_mutes.create_index("key", unique=True)
        await db.telegram_mutes.create_index("expire_at", expireAfterSeconds=0)
        await db.telegram_seen_chats.create_index("chat_id", unique=True)
        import telegram_threads as _tt
        await _tt.migrate_defaults(db)

        # === NEW: Missing indexes for performance ===

        # WAN monitoring indexes + TTL
        await db.wan_targets.create_index([("client_id", 1)])
        await db.wan_probe_results.create_index([("target_id", 1)], unique=True)
        await db.wan_probe_results.create_index([("client_id", 1)])
        await db.wan_probe_history.create_index([("target_id", 1), ("timestamp", -1)])
        await db.wan_probe_history.create_index([("client_id", 1), ("timestamp", -1)])
        await db.wan_client_diagnosis.create_index([("client_id", 1)], unique=True)

        # Security indexes
        await db.login_attempts.create_index([("ip_address", 1), ("timestamp", -1)])
        await db.login_attempts.create_index([("email", 1), ("timestamp", -1)])
        await db.login_attempts.create_index("timestamp", expireAfterSeconds=86400 * 7)  # TTL 7 giorni

        # Session / Token indexes
        await db.refresh_tokens.create_index([("user_id", 1)])
        await db.sessions.create_index([("user_id", 1)])
        await db.sessions.create_index("last_activity", expireAfterSeconds=86400)  # TTL 1 giorno

        # Operational indexes
        await db.bandwidth_history.create_index([("device_ip", 1), ("timestamp", -1)])
        await db.bandwidth_history.create_index("timestamp", expireAfterSeconds=86400 * 30)  # TTL 30 giorni
        await db.maintenance_windows.create_index([("client_id", 1), ("end_time", -1)])
        await db.settings.create_index([("key", 1)], unique=True)
        await db.pending_commands.create_index([("client_id", 1), ("status", 1)])
        await db.connector_updates.create_index([("version", 1)])
        await db.escalation_rules.create_index([("client_id", 1)])
        await db.notification_logs.create_index("timestamp", expireAfterSeconds=86400 * 30)  # TTL 30 giorni

        # P3.0-B0: scadenza su expire_at (Date); i vecchi TTL su "timestamp" testo erano inattivi
        import retention as _retention
        await _retention.ensure_indexes(db)

        # Device metrics TTL
        await db.device_metrics_history.create_index("timestamp", expireAfterSeconds=86400 * 90)  # TTL 90 giorni
        await db.metrics_history.create_index("timestamp", expireAfterSeconds=86400 * 90)  # TTL 90 giorni

        # === SCALE-UP indexes (v3.6.17) — pronti per migliaia di device ===
        # vmbackup_jobs (18k+ docs in deploy reali): upsert key + aggregations
        try:
            await db.vmbackup_jobs.create_index(
                [("customer_name", 1), ("host_name", 1), ("vm_id", 1)],
                unique=True, name="vm_upsert_key",
            )
        except Exception:
            pass
        await db.vmbackup_jobs.create_index([("source", 1), ("customer_name", 1)])
        await db.vmbackup_jobs.create_index([("client_id", 1), ("alert_reason", 1)])
        await db.vmbackup_jobs.create_index([("customer_name", 1), ("host_name", 1)])

        # backup_job_status (4k+ docs)
        await db.backup_job_status.create_index([("client_id", 1), ("workload_name", 1)])
        await db.backup_job_status.create_index([("client_id", 1), ("alert_reason", 1)])
        await db.backup_job_status.create_index([("device_ip", 1), ("timestamp", -1)])

        # switch_ports: query principale by local_ip + sort idx (topology.py)
        await db.switch_ports.create_index([("local_ip", 1), ("idx", 1)])

        # discovered_endpoints: aggiunti switch_ip e mac (per topology + cleanup binding)
        await db.discovered_endpoints.create_index([("switch_ip", 1)])
        await db.discovered_endpoints.create_index([("mac", 1)])

        # network_discovery: scan recente per remote_port_cache
        await db.network_discovery.create_index([("client_id", 1), ("updated_at", -1)])

        # mac_device_bindings (v3.6.16) — UNIQUE per evitare duplicati
        try:
            await db.mac_device_bindings.create_index([("mac", 1)], unique=True)
        except Exception:
            pass
        await db.mac_device_bindings.create_index([("client_id", 1)])

        # bmc_candidates (v3.6.14)
        try:
            await db.bmc_candidates.create_index([("client_id", 1), ("ip", 1)], unique=True)
        except Exception:
            pass
        await db.bmc_candidates.create_index([("dismissed", 1), ("last_seen", -1)])

        # port_flap_events (sparkline 24h query)
        await db.port_flap_events.create_index([("local_ip", 1), ("idx", 1), ("ts", -1)])
        await db.port_flap_events.create_index("ts", expireAfterSeconds=86400 * 30)  # TTL 30gg

        # devices (manual+ created via discovery)
        await db.devices.create_index([("client_id", 1), ("ip_address", 1)])
        await db.devices.create_index([("id", 1)], unique=True)

        # lldp_neighbors: il codice topology.py usa "local_ip" non "local_device_ip"
        await db.lldp_neighbors.create_index([("local_ip", 1)])

        # auto_dispatch_history: TTL 30gg + lookup
        await db.auto_dispatch_history.create_index("timestamp", expireAfterSeconds=86400 * 30)

        # v3.6.21: device_port_history per movement anomaly detection
        await db.device_port_history.create_index([("client_id", 1), ("mac", 1)], unique=True)
        await db.device_port_history.create_index([("client_id", 1), ("last_seen", -1)])
        await db.alerts.create_index([("client_id", 1), ("kind", 1), ("mac", 1), ("status", 1)])

        logger.info("MongoDB indexes created/verified successfully")

    except Exception as e:
        logger.warning(f"Index creation warning (non-fatal): {e}")

    # === AUTO-SEED: Create default admin users if they don't exist ===
    try:
        from security import security_manager
        import uuid as _uuid

        seed_users = [
            {"email": "admin@86bit.it", "name": "Admin", "role": "admin", "password": "password"},
            {"email": "info@86bit.it", "name": "Marco Santinelli", "role": "admin", "password": "password"},
            {"email": "tv@86bit.it", "name": "TV Monitor", "role": "viewer", "password": "Tv86bit!2026"},
            {"email": "tvdash@86bit.it", "name": "TV Dashboard Test", "role": "viewer", "password": "Tv86bit!2026"},
        ]
        for su in seed_users:
            existing = await db.users.find_one({"email": su["email"]})
            if not existing:
                from datetime import datetime as _dt, timezone as _tz
                user_doc = {
                    "id": str(_uuid.uuid4()),
                    "email": su["email"],
                    "name": su["name"],
                    "password_hash": security_manager.hash_password(su["password"]),
                    "role": su["role"],
                    "two_factor_enabled": False,
                    "totp_secret": None,
                    "is_active": True,
                    "created_at": _dt.now(_tz.utc).isoformat(),
                }
                await db.users.insert_one(user_doc)
                logger.info(f"Seed user created: {su['email']} ({su['role']})")
    except Exception as e:
        logger.warning(f"Seed users warning (non-fatal): {e}")

    # === Legacy IP-ban cleanup (NON distruttivo) ===
    # NB: in passato qui si faceva `.drop()` delle collezioni ad ogni avvio:
    # operazione DISTRUTTIVA (bloccata in deploy) che oltretutto azzerava i ban
    # attivi usati da deps.py (auto-ban). Ora rimuoviamo SOLO i ban scaduti e
    # non permanenti, con filtro mirato: nessuna collezione viene cancellata.
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        expired_filter = {"permanent": {"$ne": True}, "expires_at": {"$lt": now_iso}}
        res = await db.blocked_ips.delete_many(expired_filter)
        logger.info(f"Legacy IP-ban cleanup: {res.deleted_count} ban scaduti rimossi")
    except Exception:
        pass

    # === Connector security: nonce TTL index ===
    try:
        from middleware.connector_security import setup_nonce_ttl_index
        await setup_nonce_ttl_index()
        logger.info("Connector nonce TTL index created")
    except Exception as e:
        logger.warning(f"Nonce TTL index warning: {e}")

    # P3.2: impostazioni AI (chiavi cifrate da Stato AI) rilette da ogni worker
    import asyncio as _aio_llm
    import llm_client as _llm
    _aio_llm.create_task(_llm.settings_loop())

    # P1.9: i loop in background girano SOLO sul worker leader (lock MongoDB a scadenza)
    import asyncio as _asyncio
    import leader_lock
    global background_leader
    background_leader = leader_lock.Leader(db, on_elected=_start_background_jobs)
    _asyncio.create_task(background_leader.run())


async def _start_background_jobs():
    """Loop/scheduler in background: avviati una sola volta, dal worker leader."""
    try:
        from routes.external_monitor import start_probe_scheduler
        await start_probe_scheduler()
    except Exception as e:
        logger.error(f"Failed to start WAN probe scheduler: {e}")

    try:
        setting = await db.settings.find_one({"key": "redfish_poll_interval"})
        # Default 1 minuto (era 5 min originale, 10 in DB). Per real-time stats
        # forziamo cap max a 5min: valori >= 5 vengono normalizzati a 1 per default.
        current = setting.get("value", 1) if setting else 1
        try:
            current = int(current)
        except Exception:
            current = 1
        if current < 1 or current > 5:
            # Migrazione: valori stale (es. 10min) -> forziamo 1min real-time
            await db.settings.update_one(
                {"key": "redfish_poll_interval"},
                {"$set": {"key": "redfish_poll_interval", "value": 1, "migrated_at": datetime.utcnow().isoformat()}},
                upsert=True
            )
            current = 1
            logger.info("Redfish poll interval migrated to 1min (real-time stats)")
        interval = current
        await redfish_poller.start_scheduler(interval_minutes=interval)
        logger.info(f"Redfish polling scheduler started (interval: {interval} min)")
    except Exception as e:
        logger.error(f"Failed to start Redfish scheduler: {e}")

    # === Connector watchdog: alert when connectors stop heartbeating ===
    try:
        from connector_watchdog import ConnectorWatchdog
        from deps import notification_service
        global connector_watchdog
        connector_watchdog = ConnectorWatchdog(db, notification_service=notification_service)
        await connector_watchdog.start(interval_seconds=60)
        logger.info("Connector watchdog started")
    except Exception as e:
        logger.error(f"Failed to start connector watchdog: {e}")

    # === Escalation scheduler: re-push alerts not ACKed within N min ===
    try:
        from escalation import EscalationScheduler
        global escalation_scheduler
        escalation_scheduler = EscalationScheduler(db)
        escalation_scheduler.start()
        logger.info("Escalation scheduler started")
    except Exception as e:
        logger.error(f"Failed to start escalation scheduler: {e}")

    # === Alert Engine proattivo: dispositivi vitali offline + Datto RMM ===
    try:
        from alert_engine import AlertEngine
        global alert_engine_instance
        alert_engine_instance = AlertEngine(db)
        alert_engine_instance.start()
        logger.info("Alert Engine started (vital devices + Datto watchdogs)")
    except Exception as e:
        logger.error(f"Failed to start Alert Engine: {e}")

    # BLOCCO 0: avviso se il backup notturno non gira (ultimo riuscito > 26 h), alle 9
    try:
        import db_backup as _db_backup
        import asyncio as _aio_bk
        _aio_bk.create_task(_db_backup.freshness_loop(db))
        _aio_bk.create_task(_db_backup.scheduler_loop(db))  # BLOCCO 0-bis: pianificazione nel leader
    except Exception as e:
        logger.error(f"Failed to start backup freshness loop: {e}")

    # P3.0-B0: riepilogo ping giornaliero + alert risolti oltre 12 mesi, ogni sera 21-23
    try:
        import retention as _retention_loop
        import asyncio as _aio
        _aio.create_task(_retention_loop.nightly_loop(db))
    except Exception as e:
        logger.error(f"Failed to start retention loop: {e}")

    # === Connectivity correlation scheduler (LAN/WiFi inference per device) ===
    # v3.8.23: chiama periodicamente correlate_connectivity per ogni cliente,
    # popolando connection_type su tutti i managed_devices senza richiedere
    # il click manuale dall'utente. Usa CAM table + LLDP + euristica device_type.
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger

        async def _correlate_connectivity_tick():
            try:
                # Importa lazy per evitare cicli
                from routes.devices import correlate_connectivity
                clients = await db.clients.find({}, {"_id": 0, "id": 1}).to_list(500)
                fake_user = {"id": "system-scheduler", "email": "scheduler@argus", "role": "admin", "_request_ip": "127.0.0.1"}
                ok = 0
                for c in clients:
                    cid = c.get("id")
                    if not cid:
                        continue
                    try:
                        await correlate_connectivity(client_id=cid, current_user=fake_user)
                        ok += 1
                    except Exception as ce:
                        logger.warning(f"correlate_connectivity client_id={cid} failed: {ce}")
                logger.info(f"[connectivity-scheduler] correlated {ok}/{len(clients)} clients")
            except Exception as e:
                logger.error(f"connectivity scheduler tick failed: {e}")

        global connectivity_scheduler
        connectivity_scheduler = AsyncIOScheduler()
        connectivity_scheduler.add_job(
            _correlate_connectivity_tick,
            trigger=IntervalTrigger(minutes=10),
            id="correlate_connectivity_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),  # First run 2 min after startup
            max_instances=1,
            coalesce=True,
        )
        connectivity_scheduler.start()
        logger.info("Connectivity correlation scheduler started (tick: 10min)")
    except Exception as e:
        logger.error(f"Failed to start connectivity scheduler: {e}")

    # === Diagnosi spegnimento: registra transizioni up/down + baseline velocità porta ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
        from shutdown_diagnosis import record_status_transitions_tick

        async def _status_transitions_tick():
            try:
                await record_status_transitions_tick(db)
            except Exception as e:
                logger.warning(f"[status-transitions] tick failed: {e}")

        global status_transitions_scheduler
        status_transitions_scheduler = AsyncIOScheduler()
        status_transitions_scheduler.add_job(
            _status_transitions_tick, trigger=IntervalTrigger(minutes=1), id="status_transitions_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45), max_instances=1, coalesce=True,
        )
        status_transitions_scheduler.start()
        await db.device_status_events.create_index([("client_id", 1), ("device_ip", 1), ("at", -1)])
        await db.device_status_state.create_index([("client_id", 1), ("device_ip", 1)], unique=True)
        logger.info("Status transitions scheduler started (tick: 1min)")
    except Exception as e:
        logger.error(f"Failed to start status transitions scheduler: {e}")

    # === VPN WireGuard rimossa (policy sicurezza): pulizia residui DB/filesystem ===
    try:
        import shutil
        for _cn in await db.list_collection_names():
            if "wireguard" in _cn.lower() or _cn.lower().startswith("wg_"):
                await db.drop_collection(_cn)
                logger.info(f"Dropped legacy VPN collection: {_cn}")
        _wg_dir = Path(__file__).parent / "data" / "wireguard"
        if _wg_dir.exists():
            shutil.rmtree(_wg_dir, ignore_errors=True)
            logger.info("Removed legacy WireGuard data dir")
    except Exception as e:
        logger.warning(f"VPN cleanup skipped: {e}")


    # === KPI snapshots (Panoramica): ogni 10 min, retention 45 gg ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
        from routes.kpi import record_kpi_snapshot

        async def _kpi_snapshot_tick():
            try:
                await record_kpi_snapshot(db)
            except Exception as e:
                logger.warning(f"[kpi-snapshot] tick failed: {e}")

        global kpi_scheduler
        kpi_scheduler = AsyncIOScheduler()
        kpi_scheduler.add_job(
            _kpi_snapshot_tick, trigger=IntervalTrigger(minutes=10), id="kpi_snapshot_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=90), max_instances=1, coalesce=True,
        )
        kpi_scheduler.start()
        await db.kpi_snapshots.create_index("at")
        # Indici per query KPI / diagnosi / iLO (evitano collection scan su alerts grandi)
        await db.alerts.create_index([("status", 1), ("source_type", 1)])
        await db.alerts.create_index("created_at")
        await db.alerts.create_index("resolved_at", sparse=True)
        await db.alerts.create_index([("client_id", 1), ("device_ip", 1), ("created_at", -1)])
        await db.discovered_endpoints.create_index([("client_id", 1), ("switch_ip", 1), ("port", 1)])
        await db.switch_ports.create_index([("client_id", 1), ("local_ip", 1), ("idx", 1), ("updated_at", -1)])
        await db.ilo_events.create_index([("client_id", 1), ("device_ip", 1)])
        await db.ilo_ai_analyses.create_index([("client_id", 1), ("device_ip", 1), ("created_at", -1)])
        await db.port_ai_analyses.create_index([("kind", 1), ("client_id", 1), ("device_ip", 1), ("idx", 1), ("created_at", -1)])
        await db.fusion_shadow.create_index([("client_id", 1), ("device_ip", 1)], unique=True)
        await db.ilo_status.create_index([("client_id", 1), ("device_ip", 1)])
        logger.info("KPI snapshot scheduler started (tick: 10min)")
    except Exception as e:
        logger.error(f"Failed to start KPI snapshot scheduler: {e}")

    # === Auto-Dispatch cron (hardware risk + predictive failure → incident) ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
        from routes.auto_dispatch import run_auto_dispatch
        global auto_dispatch_scheduler
        auto_dispatch_scheduler = AsyncIOScheduler()
        auto_dispatch_scheduler.add_job(
            run_auto_dispatch,
            trigger=IntervalTrigger(hours=6),
            id="auto_dispatch_scan",
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=10),  # First run 10 min after startup
        )
        auto_dispatch_scheduler.start()
        logger.info("Auto-dispatch scheduler started (interval: 6h)")
    except Exception as e:
        logger.error(f"Failed to start auto-dispatch scheduler: {e}")

    # === Hornetsecurity 365 Total Backup polling scheduler ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.interval import IntervalTrigger
        from services.hornetsecurity_poller import hornetsecurity_polling_tick
        global hornetsecurity_scheduler
        hornetsecurity_scheduler = AsyncIOScheduler()
        hornetsecurity_scheduler.add_job(
            hornetsecurity_polling_tick,
            trigger=IntervalTrigger(minutes=1),
            id="hornetsecurity_polling_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
            max_instances=1,
            coalesce=True,
        )
        hornetsecurity_scheduler.start()
        logger.info("Hornetsecurity 365 backup polling scheduler started (tick: 1min)")
    except Exception as e:
        logger.error(f"Failed to start Hornetsecurity scheduler: {e}")

    # === Hornetsecurity VM Backup (Altaro) polling scheduler ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _VMSched
        from apscheduler.triggers.interval import IntervalTrigger as _VMTrig
        from services.hornetsecurity_vmbackup_poller import vmbackup_polling_tick
        global hornetsecurity_vm_scheduler
        hornetsecurity_vm_scheduler = _VMSched()
        hornetsecurity_vm_scheduler.add_job(
            vmbackup_polling_tick,
            trigger=_VMTrig(minutes=1),
            id="hornetsecurity_vmbackup_polling_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45),
            max_instances=1,
            coalesce=True,
        )
        hornetsecurity_vm_scheduler.start()
        logger.info("Hornetsecurity VM backup polling scheduler started (tick: 1min)")
    except Exception as e:
        logger.error(f"Failed to start Hornetsecurity VM backup scheduler: {e}")

    # === Datto RMM auto-sync scheduler (v3.6.20) ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _DattoSched
        from apscheduler.triggers.interval import IntervalTrigger as _DattoTrig
        from routes.datto_rmm import _refresh_sites_cache as _datto_tick

        async def _datto_tick_safe():
            """Ignora gracefully se la config non e' settata (no auth/nessun setup)."""
            try:
                cfg = await db.datto_settings.find_one({"id": "global"}, {"_id": 0, "id": 1})
                if not cfg:
                    return  # Datto non configurato, skip silenzioso
                result = await _datto_tick()
                logger.info(f"[datto-auto-sync] {result}")
            except Exception as ex:
                logger.warning(f"[datto-auto-sync] failed: {ex}")

        global datto_scheduler
        datto_scheduler = _DattoSched()
        datto_scheduler.add_job(
            _datto_tick_safe,
            trigger=_DattoTrig(hours=6),
            id="datto_rmm_auto_sync",
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
            max_instances=1,
            coalesce=True,
        )
        datto_scheduler.start()
        logger.info("Datto RMM auto-sync scheduler started (tick: 6h)")
    except Exception as e:
        logger.error(f"Failed to start Datto RMM scheduler: {e}")

    # Indici WebAuthn (passkey): TTL challenge + unicità credenziali
    try:
        await db.webauthn_challenges.create_index("expires_at", expireAfterSeconds=0)
        await db.webauthn_credentials.create_index([("credential_id", 1), ("rp_id", 1)], unique=True)
        await db.webauthn_credentials.create_index("user_id")
        logger.info("WebAuthn indexes ensured")
    except Exception as e:
        logger.error(f"WebAuthn index creation failed: {e}")

    # === Igiene allarmi + Riepilogo giornaliero Telegram (v2026-06) ===
    # - Igiene: auto-risolve i medium/low vecchi (backlog) ogni ora + all'avvio,
    #   così TV e console mostrano solo problemi reali attuali.
    # - Riepilogo: una volta al giorno alle 21:00 (ora italiana) su Telegram.
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _HgSched
        from apscheduler.triggers.interval import IntervalTrigger as _HgTrig
        from apscheduler.triggers.cron import CronTrigger as _HgCron
        from alert_hygiene import expire_stale_alerts as _hg_expire, send_daily_summary as _hg_summary, \
            resolve_recovered_device_alerts as _hg_recovered, resolve_unconfirmed_alerts as _hg_unconfirmed

        global hygiene_scheduler
        hygiene_scheduler = _HgSched()
        hygiene_scheduler.add_job(
            _hg_unconfirmed, args=[db],
            trigger=_HgTrig(minutes=5),
            id="alert_hygiene_unconfirmed",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=600),
            max_instances=1, coalesce=True,
        )
        hygiene_scheduler.add_job(
            _hg_recovered, args=[db],
            trigger=_HgTrig(minutes=2),
            id="alert_hygiene_recovered",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60),
            max_instances=1, coalesce=True,
        )
        hygiene_scheduler.add_job(
            _hg_expire, args=[db],
            trigger=_HgTrig(minutes=60),
            id="alert_hygiene_expire",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=90),
            max_instances=1, coalesce=True,
        )
        hygiene_scheduler.add_job(
            _hg_summary, args=[db],
            trigger=_HgCron(hour=21, minute=0, timezone="Europe/Rome"),
            id="alert_daily_summary",
            max_instances=1, coalesce=True,
        )
        hygiene_scheduler.start()
        logger.info("Alert hygiene scheduler started (expire: 60min, daily summary: 21:00 Europe/Rome)")
    except Exception as e:
        logger.error(f"Failed to start alert hygiene scheduler: {e}")

    # === Zyxel Nebula (NCC OpenAPI) auto-sync scheduler ===
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _ZySched
        from apscheduler.triggers.interval import IntervalTrigger as _ZyTrig
        from routes.zyxel_nebula import nebula_sync_tick as _zyxel_tick

        global zyxel_scheduler
        zyxel_scheduler = _ZySched()
        zyxel_scheduler.add_job(
            _zyxel_tick,
            trigger=_ZyTrig(minutes=5),
            id="zyxel_nebula_auto_sync",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60),
            max_instances=1,
            coalesce=True,
        )
        from routes.omada import omada_sync_tick as _omada_tick
        zyxel_scheduler.add_job(_omada_tick, trigger=_ZyTrig(minutes=5), id="omada_auto_sync",
                                next_run_time=datetime.now(timezone.utc) + timedelta(seconds=90), max_instances=1, coalesce=True)
        zyxel_scheduler.start()
        logger.info("Zyxel Nebula + Omada auto-sync scheduler started (tick: 5min)")
    except Exception as e:
        logger.error(f"Failed to start Zyxel Nebula scheduler: {e}")

    # === Hyper-V VM power-state poll scheduler (v2026-07-25) ===
    # Mantiene freschi gli snapshot Hyper-V (stato Running/Off delle VM) usati
    # come evidenza di accensione nel motore di stato/alerting.
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _HvSched
        from apscheduler.triggers.interval import IntervalTrigger as _HvTrig
        from routes.server_intelligence import run_hyperv_poll_all as _hv_tick

        async def _hv_tick_safe():
            try:
                result = await _hv_tick()
                if result.get("sent"):
                    logger.info(f"[hyperv-poll] {result}")
            except Exception as ex:
                logger.warning(f"[hyperv-poll] failed: {ex}")

        global hyperv_scheduler
        hyperv_scheduler = _HvSched()
        hyperv_scheduler.add_job(
            _hv_tick_safe,
            trigger=_HvTrig(minutes=5),
            id="hyperv_power_poll",
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1),
            max_instances=1,
            coalesce=True,
        )
        hyperv_scheduler.start()
        logger.info("Hyper-V power-state poll scheduler started (tick: 5m)")
    except Exception as e:
        logger.error(f"Failed to start Hyper-V poll scheduler: {e}")

    # === OSINT / Threat Intelligence schedulers ===
    try:
        await db.threat_intel.create_index([("source", 1), ("indicator", 1)], unique=True)
        await db.threat_intel.create_index([("indicator", 1)])
        await db.threat_intel.create_index([("kind", 1)])
        await db.cisa_kev.create_index([("cve_id", 1)], unique=True)
        await db.osint_ip_cache.create_index([("ip", 1), ("provider", 1)], unique=True)
        await db.osint_exposure.create_index([("target_id", 1)], unique=True)
        await db.osint_exposure.create_index([("client_id", 1)])
        await db.rogue_allowlist.create_index([("client_id", 1), ("mac", 1)], unique=True)
        await db.rogue_state.create_index([("client_id", 1)], unique=True)
        await db.port_traffic_baseline.create_index([("client_id", 1), ("local_ip", 1), ("idx", 1)], unique=True)
    except Exception as e:
        logger.warning(f"OSINT index creation warning: {e}")
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _OsSched
        from apscheduler.triggers.interval import IntervalTrigger as _OsTrig
        from services.osint_poller import osint_feeds_tick, osint_exposure_tick, osint_c2_tick, kev_asset_alert_tick
        global osint_scheduler
        osint_scheduler = _OsSched()
        osint_scheduler.add_job(
            osint_feeds_tick, trigger=_OsTrig(minutes=5), id="osint_feeds_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20),
            max_instances=1, coalesce=True,
        )
        osint_scheduler.add_job(
            osint_exposure_tick, trigger=_OsTrig(minutes=30), id="osint_exposure_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
            max_instances=1, coalesce=True,
        )
        osint_scheduler.add_job(
            osint_c2_tick, trigger=_OsTrig(minutes=2), id="osint_c2_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=90),
            max_instances=1, coalesce=True,
        )
        from services.rogue_detection import scan_all as rogue_scan_all
        osint_scheduler.add_job(
            rogue_scan_all, trigger=_OsTrig(minutes=3), id="rogue_scan_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=150),
            max_instances=1, coalesce=True,
        )
        from services.traffic_anomaly import scan_all as traffic_scan_all
        osint_scheduler.add_job(
            traffic_scan_all, trigger=_OsTrig(minutes=5), id="traffic_anomaly_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=200),
            max_instances=1, coalesce=True,
        )
        from services.syslog_anomaly import scan_all as syslog_anomaly_scan
        osint_scheduler.add_job(
            syslog_anomaly_scan, trigger=_OsTrig(minutes=3), id="syslog_anomaly_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=210),
            max_instances=1, coalesce=True,
        )
        from services.latency_baseline import scan_all as latency_baseline_scan
        osint_scheduler.add_job(
            latency_baseline_scan, trigger=_OsTrig(minutes=10), id="latency_baseline_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=240),
            max_instances=1, coalesce=True,
        )
        from services.vital_freshness import scan_all as vital_freshness_scan
        osint_scheduler.add_job(
            vital_freshness_scan, trigger=_OsTrig(minutes=2), id="vital_freshness_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=120),
            max_instances=1, coalesce=True,
        )
        from services.pre_alarm import scan_all as pre_alarm_scan
        osint_scheduler.add_job(
            pre_alarm_scan, trigger=_OsTrig(minutes=1), id="pre_alarm_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=75),
            max_instances=1, coalesce=True,
        )
        osint_scheduler.add_job(
            kev_asset_alert_tick, trigger=_OsTrig(minutes=360), id="kev_asset_alert_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60),
            max_instances=1, coalesce=True,
        )
        from alert_engine import telegram_quiet_digest_tick as _tg_digest
        async def _tg_digest_job():
            from database import db as _db
            await _tg_digest(_db)
        osint_scheduler.add_job(
            _tg_digest_job, trigger=_OsTrig(minutes=5), id="telegram_quiet_digest_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=120),
            max_instances=1, coalesce=True,
        )
        from telegram_batcher import tick as _tg_batch_tick
        async def _tg_batch_job():
            from database import db as _db
            await _tg_batch_tick(_db)
        osint_scheduler.add_job(
            _tg_batch_job, trigger=_OsTrig(seconds=30), id="telegram_batch_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45),
            max_instances=1, coalesce=True,
        )
        from alert_engine import morning_digest_tick as _morning_tick
        async def _morning_digest_job():
            from database import db as _db
            await _morning_tick(_db)
        osint_scheduler.add_job(
            _morning_digest_job, trigger=_OsTrig(minutes=1),
            id="morning_status_digest", max_instances=1, coalesce=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=90),
        )
        osint_scheduler.start()
        logger.info("OSINT schedulers started (feeds: 5m, exposure: 30m, c2: 2m, rogue: 3m, traffic: 5m, syslog-anomaly: 3m, latency-baseline: 10m, vital-freshness: 2m, pre-alarm: 1m, kev-alert: 6h, tg-digest: 5m, morning: tick 1m @ configurabile)")
    except Exception as e:
        logger.error(f"Failed to start OSINT scheduler: {e}")

    # CMDB Entity Resolution — reconcile periodico (5 min) + primo run a +60s
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _CmdbSched
        from apscheduler.triggers.interval import IntervalTrigger as _CmdbTrig
        import entity_resolver as _er
        cmdb_scheduler = _CmdbSched()

        async def _cmdb_reconcile_tick():
            try:
                await _er.reconcile_all(db)
                import graph_builder as _gb
                await _gb.build_all(db)
            except Exception as _e:  # noqa: BLE001
                logger.warning(f"cmdb reconcile tick failed: {_e}")

        cmdb_scheduler.add_job(
            _cmdb_reconcile_tick, trigger=_CmdbTrig(minutes=5), id="cmdb_reconcile_tick",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60),
            max_instances=1, coalesce=True,
        )
        cmdb_scheduler.start()
        logger.info("CMDB entity-resolution scheduler started (interval: 5m)")
    except Exception as e:
        logger.error(f"Failed to start CMDB scheduler: {e}")

    # P0.2: dead man's switch (ogni 5 min) + prova allarme settimanale (lunedi' 9:00 Europe/Rome)
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler as _GuardSched
        from apscheduler.triggers.interval import IntervalTrigger as _GuardTrig
        from apscheduler.triggers.cron import CronTrigger as _GuardCron
        import engine_heartbeat as _hb
        import alert_chain_test as _act
        guard_scheduler = _GuardSched()

        async def _deadman_tick():
            await _hb.check_tick(db)

        async def _weekly_chain_test():
            await _act.run_chain_test(db, trigger="weekly")

        guard_scheduler.add_job(_deadman_tick, trigger=_GuardTrig(minutes=5), id="deadman_tick",
                                next_run_time=datetime.now(timezone.utc) + timedelta(minutes=5),
                                max_instances=1, coalesce=True)
        guard_scheduler.add_job(_weekly_chain_test, trigger=_GuardCron(day_of_week="mon", hour=9, minute=0,
                                                                       timezone="Europe/Rome"),
                                id="weekly_chain_test", max_instances=1, coalesce=True)
        guard_scheduler.start()
        logger.info("Alert guard started (dead man's switch: 5m, prova allarme: lunedi' 09:00)")
    except Exception as e:
        logger.error(f"Failed to start alert guard: {e}")

    try:
        from migrations_oneshot import run_all as _run_migrations
        await _run_migrations(db)
    except Exception as e:
        logger.error(f"One-shot migrations failed: {e}")

@app.on_event("shutdown")
async def shutdown_db_client():
    try:
        if 'background_leader' in globals() and background_leader:
            await background_leader.release()
    except Exception:
        pass
    redfish_poller.stop_scheduler()
    try:
        if 'connector_watchdog' in globals() and connector_watchdog:
            connector_watchdog.stop()
    except Exception:
        pass
    try:
        if 'escalation_scheduler' in globals() and escalation_scheduler:
            await escalation_scheduler.stop()
    except Exception:
        pass
    mongo_client.close()
