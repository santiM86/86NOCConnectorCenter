import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
# API tests iter169: multi-interface devices (secondary_ips), promote-interface, ip-repair, auto-moves, ip-follow settings
import os
import sys
import uuid
from datetime import datetime, timezone

import jwt
import pyotp
import pytest
import requests
from pymongo import MongoClient

sys.path.insert(0, f"{_ROOT}/backend")

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
ADMIN_EMAIL = "info@86bit.it"
ADMIN_PW = "Ariel17051986@!@86"
TOTP = "NMHDJNO53WLTOSREUXWERE6FDH5TAKC3"

mdb = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
RUN = uuid.uuid4().hex[:8]
CID = f"TEST_iter169_{RUN}"
MAC = f"02:69:{RUN[0:2]}:{RUN[2:4]}:{RUN[4:6]}:{RUN[6:8]}".lower()
DEV_ID = f"TEST_dev_{RUN}"
OTHER_ID = f"TEST_other_{RUN}"
SWITCH_ID = f"TEST_sw_{RUN}"
USER_ID = f"TEST_user_{RUN}"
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


@pytest.fixture(scope="module")
def tech():
    import deps
    mdb.users.insert_one({"id": USER_ID, "email": f"test_{RUN}@example.com", "name": "TEST_tech", "role": "technician", "is_active": True})
    tok = jwt.encode({"user_id": USER_ID, "email": f"test_{RUN}@example.com", "role": "technician",
                      "exp": int(datetime.now(timezone.utc).timestamp()) + 3600}, deps.JWT_SECRET, algorithm=deps.JWT_ALGORITHM)
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


@pytest.fixture(scope="module", autouse=True)
def seed():
    mdb.clients.insert_one({"id": CID, "name": f"TEST_Client_{RUN}"})
    mdb.managed_devices.insert_many([
        {"id": DEV_ID, "client_id": CID, "name": "TEST_Switch2920", "device_type": "server", "ip": "10.169.1.13",
         "ip_address": "10.169.1.13", "mac": MAC,
         "secondary_ips": [{"ip": "10.169.2.109", "subnet": "10.169.2.0/24", "vlan": "1", "mode": "dhcp", "first_seen": NOW, "last_seen": NOW},
                           {"ip": "10.169.3.5", "subnet": "10.169.3.0/24", "vlan": None, "mode": None, "first_seen": NOW, "last_seen": NOW}]},
        {"id": OTHER_ID, "client_id": CID, "name": "TEST_Other", "device_type": "server", "ip": "10.169.3.5", "ip_address": "10.169.3.5"},
        {"id": SWITCH_ID, "client_id": CID, "name": "TEST_AutoMovedSwitch", "device_type": "switch", "ip": "10.169.9.20",
         "ip_address": "10.169.9.20", "mac": "02:69:aa:bb:cc:" + RUN[:2],
         "ip_history": [{"from": "10.169.8.20", "to": "10.169.9.20", "at": NOW, "source": "discovery"}]},
    ])
    yield
    for c in ("managed_devices", "alerts", "device_status_state", "device_poll_status", "devices", "device_credentials",
              "ilo_status", "switch_ports", "port_memory", "mac_connections", "discovered_endpoints", "deleted_devices"):
        mdb[c].delete_many({"client_id": CID})
    mdb.clients.delete_one({"id": CID})
    mdb.users.delete_one({"id": USER_ID})


# --- interfaces listing
def test_interfaces_listing(admin):
    r = admin.get(f"{API}/devices/by-ip/10.169.1.13/interfaces", params={"client_id": CID})
    assert r.status_code == 200
    d = r.json()
    assert d["device_id"] == DEV_ID and d["primary_ip"] == "10.169.1.13"
    assert d["primary_static"] is False
    assert {s["ip"] for s in d["secondary_ips"]} == {"10.169.2.109", "10.169.3.5"}


def test_interfaces_unknown_ip(admin):
    r = admin.get(f"{API}/devices/by-ip/10.169.250.250/interfaces", params={"client_id": CID})
    assert r.status_code == 200 and r.json()["device_id"] is None and r.json()["secondary_ips"] == []


# --- promote interface
def test_promote_not_secondary_400(admin):
    r = admin.post(f"{API}/devices/{DEV_ID}/promote-interface", json={"ip": "10.169.7.7"})
    assert r.status_code == 400


def test_promote_used_by_other_409(admin):
    r = admin.post(f"{API}/devices/{DEV_ID}/promote-interface", json={"ip": "10.169.3.5"})
    assert r.status_code == 409


def test_promote_unknown_device_404(admin):
    r = admin.post(f"{API}/devices/TEST_nope_{RUN}/promote-interface", json={"ip": "10.169.3.5"})
    assert r.status_code == 404


def test_promote_success_swaps(admin):
    r = admin.post(f"{API}/devices/{DEV_ID}/promote-interface", json={"ip": "10.169.2.109"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    d = admin.get(f"{API}/devices/by-ip/10.169.2.109/interfaces", params={"client_id": CID}).json()
    assert d["device_id"] == DEV_ID and d["primary_ip"] == "10.169.2.109"
    ips = {s["ip"] for s in d["secondary_ips"]}
    assert "10.169.1.13" in ips and "10.169.2.109" not in ips
    md = mdb.managed_devices.find_one({"id": DEV_ID})
    assert md["ip_history"][-1]["source"] == "manual"
    al = mdb.alerts.find_one({"client_id": CID, "source_type": "mac_follow_ip_update"})
    assert al is not None and "prenotazione DHCP" not in al["message"]


# --- ip repair
def test_repair_non_admin_403(tech):
    r = tech.post(f"{API}/admin/ip-repair", json={"mac": MAC, "primary_ip": "10.169.1.13", "client_id": CID})
    assert r.status_code == 403


def test_repair_mac_not_found_404(admin):
    r = admin.post(f"{API}/admin/ip-repair", json={"mac": "02:00:00:00:69:69", "primary_ip": "10.169.1.13", "client_id": CID})
    assert r.status_code == 404


def test_repair_dry_run_no_changes(admin):
    mdb.device_status_state.insert_one({"client_id": CID, "device_ip": "10.169.2.109", "reachable": "true"})
    mdb.alerts.insert_one({"id": f"TEST_al_{RUN}", "client_id": CID, "source_type": "mac_follow_ip_update",
                           "device_ip": "10.169.2.109", "status": "active", "title": "TEST false"})
    before = mdb.managed_devices.find_one({"id": DEV_ID}, {"_id": 0})
    r = admin.post(f"{API}/admin/ip-repair", json={"mac": MAC.upper(), "primary_ip": "10.169.1.13", "client_id": CID,
                                                    "secondary_ip": "10.169.2.109", "secondary_vlan": "1",
                                                    "secondary_mode": "dhcp", "dry_run": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["dry_run"] is True and "applied" not in d
    assert d["current_primary_ip"] == "10.169.2.109" and d["new_primary_ip"] == "10.169.1.13"
    assert d["false_alerts_to_close"] >= 1
    st = [p for p in d["rekey_plan"] if p["collection"] == "device_status_state.device_ip"][0]
    assert st["on_wrong_ip"] == 1 and st["action"] == "sposta"
    after = mdb.managed_devices.find_one({"id": DEV_ID}, {"_id": 0})
    assert after == before


def test_repair_apply(admin):
    r = admin.post(f"{API}/admin/ip-repair", json={"mac": MAC, "primary_ip": "10.169.1.13", "client_id": CID,
                                                    "secondary_ip": "10.169.2.109", "secondary_vlan": "1",
                                                    "secondary_mode": "dhcp", "dry_run": False})
    assert r.status_code == 200, r.text
    assert r.json().get("applied") is True
    md = mdb.managed_devices.find_one({"id": DEV_ID})
    assert md["ip"] == "10.169.1.13" and md["ip_static"] is True and md["ip_mode"] == "static"
    sec = {s["ip"]: s for s in md["secondary_ips"]}
    assert "10.169.1.13" not in sec and sec["10.169.2.109"]["vlan"] == "1" and sec["10.169.2.109"]["mode"] == "dhcp"
    assert mdb.device_status_state.count_documents({"client_id": CID, "device_ip": "10.169.1.13"}) == 1
    assert mdb.alerts.find_one({"id": f"TEST_al_{RUN}"})["status"] == "resolved"
    d = admin.get(f"{API}/devices/by-ip/10.169.1.13/interfaces", params={"client_id": CID}).json()
    assert d["primary_static"] is True


# --- auto moves
def test_auto_moves_lists_with_flags(admin):
    r = admin.get(f"{API}/admin/ip-repair/auto-moves", params={"days": 30})
    assert r.status_code == 200
    d = r.json()
    items = [i for i in d["items"] if i["device_id"] == SWITCH_ID]
    assert len(items) == 1
    it = items[0]
    assert it["suspect"] is True and "apparato switch" in it["suspect_flags"] and "subnet diversa" in it["suspect_flags"]
    # manual / manual_repair moves excluded
    assert not [i for i in d["items"] if i["device_id"] == DEV_ID]


def test_auto_moves_non_admin_403(tech):
    assert tech.get(f"{API}/admin/ip-repair/auto-moves").status_code == 403


# --- ip-follow settings
def test_settings_get_put_validation_restore(admin, tech):
    r = admin.get(f"{API}/settings/ip-follow")
    assert r.status_code == 200
    orig = {k: r.json()[k] for k in ("move_confirm_checks", "check_interval_min", "alive_window_min")}
    assert tech.put(f"{API}/settings/ip-follow", json=orig).status_code == 403
    for bad in ({"move_confirm_checks": 0, "check_interval_min": 5, "alive_window_min": 15},
                {"move_confirm_checks": 3, "check_interval_min": 121, "alive_window_min": 15},
                {"move_confirm_checks": 3, "check_interval_min": 5, "alive_window_min": 0}):
        assert admin.put(f"{API}/settings/ip-follow", json=bad).status_code == 422
    r = admin.put(f"{API}/settings/ip-follow", json={"move_confirm_checks": 4, "check_interval_min": 10, "alive_window_min": 20})
    assert r.status_code == 200 and r.json()["move_confirm_checks"] == 4
    assert admin.get(f"{API}/settings/ip-follow").json()["check_interval_min"] == 10
    r = admin.put(f"{API}/settings/ip-follow", json={"move_confirm_checks": 3, "check_interval_min": 5, "alive_window_min": 15})
    assert r.status_code == 200 and r.json() == {"move_confirm_checks": 3, "check_interval_min": 5, "alive_window_min": 15}
