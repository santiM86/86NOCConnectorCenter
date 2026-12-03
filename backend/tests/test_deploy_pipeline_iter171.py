"""Pipeline di deploy: handler unico, log non pubblici, nessun secret hardcoded, extra-index, esito reale.
Esegui: cd /app/backend && python -m pytest -v tests/test_deploy_pipeline_iter171.py
"""
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, "/app/backend")
ROOT = Path("/app")
SECRET = "test-secret-" + "x" * 24


@pytest.fixture(scope="module")
def app():
    from server import app as _app
    return _app


@pytest.fixture()
def client(app, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import routes.github_deploy as gd
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(gd, "STATE_DIR", tmp_path / ".deploy")
    script = tmp_path / "auto-deploy.sh"
    script.write_text("#!/bin/bash\nexit 0\n")
    monkeypatch.setattr(gd, "DEPLOY_SCRIPT", str(script))
    launched = []

    class _R:
        returncode, stderr = 0, ""
    monkeypatch.setattr(gd.subprocess, "run", lambda cmd, **k: launched.append(cmd) or _R())
    c = TestClient(app)
    c.launched = launched
    return c


def _sig(data: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), data, hashlib.sha256).hexdigest()


# ── 1. Handler unico sul path ──────────────────────────────────────────────────
def test_single_handler_on_webhook_path(app):
    hits = [r for r in app.routes if getattr(r, "path", "") == "/api/webhooks/github-deploy" and "POST" in getattr(r, "methods", set())]
    assert len(hits) == 1, [getattr(r, "endpoint", None) for r in hits]
    assert hits[0].endpoint.__module__ == "routes.github_deploy"


def test_no_legacy_handler_in_server_py():
    src = (ROOT / "backend/server.py").read_text()
    assert not re.search(r"@app\.(post|get)\(\s*[\"']/api/webhooks/github-deploy", src)
    assert "deploy.sh" not in src


# ── 2. Log/storico non pubblici ────────────────────────────────────────────────
def test_no_public_logs_route(app):
    assert not [r for r in app.routes if "github-deploy-logs" in getattr(r, "path", "")]


@pytest.mark.parametrize("path", ["/api/webhooks/github-deploy/audit", "/api/deploy/github/audit",
                                  "/api/webhooks/github-deploy/health", "/api/webhooks/github-deploy-logs"])
def test_logs_and_audit_require_auth(client, path):
    r = client.get(path)
    assert r.status_code in (401, 403, 404, 405), (path, r.status_code)
    assert "log" not in (r.text or "").lower() or r.status_code >= 400


def test_status_requires_signature(client):
    r = client.get(f"/api/deploy/github/status/{'a' * 32}")
    assert r.status_code == 401


# ── 3. Nessun secret hardcoded / 503 senza secret ──────────────────────────────
def test_no_hardcoded_secrets_in_code():
    files = list((ROOT / "backend").rglob("*.py")) + list((ROOT / "scripts").glob("*.sh")) + list((ROOT / ".github").rglob("*.yml"))
    bad = []
    for f in files:
        if "/tests/" in str(f) or "node_modules" in str(f):
            continue
        t = f.read_text(errors="ignore")
        if "NOC-deploy-token" in t or re.search(r"(WEBHOOK_SECRET|DEPLOY_SECRET)[\"']\s*,\s*[\"'][^\"']+[\"']", t):
            bad.append(str(f))
    assert not bad, bad


def test_endpoints_503_without_secret(client, monkeypatch):
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    assert client.post("/api/webhooks/github-deploy", content=b"{}").status_code == 503
    assert client.post("/api/deploy/github/ci", content=b"{}").status_code == 503
    t = str(int(time.time()))
    assert client.get(f"/api/deploy/github/status/{'a' * 32}", headers={"X-Argus-Timestamp": t}).status_code == 503


# ── 4. requirements con extra-index Emergent ───────────────────────────────────
def test_requirements_extra_index():
    lines = (ROOT / "backend/requirements.txt").read_text().splitlines()
    assert lines[0].strip() == "--extra-index-url https://d33sy5i8bnduwe.cloudfront.net/simple/"
    assert any(line.startswith("emergentintegrations==") for line in lines)


# ── 5. CI: firma, anti-replay, lancio, stato, report con alert ─────────────────
def test_ci_flow_and_failure_alert(app, monkeypatch, tmp_path):
    import asyncio
    import httpx
    from motor.motor_asyncio import AsyncIOMotorClient
    import routes.github_deploy as gd
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(gd, "STATE_DIR", tmp_path / ".deploy")
    script = tmp_path / "auto-deploy.sh"
    script.write_text("#!/bin/bash\nexit 0\n")
    monkeypatch.setattr(gd, "DEPLOY_SCRIPT", str(script))
    launched, alerts = [], []

    class _R:
        returncode, stderr = 0, ""
    monkeypatch.setattr(gd.subprocess, "run", lambda cmd, **k: launched.append(cmd) or _R())

    async def _alert(st):
        alerts.append(st)
    monkeypatch.setattr(gd, "_deploy_alert", _alert)

    async def main():
        tdb = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
        monkeypatch.setattr(gd, "db", tdb)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            sha = "a" * 40
            body = json.dumps({"sha": sha, "ts": int(time.time()), "run_id": "1", "actor": "t"}).encode()
            assert (await c.post("/api/deploy/github/ci", content=body, headers={"X-Argus-Signature": "sha256=bad"})).status_code == 401
            old = json.dumps({"sha": sha, "ts": int(time.time()) - 3600}).encode()
            assert (await c.post("/api/deploy/github/ci", content=old, headers={"X-Argus-Signature": _sig(old)})).status_code == 401
            r = await c.post("/api/deploy/github/ci", content=body, headers={"X-Argus-Signature": _sig(body)})
            assert r.status_code == 202, r.text
            did = r.json()["deploy_id"]
            assert launched and launched[-1][-1] == f"noc-deploy@{did}.service"
            body2 = json.dumps({"sha": "b" * 40, "ts": int(time.time())}).encode()
            assert (await c.post("/api/deploy/github/ci", content=body2, headers={"X-Argus-Signature": _sig(body2)})).status_code == 409
            st = gd.read_status(did)
            gd._write_status(did, {**st, "status": "failed", "exit_code": 2, "step": "pip", "error": "pip install fallito"})
            t = str(int(time.time()))
            s = await c.get(f"/api/deploy/github/status/{did}", headers={"X-Argus-Timestamp": t, "X-Argus-Signature": _sig(f"{did}:{t}".encode())})
            assert s.status_code == 200 and s.json()["status"] == "failed" and s.json()["exit_code"] == 2
            assert "report_token" not in s.json()
            assert (await c.post("/api/deploy/github/report", json={"deploy_id": did, "token": "wrong"})).status_code == 401
            assert not alerts
            r = await c.post("/api/deploy/github/report", json={"deploy_id": did, "token": st["report_token"]})
            assert r.status_code == 200 and len(alerts) == 1 and alerts[0]["step"] == "pip"
            # report ripetuto (o finalizzazione al boot) non duplica l'alert
            await c.post("/api/deploy/github/report", json={"deploy_id": did, "token": st["report_token"]})
            assert len(alerts) == 1
            aud = await tdb.github_deploy_audit.find_one({"deploy_id": did, "event": "deploy_finished"}, {"_id": 0})
            assert aud and aud["exit_code"] == 2
            await tdb.github_deploy_audit.delete_many({"deploy_id": did})
    asyncio.run(main())


def test_deploy_alert_is_high_with_telegram(monkeypatch):
    import asyncio
    import routes.github_deploy as gd
    import mac_follow
    got = []

    async def _emit(al):
        got.append(al)
    monkeypatch.setattr(mac_follow, "_emit", _emit)
    asyncio.run(gd._deploy_alert({"step": "pip", "exit_code": 2, "error": "pip install fallito", "target_sha": "a" * 40}))
    assert got and got[0]["severity"] == "high" and got[0]["force_telegram"] and "pip" in got[0]["title"]


# ── 6. auto-deploy.sh: pip KO → stop con errore chiaro, niente build/restart ───
def test_script_stops_on_pip_failure(tmp_path):
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    sh = lambda *a, cwd=None: subprocess.run(a, cwd=cwd, check=True, capture_output=True)
    sh("git", "init", "--bare", "-b", "main", str(origin))
    sh("git", "clone", str(origin), str(repo))
    (repo / "backend").mkdir()
    (repo / "backend/requirements.txt").write_text("emergentintegrations==0.2.0\n")
    (repo / "frontend").mkdir()
    (repo / "frontend/package.json").write_text("{}")
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "add", ".", cwd=repo)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "x", cwd=repo)
    sh("git", "push", "origin", "HEAD:main", cwd=repo)
    venv = tmp_path / "venv/bin"
    venv.mkdir(parents=True)
    (venv / "pip").write_text("#!/bin/bash\necho 'ERROR: No matching distribution found for emergentintegrations==0.2.0'\nexit 1\n")
    (venv / "pip").chmod(0o755)
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    for tool in ("yarn", "sudo"):
        (fakebin / tool).write_text(f"#!/bin/bash\necho CALLED >> {tmp_path}/{tool}.called\n")
        (fakebin / tool).chmod(0o755)
    env = {**os.environ, "NOC_REPO_DIR": str(repo), "NOC_BACKEND_PIP": str(venv / "pip"), "NOC_DEPLOY_STATE_DIR": str(tmp_path / "st"),
           "NOC_REPORT_URL": "http://127.0.0.1:9/none", "PATH": f"{fakebin}:{os.environ['PATH']}"}
    did = "c" * 32
    r = subprocess.run(["bash", "/app/scripts/auto-deploy.sh", did], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2, r.stdout + r.stderr
    st = json.loads((tmp_path / "st" / f"{did}.json").read_text())
    assert st["status"] == "failed" and st["step"] == "pip" and "pip install fallito" in st["error"]
    assert "No matching distribution" in (tmp_path / "st" / f"{did}.log").read_text()
    assert not (tmp_path / "yarn.called").exists() and not (tmp_path / "sudo.called").exists()


# ── 7. Import AI robusti ───────────────────────────────────────────────────────
def test_ai_import_missing_returns_unavailable(monkeypatch):
    import asyncio
    for m in ("emergentintegrations", "emergentintegrations.llm", "emergentintegrations.llm.chat"):
        monkeypatch.setitem(sys.modules, m, None)
    monkeypatch.setenv("EMERGENT_LLM_KEY", "x")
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
        assert "except ImportError" in (ROOT / "backend" / f).read_text()
