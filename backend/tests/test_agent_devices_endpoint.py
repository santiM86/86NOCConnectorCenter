"""GET /api/agent/devices: token agent in header, solo il suo cliente, paginato, campi minimi; token mai nei log."""
import logging
import os
import uuid
from datetime import datetime, timezone

import pytest
import requests
from pymongo import MongoClient

BASE = os.environ["REACT_APP_BACKEND_URL"].rstrip("/")
DB = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
RUN = uuid.uuid4().hex[:8]
CA, CB = f"agdev-a-{RUN}", f"agdev-b-{RUN}"
TOK, REVOKED, KEY_B = f"agtok-{RUN}", f"agrev-{RUN}", f"noc_agkey_{RUN}"
URL = f"{BASE}/api/agent/devices"


def _dev(cid, ip, name):
    return {"id": str(uuid.uuid4()), "client_id": cid, "name": name, "device_type": "server", "ip_address": ip,
            "hostname": name.lower(), "location": "", "created_at": datetime.now(timezone.utc).isoformat()}


@pytest.fixture(scope="module", autouse=True)
def seed():
    DB.clients.insert_many([{"id": CA, "name": "Cliente A test"}, {"id": CB, "name": "Cliente B test", "api_key": KEY_B}])
    DB.devices.insert_many([_dev(CA, "10.77.0.1", "SRV-A1"), _dev(CA, "10.77.0.2", "SRV-A2"), _dev(CB, "10.78.0.1", "SRV-B1")])
    DB.agent_tokens.insert_many([{"token": TOK, "client_id": CA, "agent_id": f"ag-{RUN}"},
                                 {"token": REVOKED, "client_id": CA, "agent_id": f"ag2-{RUN}", "revoked": True}])
    yield
    DB.clients.delete_many({"id": {"$in": [CA, CB]}})
    DB.devices.delete_many({"client_id": {"$in": [CA, CB]}})
    DB.agent_tokens.delete_many({"token": {"$in": [TOK, REVOKED]}})


def test_denied_without_valid_token():
    assert requests.get(URL, timeout=20).status_code == 401
    assert requests.get(URL, headers={"X-Agent-Token": REVOKED}, timeout=20).status_code == 401
    assert requests.get(URL, headers={"X-Agent-Token": "nope"}, timeout=20).status_code == 401
    r = requests.get(URL, params={"token": TOK}, timeout=20)
    assert r.status_code == 400 and "X-Agent-Token" in r.json()["detail"]


def test_only_own_client_minimal_fields_paginated():
    r = requests.get(URL, headers={"X-Agent-Token": TOK}, params={"size": 1, "client_id": CB}, timeout=30)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["total"] == 2 and d["pages"] == 2 and d["page"] == 1 and len(d["items"]) == 1
    assert set(d["items"][0]) == {"ip", "name", "status", "last_poll_at", "latency_ms", "device_type"}
    r2 = requests.get(URL, headers={"X-Agent-Token": TOK}, params={"size": 1, "page": 2}, timeout=30).json()
    ips = {d["items"][0]["ip"], r2["items"][0]["ip"]}
    assert ips == {"10.77.0.1", "10.77.0.2"}


def test_client_api_key_scoped_to_that_client():
    d = requests.get(URL, headers={"X-Agent-Token": KEY_B}, timeout=30).json()
    assert [i["ip"] for i in d["items"]] == ["10.78.0.1"] and d["total"] == 1


def test_token_masked_in_access_log():
    from routes.agent_devices import MaskTokenFilter
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4", "GET", f"/api/devices?token={TOK}&x=1", "1.1", 401), None)
    MaskTokenFilter().filter(rec)
    assert TOK not in rec.getMessage() and "token=***&x=1" in rec.getMessage()
