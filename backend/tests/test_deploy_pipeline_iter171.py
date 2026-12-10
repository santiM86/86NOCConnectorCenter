import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""Deploy produzione (flusso esistente token + deploy.sh) — iter171.
Esegui: cd /app/backend && python -m pytest -v tests/test_deploy_pipeline_iter171.py
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, f"{_ROOT}/backend")
ROOT = Path(_ROOT)
TOKEN = "tok-" + "z" * 28


@pytest.fixture(scope="module")
def app():
    from server import app as _app
    return _app


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient
    return TestClient(app)


# ── Handler unico sul path ─────────────────────────────────────────────────────
def test_single_handler_on_webhook_path(app):
    hits = [r for r in app.routes if getattr(r, "path", "") == "/api/webhooks/github-deploy" and "POST" in getattr(r, "methods", set())]
    assert len(hits) == 1, [r.endpoint for r in hits]
    assert hits[0].endpoint.__name__ == "github_webhook_deploy" and hits[0].endpoint.__module__ == "server"
    src = (ROOT / "backend/routes/github_deploy.py").read_text()
    assert '@router.post("/api/webhooks/github-deploy")' not in src


# ── Log non pubblico ───────────────────────────────────────────────────────────
def test_logs_endpoint_requires_auth(client):
    assert client.get("/api/webhooks/github-deploy-logs").status_code in (401, 403)


def test_logs_endpoint_admin_only(app, client):
    from deps import get_current_user
    app.dependency_overrides[get_current_user] = lambda: {"role": "viewer"}
    try:
        assert client.get("/api/webhooks/github-deploy-logs").status_code == 403
        app.dependency_overrides[get_current_user] = lambda: {"role": "admin"}
        r = client.get("/api/webhooks/github-deploy-logs")
        assert r.status_code == 200 and "Deployment Logs" in r.text
    finally:
        app.dependency_overrides.clear()


# ── Nessun secret hardcoded, 503 senza secret, compare_digest ──────────────────
def test_no_hardcoded_secrets_in_code():
    files = list((ROOT / "backend").glob("*.py")) + list((ROOT / "backend/routes").glob("*.py")) + [ROOT / "deploy.sh"] \
        + list((ROOT / ".github/workflows").glob("*.yml"))
    bad = [str(f) for f in files if "NOC-deploy-token" in f.read_text(errors="ignore")
           or re.search(r"environ\.get\(\s*[\"'](WEBHOOK_SECRET|GITHUB_WEBHOOK_SECRET)[\"']\s*,\s*[\"'][^\"']+[\"']", f.read_text(errors="ignore"))]
    assert not bad, bad
    assert "compare_digest" in (ROOT / "backend/server.py").read_text()


def test_webhook_503_without_secret(client, monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    assert client.post("/api/webhooks/github-deploy?token=x").status_code == 503
    assert client.get("/api/webhooks/github-deploy/status?token=x").status_code == 503


def test_webhook_token_check_and_launch(client, monkeypatch):
    import server
    monkeypatch.setenv("WEBHOOK_SECRET", TOKEN)
    launched = []
    monkeypatch.setattr(server.subprocess, "Popen", lambda cmd, **k: launched.append(cmd))
    assert client.post("/api/webhooks/github-deploy").status_code == 403
    assert client.post("/api/webhooks/github-deploy?token=wrong").status_code == 403
    assert not launched
    r = client.post(f"/api/webhooks/github-deploy?token={TOKEN}")
    assert r.status_code == 200 and launched == [["/bin/bash", "/home/arslan/86NOCConnectorCenter/deploy.sh"]]
    st = client.get(f"/api/webhooks/github-deploy/status?token={TOKEN}")
    assert st.status_code == 200 and "running_commit" in st.json()
    assert client.get("/api/webhooks/github-deploy/status?token=wrong").status_code == 403


# ── requirements solo da PyPI pubblico (niente index privati Emergent) ─────────
def test_requirements_public_only():
    lines = (ROOT / "backend/requirements.txt").read_text().splitlines()
    assert not any(line.strip().startswith(("--extra-index-url", "--index-url", "-i ")) for line in lines)
    assert not any(line.startswith("emergentintegrations") for line in lines)
    assert any(line.startswith("anthropic==") for line in lines)


# ── /api/version ───────────────────────────────────────────────────────────────
def test_version_endpoint(client):
    r = client.get("/api/version")
    head = subprocess.run(["git", "-C", _ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert r.status_code == 200 and r.json()["commit"] == head and r.json()["started_at"]


def test_workflow_fails_if_commit_not_running():
    wf = (ROOT / ".github/workflows/deploy.yml").read_text()
    assert "--fail-with-body" in wf and "/api/version" in wf and "exit 1" in wf and "github-deploy/status" in wf
    assert "secrets.WEBHOOK_SECRET" in wf


# ── deploy.sh: pip KO → errore chiaro, stato failed, alert, niente build/restart ──
class _Capture(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):  # noqa: N802
        _Capture.calls.append(dict(self.headers))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"alert_sent": true}')

    def log_message(self, *a):
        pass


def test_deploy_sh_stops_on_pip_failure(tmp_path):
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    git = lambda *a, cwd=None: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True, capture_output=True)
    git("init", "--bare", "-b", "main", str(origin))
    git("clone", str(origin), str(repo))
    (repo / "backend/venv/bin").mkdir(parents=True)
    (repo / "backend/requirements.txt").write_text("emergentintegrations==0.2.0\n")
    (repo / "frontend").mkdir()
    (repo / "frontend/package.json").write_text("{}")
    (repo / ".gitignore").write_text("backend/venv/\nbackend/.env\ndeploy.log\ndeploy_status.json\n")
    git("add", ".", cwd=repo)
    git("commit", "-m", "x", cwd=repo)
    git("push", "origin", "HEAD:main", cwd=repo)
    pip = repo / "backend/venv/bin/pip"
    pip.write_text("#!/bin/bash\necho 'ERROR: No matching distribution found for emergentintegrations==0.2.0'\nexit 1\n")
    pip.chmod(0o755)
    (repo / "backend/.env").write_text(f'WEBHOOK_SECRET="{TOKEN}"\n')
    srv = HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Capture.calls.clear()
    env = {**os.environ, "NOC_REPO_DIR": str(repo), "HOME": str(tmp_path),
           "NOC_DEPLOY_REPORT_URL": f"http://127.0.0.1:{srv.server_port}/report"}
    r = subprocess.run(["bash", f"{_ROOT}/deploy.sh"], env=env, capture_output=True, text=True, timeout=60)
    srv.shutdown()
    log = (repo / "deploy.log").read_text()
    assert r.returncode != 0, log
    st = json.loads((repo / "deploy_status.json").read_text())
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert st["result"] == "failed" and st["step"] == "pip" and st["commit"] == head and "pip install fallito" in st["error"], st
    assert "[ERRORE] pip install fallito" in log and "No matching distribution" in log
    assert "Building frontend" not in log and "Restarting backend" not in log
    assert _Capture.calls and _Capture.calls[0].get("X-Deploy-Token") == TOKEN


# ── Stato al boot e alert NOC (una sola volta per commit+step) ─────────────────
def test_deploy_status_boot_and_alert(tmp_path, monkeypatch):
    import deploy_status as ds
    import mac_follow
    sent = []

    async def _emit(al):
        sent.append(al)
    monkeypatch.setattr(mac_follow, "_emit", _emit)
    monkeypatch.setattr(ds, "STATUS_FILE", tmp_path / "deploy_status.json")

    class _Audit:
        docs = []

        async def find_one(self, q, *a):
            return next((d for d in self.docs if d.get("key") == q.get("key")), None)

        async def insert_one(self, d):
            self.docs.append(d)

        async def update_one(self, q, u, upsert=False):
            return await _fake_update(self.docs, q, u, upsert)

    class _DB:
        github_deploy_audit = _Audit()
    db = _DB()
    import telegram_notifier

    async def _tg(*a, **k):
        return {"success": True}
    monkeypatch.setattr(telegram_notifier, "send_telegram_text", _tg)
    ds._write_status({"commit": ds.BOOT_COMMIT, "step": "restart", "result": "running"})
    asyncio.run(ds.finalize_on_boot(db))
    assert ds.read_status()["result"] == "success" and not sent
    ds._write_status({"commit": "b" * 40, "step": "pip", "result": "failed", "error": "pip install fallito"})
    assert asyncio.run(ds.alert_if_failed(db)) is True
    assert asyncio.run(ds.alert_if_failed(db)) is False
    assert len(sent) == 1 and sent[0]["severity"] == "high" and sent[0]["force_telegram"] and "pip" in sent[0]["title"]


class _UpdRes:
    def __init__(self, upserted_id=None):
        self.upserted_id = upserted_id


async def _fake_update(docs, q, u, upsert):
    """update_one minimale (match per uguaglianza, $set/$setOnInsert, upsert)."""
    for d in docs:
        if all(d.get(k) == v for k, v in q.items()):
            d.update(u.get("$set", {}))
            return _UpdRes()
    if upsert:
        docs.append({**q, **u.get("$setOnInsert", {}), **u.get("$set", {})})
        return _UpdRes(upserted_id=len(docs))
    return _UpdRes()


# ── Messaggio "deploy riuscito" su Telegram: una sola volta per commit ─────────
def test_deploy_success_telegram_once_per_commit(tmp_path, monkeypatch):
    import deploy_status as ds
    import telegram_notifier
    msgs = []

    async def _tg(db, text, **k):
        msgs.append(text)
        return {"success": True}
    monkeypatch.setattr(telegram_notifier, "send_telegram_text", _tg)
    monkeypatch.setattr(ds, "STATUS_FILE", tmp_path / "deploy_status.json")
    sha = "1234567" + "a" * 33
    monkeypatch.setattr(ds, "BOOT_COMMIT", sha)

    class _Audit:
        docs = []

        async def update_one(self, q, u, upsert=False):
            return await _fake_update(self.docs, q, u, upsert)

    class _DB:
        github_deploy_audit = _Audit()
    db = _DB()
    # deploy arrivato al restart sul commit in esecuzione → successo + 1 messaggio
    ds._write_status({"commit": sha, "step": "restart", "result": "running"})
    asyncio.run(ds.finalize_on_boot(db))
    assert ds.read_status()["result"] == "success"
    assert len(msgs) == 1 and "Deploy riuscito" in msgs[0] and "1234567" in msgs[0] and sha not in msgs[0]
    assert re.search(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}", msgs[0])
    # riavvii successivi dello stesso commit (anche con stato riportato a restart) → nessun altro messaggio
    asyncio.run(ds.finalize_on_boot(db))
    ds._write_status({"commit": sha, "step": "restart", "result": "running"})
    asyncio.run(ds.finalize_on_boot(db))
    assert len(msgs) == 1
    # deploy su un commit diverso da quello in esecuzione → nessun messaggio di successo
    ds._write_status({"commit": "f" * 40, "step": "restart", "result": "running"})
    asyncio.run(ds.finalize_on_boot(db))
    assert len(msgs) == 1 and ds.read_status()["result"] == "running"
    sent_doc = [d for d in db.github_deploy_audit.docs if d["event"] == "deploy_success_notified"]
    assert len(sent_doc) == 1 and sent_doc[0]["sent"] is True


# ── Import AI robusti ──────────────────────────────────────────────────────────
def test_ai_without_key_returns_unavailable(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_PROVIDER", "EMERGENT_LLM_KEY"):
        monkeypatch.delenv(k, raising=False)
    import incident_engine

    class _Coll:
        async def find_one(self, *a, **k):
            return {"id": "i1", "title": "t", "alert_ids": []}

        def find(self, *a, **k):
            class _C:
                async def to_list(self, n):
                    return []
            return _C()

    class _DB:
        incidents = alerts = _Coll()
    monkeypatch.setattr(incident_engine, "db", _DB())
    with pytest.raises(incident_engine.AiUnavailable):
        asyncio.run(incident_engine.investigate("i1", "test"))
    for f in ("routes/ilo_ai.py", "routes/port_ai.py"):
        assert "llm_configured()" in (ROOT / "backend" / f).read_text()
