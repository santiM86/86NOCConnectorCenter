"""Stato del deploy di produzione (deploy.sh → deploy_status.json) e versione in esecuzione.

- BOOT_COMMIT/STARTED_AT: commit git e ora di avvio di QUESTO processo backend (GET /api/version).
- deploy.sh scrive deploy_status.json (commit, ora, step, esito) nella root del repo.
- Se deploy.sh fallisce chiama il backend (report) → alert HIGH al NOC (Telegram), una volta per commit+step.
- Al boot: un deploy rimasto "restarting" sullo stesso commit in esecuzione viene chiuso come riuscito.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

REPO_DIR = Path(__file__).resolve().parents[1]
STATUS_FILE = REPO_DIR / "deploy_status.json"
STARTED_AT = datetime.now(timezone.utc).isoformat()


def _git_head_from_files() -> Optional[str]:
    """Legge il commit direttamente da .git, senza eseguire git.

    Sotto systemd il PATH del servizio noc-backend contiene solo il venv, quindi `git`
    non si trova: per questo /api/version restituiva commit null e il controllo del
    deploy su GitHub falliva anche quando il deploy era riuscito.
    """
    git_dir = REPO_DIR / ".git"
    try:
        head = (git_dir / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head or None
        ref = head.split(":", 1)[1].strip()
        ref_file = git_dir / ref
        if ref_file.exists():
            return ref_file.read_text().strip() or None
        packed = git_dir / "packed-refs"
        if packed.exists():
            for line in packed.read_text().splitlines():
                if line.endswith(" " + ref):
                    return line.split(" ", 1)[0]
    except Exception:  # noqa: BLE001
        pass
    return None


def _git_head() -> Optional[str]:
    sha = _git_head_from_files()
    if sha:
        return sha
    for git in ("git", "/usr/bin/git", "/usr/local/bin/git"):
        try:
            out = subprocess.run([git, "-C", str(REPO_DIR), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
            if out.stdout.strip():
                return out.stdout.strip()
        except Exception:  # noqa: BLE001
            continue
    return None


BOOT_COMMIT = _git_head()


def read_status() -> Optional[dict]:
    try:
        return json.loads(STATUS_FILE.read_text())
    except Exception:  # noqa: BLE001
        return None


def _write_status(st: dict) -> None:
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    os.replace(tmp, STATUS_FILE)


async def alert_if_failed(db) -> bool:
    """Alert HIGH al NOC se l'ultimo deploy e' fallito (dedup per commit+step). True se inviato."""
    st = read_status()
    if not st or st.get("result") != "failed":
        return False
    key = f"{st.get('commit')}:{st.get('step')}"
    if await db.github_deploy_audit.find_one({"event": "deploy_failed_alert", "key": key}, {"_id": 1}):
        return False
    await db.github_deploy_audit.insert_one({"event": "deploy_failed_alert", "key": key, "status": st,
                                             "at": datetime.now(timezone.utc).isoformat()})
    from mac_follow import _emit
    await _emit({
        "id": str(uuid.uuid4()), "client_id": "__noc__", "client_name": "ARGUS Center", "device_ip": "argus.86bit.it",
        "device_name": "Deploy produzione", "device_type": "server", "severity": "high", "source_type": "deploy_failed",
        "force_telegram": True, "instant": True,
        "title": f"Deploy produzione FALLITO allo step {st.get('step')}",
        "message": f"{st.get('error') or 'errore non specificato'} — commit {str(st.get('commit') or '?')[:7]}. "
                   f"Il backend resta sul codice precedente ({str(BOOT_COMMIT or '?')[:7]}). Log: deploy.log sul server.",
        "status": "active", "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return True


async def notify_success(db, commit: str) -> bool:
    """Messaggio Telegram breve "deploy riuscito" (canale avvisi), una sola volta per commit. True se inviato."""
    now = datetime.now(timezone.utc)
    claim = await db.github_deploy_audit.update_one(
        {"event": "deploy_success_notified", "commit": commit},
        {"$setOnInsert": {"event": "deploy_success_notified", "commit": commit, "at": now.isoformat()}}, upsert=True)
    if claim.upserted_id is None:
        return False
    try:
        from zoneinfo import ZoneInfo
        when = now.astimezone(ZoneInfo("Europe/Rome")).strftime("%d/%m/%Y %H:%M")
    except Exception:  # noqa: BLE001
        when = now.strftime("%d/%m/%Y %H:%M UTC")
    from telegram_notifier import send_telegram_text
    res = await send_telegram_text(db, f"✅ <b>Deploy riuscito</b> — ARGUS ora su <code>{commit[:7]}</code> ({when})")
    await db.github_deploy_audit.update_one({"event": "deploy_success_notified", "commit": commit},
                                            {"$set": {"sent": bool(res.get("success")), "error": res.get("error")}})
    return bool(res.get("success"))


async def finalize_on_boot(db) -> None:
    st = read_status()
    if not st:
        return
    if st.get("result") == "running" and st.get("step") == "restart" and st.get("commit") and st["commit"] == BOOT_COMMIT:
        _write_status({**st, "result": "success", "step": "done", "updated_at": datetime.now(timezone.utc).isoformat()})
        await notify_success(db, st["commit"])
    elif st.get("result") == "failed":
        await alert_if_failed(db)
