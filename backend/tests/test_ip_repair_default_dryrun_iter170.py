# API tests iter170: /api/admin/ip-repair defaults to dry_run=true when field omitted; DB unchanged
import os
import uuid
from datetime import datetime, timezone

import pyotp
import pytest
import requests
from pymongo import MongoClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
ADMIN_EMAIL = "info@86bit.it"
ADMIN_PW = "Ariel17051986@!@86"
TOTP = "NMHDJNO53WLTOSREUXWERE6FDH5TAKC3"

mdb = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
RUN = uuid.uuid4().hex[:8]
CID = f"TEST_iter170_{RUN}"
DEV_ID = f"TEST_dev170_{RUN}"
MAC = f"02:70:{RUN[0:2]}:{RUN[2:4]}:{RUN[4:6]}:{RUN[6:8]}"
NOW = datetime.now(timezone.utc).isoformat()


@pytest.fixture(scope="module")
def admin():
    s = requests.Session()
    r = s.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PW})
    assert r.status_code == 200, r.text
    d = r.json()
    tok = d.get("token")
    if d.get("requires_2fa"):
        r2 = s.post(f"{API}/auth/verify-2fa", json={"code": pyotp.TOTP(TOTP).now()}, headers={"Authorization": f"Bearer {tok}"})
        assert r2.status_code == 200, r2.text
        tok = r2.json()["token"]
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


@pytest.fixture(scope="module", autouse=True)
def seed():
    mdb.clients.insert_one({"id": CID, "name": f"TEST_Client170_{RUN}"})
    mdb.managed_devices.insert_one({"id": DEV_ID, "client_id": CID, "name": "TEST_Dev170", "device_type": "server",
                                    "ip": "10.170.2.109", "ip_address": "10.170.2.109", "mac": MAC})
    mdb.devices.insert_one({"id": f"TEST_d170_{RUN}", "client_id": CID, "ip_address": "10.170.2.109", "name": "TEST_Dev170"})
    yield
    for c in ("managed_devices", "devices", "alerts"):
        mdb[c].delete_many({"client_id": CID})
    mdb.clients.delete_one({"id": CID})


def _snapshot():
    md = mdb.managed_devices.find_one({"id": DEV_ID}, {"_id": 0})
    dv = mdb.devices.find_one({"client_id": CID}, {"_id": 0})
    return md, dv


def test_repair_without_dry_run_field_is_dry(admin):
    before = _snapshot()
    r = admin.post(f"{API}/admin/ip-repair", json={"mac": MAC, "primary_ip": "10.170.10.13", "client_id": CID,
                                                    "secondary_ip": "10.170.2.109", "secondary_vlan": "1", "secondary_mode": "dhcp"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] is True
    assert "applied" not in d
    assert d["current_primary_ip"] == "10.170.2.109" and d["new_primary_ip"] == "10.170.10.13"
    assert any(p["collection"] == "devices.ip_address" and p["on_wrong_ip"] == 1 for p in d["rekey_plan"])
    assert _snapshot() == before


def test_repair_dry_run_explicit_true_no_change(admin):
    before = _snapshot()
    r = admin.post(f"{API}/admin/ip-repair", json={"mac": MAC.upper(), "primary_ip": "10.170.10.13", "client_id": CID, "dry_run": True})
    assert r.status_code == 200 and r.json()["dry_run"] is True
    assert _snapshot() == before


def test_repair_invalid_mode_422(admin):
    r = admin.post(f"{API}/admin/ip-repair", json={"mac": MAC, "primary_ip": "10.170.10.13", "client_id": CID, "secondary_mode": "foo"})
    assert r.status_code == 422
    assert _snapshot()[0]["ip"] == "10.170.2.109"
