"""
github_deploy.py — UNICO punto di deploy automatico del Center (argus.86bit.it)
================================================================================

Flusso consigliato (GitHub Actions con esito reale):
  1. .github/workflows/deploy.yml firma (HMAC-SHA256, secret condiviso) e chiama
     POST /api/deploy/github/ci  {sha, ref, run_id, actor, ts}  → 202 {deploy_id}
  2. Il backend lancia scripts/auto-deploy.sh <deploy_id> tramite l'unit systemd
     `noc-deploy@<id>.service` (cgroup separato: sopravvive al restart di noc-backend).
  3. Lo script scrive lo stato step-by-step in .deploy/<id>.json e a fine corsa
     notifica il backend (POST /api/deploy/github/report, token monouso del deploy).
  4. Il workflow interroga GET /api/deploy/github/status/<id> (firmato HMAC) finché
     il deploy finisce: fallisce se exit code != 0, healthcheck KO o se il backend
     in esecuzione non e' sul commit richiesto.

Compatibilita': POST /api/webhooks/github-deploy (webhook nativo GitHub, firma
X-Hub-Signature-256) resta disponibile e usa lo stesso lancio.

Sicurezza: nessun secret di default; senza GITHUB_WEBHOOK_SECRET tutti gli endpoint
di deploy rispondono 503. Storico e log solo via endpoint admin autenticati (/audit).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets as _secrets
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from database import db
from .auth import get_current_user  # type: ignore

logger = logging.getLogger("noc.routes.github_deploy")
router = APIRouter(tags=["deploy"])

REPO_DIR = os.environ.get("NOC_REPO_DIR", "/home/arslan/86NOCConnectorCenter")
DEPLOY_SCRIPT = os.environ.get("NOC_DEPLOY_SCRIPT", str(Path(REPO_DIR) / "scripts" / "auto-deploy.sh"))
STATE_DIR = Path(os.environ.get("NOC_DEPLOY_STATE_DIR", str(Path(REPO_DIR) / ".deploy")))
DEPLOY_UNIT = "noc-deploy@{id}.service"
MAX_SKEW_S = 300
RUNNING_STALE_S = 20 * 60
FINAL = {"success", "failed"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _boot_commit() -> Optional[str]:
    try:
        return subprocess.run(["git", "-C", REPO_DIR, "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=5).stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


BOOT_COMMIT = _boot_commit()  # commit del codice che questo processo backend sta eseguendo


def _secret() -> str:
    s = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    if not s:
        raise HTTPException(status_code=503, detail="GITHUB_WEBHOOK_SECRET non configurato nel backend .env")
    return s


def _sign(secret: str, data: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()


def _verify_signature(body: bytes, signature: Optional[str], secret: str) -> bool:
    return bool(signature) and signature.startswith("sha256=") and hmac.compare_digest(_sign(secret, body), signature)


def _check_ts(ts: Any) -> None:
    try:
        if abs(time.time() - float(ts)) > MAX_SKEW_S:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="timestamp mancante o scaduto")


# ── Stato deploy su file (sopravvive al restart del backend) ──────────────────
def _safe_id(deploy_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", deploy_id or ""):
        raise HTTPException(status_code=400, detail="deploy_id non valido")
    return deploy_id


def _status_path(deploy_id: str) -> Path:
    return STATE_DIR / f"{deploy_id}.json"


def read_status(deploy_id: str) -> Optional[dict]:
    p = _status_path(deploy_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return None


def _write_status(deploy_id: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = _status_path(deploy_id)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, p)


def _running_deploy() -> Optional[dict]:
    if not STATE_DIR.exists():
        return None
    for p in sorted(STATE_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:5]:
        try:
            st = json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            continue
        if st.get("status") not in FINAL and time.time() - p.stat().st_mtime < RUNNING_STALE_S:
            return st
    return None


def _public_status(st: dict) -> dict:
    keys = ("deploy_id", "status", "step", "exit_code", "error", "healthy", "target_sha", "deployed_sha",
            "reason", "created_at", "updated_at", "finished_at")
    out = {k: st.get(k) for k in keys}
    out["running_commit"] = BOOT_COMMIT
    try:
        log = (STATE_DIR / f"{st['deploy_id']}.log").read_text(errors="replace")
        out["log_tail"] = log[-4000:]
    except Exception:  # noqa: BLE001
        out["log_tail"] = ""
    return out


async def _launch(reason: str, actor: str, target_sha: Optional[str] = None, source: str = "webhook") -> dict:
    """Crea lo stato del deploy e lancia lo script fuori dal cgroup del backend."""
    running = _running_deploy()
    if running:
        raise HTTPException(status_code=409, detail={"msg": "deploy gia' in corso", "deploy_id": running.get("deploy_id")})
    deploy_id = uuid.uuid4().hex
    token = _secrets.token_urlsafe(32)
    st = {"deploy_id": deploy_id, "status": "queued", "step": "queued", "exit_code": None, "error": None, "healthy": None,
          "target_sha": target_sha, "reason": reason, "actor": actor, "source": source, "created_at": _now(),
          "updated_at": _now(), "report_token": token}
    _write_status(deploy_id, st)
    await db.github_deploy_audit.insert_one({"event": "deploy_started", "deploy_id": deploy_id, "reason": reason, "actor": actor,
                                             "source": source, "target_sha": target_sha, "started_at": _now(),
                                             "report_token_hash": hashlib.sha256(token.encode()).hexdigest()})
    if not Path(DEPLOY_SCRIPT).exists():
        await _finalize(deploy_id, {**st, "status": "failed", "exit_code": 10, "step": "launch",
                                    "error": f"script di deploy non trovato: {DEPLOY_SCRIPT}"})
        return {"deploy_id": deploy_id, "launched": False}
    cmd = ["sudo", "-n", "/bin/systemctl", "start", "--no-block", DEPLOY_UNIT.format(id=deploy_id)]
    rc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if rc.returncode != 0:
        # Fallback senza unit systemd: sessione separata (il restart di noc-backend potrebbe interromperlo)
        logger.warning("noc-deploy@ unit non disponibile (%s): fallback setsid", rc.stderr.strip()[:200])
        subprocess.Popen(["bash", DEPLOY_SCRIPT, deploy_id], cwd=REPO_DIR, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "NOC_DEPLOY_STATE_DIR": str(STATE_DIR)})
    return {"deploy_id": deploy_id, "launched": True}


async def _deploy_alert(st: dict) -> None:
    try:
        from mac_follow import _emit
        await _emit({
            "id": str(uuid.uuid4()), "client_id": "__noc__", "client_name": "ARGUS Center", "device_ip": "argus.86bit.it",
            "device_name": "Deploy produzione", "device_type": "server", "severity": "high", "source_type": "deploy_failed",
            "force_telegram": True, "instant": True,
            "title": f"Deploy produzione FALLITO allo step {st.get('step')} (exit {st.get('exit_code')})",
            "message": f"{st.get('error') or 'errore non specificato'}. Commit {str(st.get('target_sha') or st.get('deployed_sha') or '?')[:7]}. "
                       f"Il backend continua con il codice precedente finche' il deploy non va a buon fine. Dettagli: Impostazioni → Deploy (audit).",
            "status": "active", "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None, "created_at": _now(),
        })
    except Exception as e:  # noqa: BLE001
        logger.error("deploy alert non inviato: %s", e)


async def _finalize(deploy_id: str, st: dict) -> None:
    st = {**st, "finished_at": st.get("finished_at") or _now(), "updated_at": _now(), "reported": True}
    _write_status(deploy_id, st)
    if await db.github_deploy_audit.find_one({"event": "deploy_finished", "deploy_id": deploy_id}, {"_id": 1}):
        return
    log_tail = _public_status(st).get("log_tail", "")
    await db.github_deploy_audit.insert_one({"event": "deploy_finished", "deploy_id": deploy_id, "status": st.get("status"),
                                             "exit_code": st.get("exit_code"), "step": st.get("step"), "error": st.get("error"),
                                             "healthy": st.get("healthy"), "target_sha": st.get("target_sha"),
                                             "finished_at": st["finished_at"], "started_at": st.get("created_at"), "log": log_tail})
    if st.get("status") == "failed":
        await _deploy_alert(st)


async def finalize_pending_on_boot() -> None:
    """Al boot: chiude i deploy rimasti senza report (es. script interrotto dal restart) e manda l'alert se falliti."""
    if not STATE_DIR.exists():
        return
    for p in STATE_DIR.glob("*.json"):
        try:
            st = json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            continue
        if st.get("reported"):
            continue
        if st.get("status") in FINAL:
            await _finalize(st["deploy_id"], st)
        elif st.get("status") == "restarting" and st.get("deployed_sha") and st.get("deployed_sha") == BOOT_COMMIT:
            await _finalize(st["deploy_id"], {**st, "status": "success", "exit_code": 0, "healthy": True, "step": "done"})


# ── Endpoint ──────────────────────────────────────────────────────────────────
@router.post("/api/deploy/github/ci")
async def github_deploy_ci(request: Request, x_argus_signature: Optional[str] = Header(default=None)) -> JSONResponse:
    """Chiamato da GitHub Actions. Body firmato HMAC (header X-Argus-Signature), con ts anti-replay."""
    secret = _secret()
    body = await request.body()
    if not _verify_signature(body, x_argus_signature, secret):
        raise HTTPException(status_code=401, detail="firma non valida")
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="payload non JSON")
    _check_ts(payload.get("ts"))
    sha = str(payload.get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise HTTPException(status_code=400, detail="sha non valido")
    res = await _launch(reason=f"GitHub Actions run {payload.get('run_id')} ({sha[:7]})", actor=str(payload.get("actor") or "github"),
                        target_sha=sha, source="actions")
    return JSONResponse({"ok": True, **res}, status_code=202)


@router.get("/api/deploy/github/status/{deploy_id}")
async def github_deploy_status(deploy_id: str, x_argus_signature: Optional[str] = Header(default=None),
                               x_argus_timestamp: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """Stato di un deploy per il polling del workflow. Firma HMAC di "<deploy_id>:<timestamp>"."""
    secret = _secret()
    _check_ts(x_argus_timestamp)
    if not _verify_signature(f"{deploy_id}:{x_argus_timestamp}".encode(), x_argus_signature, secret):
        raise HTTPException(status_code=401, detail="firma non valida")
    st = read_status(_safe_id(deploy_id))
    if not st:
        raise HTTPException(status_code=404, detail="deploy non trovato")
    return _public_status(st)


@router.post("/api/deploy/github/report")
async def github_deploy_report(request: Request) -> Dict[str, Any]:
    """Esito finale inviato da auto-deploy.sh (token monouso del deploy)."""
    data = await request.json()
    deploy_id = _safe_id(str(data.get("deploy_id") or ""))
    st = read_status(deploy_id)
    if not st or not hmac.compare_digest(str(st.get("report_token") or ""), str(data.get("token") or "")):
        raise HTTPException(status_code=401, detail="token non valido")
    await _finalize(deploy_id, st)
    return {"ok": True}


@router.post("/api/webhooks/github-deploy")
@router.post("/api/deploy/github")
async def github_deploy_webhook(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(default=None),
    x_github_event: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Webhook nativo GitHub (firma X-Hub-Signature-256). Path storico mantenuto."""
    secret = _secret()
    body = await request.body()
    if not _verify_signature(body, x_hub_signature_256, secret):
        await db.github_deploy_audit.insert_one({"event": "signature_invalid", "github_event": x_github_event, "received_at": _now(),
                                                 "remote": request.client.host if request.client else "?"})
        raise HTTPException(status_code=401, detail="invalid HMAC signature")
    if x_github_event == "ping":
        return JSONResponse({"ok": True, "pong": True})
    if x_github_event != "push":
        return JSONResponse({"ok": True, "ignored": f"event={x_github_event}"})
    try:
        payload: Dict[str, Any] = json.loads(body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="payload non JSON")
    ref = payload.get("ref", "")
    allowed = [r.strip() for r in os.environ.get("NOC_DEPLOY_REFS", "refs/heads/main").split(",")]
    if ref not in allowed:
        return JSONResponse({"ok": True, "skipped": ref})
    pusher = payload.get("pusher", {}).get("name", "?")
    sha = payload.get("after") or payload.get("head_commit", {}).get("id")
    res = await _launch(reason=f"push by {pusher} ({str(sha)[:7]})", actor=pusher, target_sha=sha, source="webhook")
    return JSONResponse({"ok": True, "queued": True, **res}, status_code=202)


def _require_admin(user: dict) -> None:
    if (user.get("role") or "").lower() not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="admin only")


@router.post("/api/webhooks/github-deploy/trigger")
@router.post("/api/deploy/github/trigger")
async def github_deploy_manual_trigger(current_user: dict = Depends(get_current_user)) -> JSONResponse:
    _require_admin(current_user)
    _secret()
    actor = current_user.get("email") or current_user.get("id") or "admin"
    res = await _launch(reason="manual trigger", actor=actor, source="manual")
    return JSONResponse({"ok": True, "queued": True, "actor": actor, **res}, status_code=202)


@router.get("/api/webhooks/github-deploy/audit")
@router.get("/api/deploy/github/audit")
async def github_deploy_audit(limit: int = 20, current_user: dict = Depends(get_current_user)) -> Dict[str, Any]:
    """Storico e log dei deploy: solo admin autenticati."""
    _require_admin(current_user)
    items = await db.github_deploy_audit.find({}, {"_id": 0, "report_token_hash": 0}).sort(
        [("finished_at", -1), ("started_at", -1)]).limit(min(max(limit, 1), 100)).to_list(None)
    return {"items": items, "count": len(items), "running_commit": BOOT_COMMIT}


@router.get("/api/webhooks/github-deploy/health")
@router.get("/api/deploy/github/health")
async def github_deploy_health(current_user: dict = Depends(get_current_user)) -> Dict[str, Any]:
    """Pre-flight della configurazione (solo admin)."""
    _require_admin(current_user)
    script_ok = Path(DEPLOY_SCRIPT).exists()
    unit_ok = Path("/etc/systemd/system/noc-deploy@.service").exists()
    return {
        "ok": bool(os.environ.get("GITHUB_WEBHOOK_SECRET")) and script_ok and unit_ok and shutil.which("git") is not None,
        "webhook_secret_configured": bool(os.environ.get("GITHUB_WEBHOOK_SECRET")),
        "deploy_script_exists": script_ok,
        "deploy_unit_installed": unit_ok,
        "git_available": shutil.which("git") is not None,
        "running_commit": BOOT_COMMIT,
    }
