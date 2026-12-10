import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
# Iter 183 – BLOCCO 2c devices pagination, TV thresholds, Telegram autodelete/morning preview, alert notes
import os
import subprocess
import time
import uuid

import pyotp
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
ADMIN = {"email": "info@86bit.it", "password": "Ariel17051986@!@86"}
TOTP = "NMHDJNO53WLTOSREUXWERE6FDH5TAKC3"
TV_DEFAULTS = {"connector_offline_min": 5, "feed_min_severity": "high", "feed_per_client": 30,
               "refresh_sec": 5, "popup_sec": 30, "stale_banner_sec": 30}


def _login():
    s = requests.Session()
    for _ in range(3):
        r = s.post(f"{BASE_URL}/api/auth/login", json=ADMIN, timeout=20)
        assert r.status_code == 200, r.text
        d = r.json()
        tok = d["token"]
        if not d.get("requires_2fa"):
            break
        r2 = s.post(f"{BASE_URL}/api/auth/verify-2fa", json={"code": pyotp.TOTP(TOTP).now()},
                    headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        if r2.status_code == 200:
            tok = r2.json()["token"]
            break
        time.sleep(31)
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


@pytest.fixture(scope="module")
def admin():
    s = _login()
    tg0 = s.get(f"{BASE_URL}/api/admin/telegram/settings", timeout=20).json()
    yield s
    s.put(f"{BASE_URL}/api/admin/tv-keys/settings", json=TV_DEFAULTS, timeout=20)
    s.put(f"{BASE_URL}/api/admin/telegram/settings",
          json={"autodelete_mode": tg0.get("autodelete_mode", "replies"),
                "autodelete_minutes": tg0.get("autodelete_minutes", 10)}, timeout=20)


@pytest.fixture(scope="module")
def operator(admin):
    email = f"TEST_op183_{uuid.uuid4().hex[:6]}@test.it"
    pw = "TestPass!2345xyz"
    r = admin.post(f"{BASE_URL}/api/admin/users", json={"email": email, "name": "TEST_op183", "password": pw, "role": "operator"}, timeout=20)
    assert r.status_code == 200, r.text
    uid = r.json()["id"]
    s = requests.Session()
    lr = s.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pw}, timeout=20)
    if lr.status_code == 200 and lr.json().get("token"):
        s.headers.update({"Authorization": f"Bearer {lr.json()['token']}"})
    yield s
    admin.delete(f"{BASE_URL}/api/admin/users/{uid}", timeout=20)


# --- Devices pagination
def _get(admin, **params):
    return admin.get(f"{BASE_URL}/api/devices", params=params, timeout=90)


def test_devices_default_headers(admin):
    r = _get(admin)
    assert r.status_code == 200
    d = r.json()
    assert isinstance(d, list) and len(d) <= 100
    assert r.headers["X-Page"] == "1" and r.headers["X-Page-Size"] == "100"
    total = int(r.headers["X-Total-Count"])
    assert int(r.headers["X-Total-Pages"]) == max(1, -(-total // 100))
    print("total devices", total, "returned", len(d))


def test_devices_size_limits(admin):
    r = _get(admin, size=500)
    assert r.status_code == 200 and len(r.json()) <= 500
    assert _get(admin, size=501).status_code == 422
    assert _get(admin, size=0).status_code == 422
    assert _get(admin, page=0).status_code == 422


def test_devices_page2_no_overlap(admin):
    p1 = _get(admin, page=1, size=5)
    p2 = _get(admin, page=2, size=5)
    assert p1.status_code == p2.status_code == 200
    ids1 = {x["id"] for x in p1.json()}
    ids2 = {x["id"] for x in p2.json()}
    assert not ids1 & ids2
    assert p2.headers["X-Page"] == "2"
    full = _get(admin, size=10).json()
    assert [x["id"] for x in full] == [x["id"] for x in p1.json()] + [x["id"] for x in p2.json()]


def test_devices_filters(admin):
    all_ = _get(admin, size=500).json()
    on = _get(admin, status="online", size=500)
    assert all(x["status"] == "online" for x in on.json())
    assert int(on.headers["X-Total-Count"]) == len(on.json()) or len(on.json()) == 500
    dt = next((x.get("device_type") for x in all_ if x.get("device_type")), None)
    if dt:
        r = _get(admin, device_type=dt, size=500)
        assert r.json() and all(x["device_type"] == dt for x in r.json())
    v = _get(admin, vital="true", size=500)
    assert all(x.get("is_vital") for x in v.json())
    name = next((x["name"] for x in all_ if x.get("name")), None)
    if name:
        q = name[:4]
        r = _get(admin, q=q, size=500)
        assert r.status_code == 200 and r.json()
        ql = q.lower()
        assert all(any(ql in str(x.get(k) or "").lower() for k in ("name", "ip_address", "hostname", "client_name")) for x in r.json())


def test_devices_client_filter(admin):
    clients = admin.get(f"{BASE_URL}/api/clients", timeout=30).json()
    clients = clients if isinstance(clients, list) else clients.get("clients", [])
    checked = 0
    for c in clients[:6]:
        r = _get(admin, client_id=c["id"], size=500)
        assert r.status_code == 200
        assert all(x["client_id"] == c["id"] for x in r.json())
        assert int(r.headers["X-Total-Count"]) == len(r.json())
        checked += 1
    assert checked


# --- TV settings
def test_tv_settings_rbac(operator):
    assert operator.get(f"{BASE_URL}/api/admin/tv-keys/settings", timeout=20).status_code == 403
    assert operator.put(f"{BASE_URL}/api/admin/tv-keys/settings", json={"refresh_sec": 10}, timeout=20).status_code == 403


@pytest.mark.parametrize("k,bad", [("refresh_sec", 2), ("refresh_sec", 61), ("popup_sec", 4), ("popup_sec", 301),
                                   ("stale_banner_sec", 9), ("stale_banner_sec", 601), ("connector_offline_min", 1),
                                   ("connector_offline_min", 61), ("feed_per_client", 4), ("feed_per_client", 101),
                                   ("refresh_sec", "abc"), ("feed_min_severity", "medium")])
def test_tv_settings_limits(admin, k, bad):
    r = admin.put(f"{BASE_URL}/api/admin/tv-keys/settings", json={k: bad}, timeout=20)
    assert r.status_code == 400, r.text
    det = r.json().get("detail", "")
    assert "Valore fuori limite" in det or "Gravità minima" in det


def test_tv_settings_save_and_dashboard(admin):
    body = {"connector_offline_min": 7, "feed_min_severity": "critical", "feed_per_client": 40,
            "refresh_sec": 9, "popup_sec": 45, "stale_banner_sec": 60}
    r = admin.put(f"{BASE_URL}/api/admin/tv-keys/settings", json=body, timeout=20)
    assert r.status_code == 200 and r.json() == body
    assert admin.get(f"{BASE_URL}/api/admin/tv-keys/settings", timeout=20).json() == body
    d = admin.get(f"{BASE_URL}/api/tv/dashboard", timeout=60)
    assert d.status_code == 200, d.text[:300]
    assert d.json()["tv_settings"] == {"refresh_sec": 9, "popup_sec": 45, "stale_banner_sec": 60}
    r = admin.put(f"{BASE_URL}/api/admin/tv-keys/settings", json=TV_DEFAULTS, timeout=20)
    assert r.json() == TV_DEFAULTS


# --- Telegram autodelete + morning preview
def test_tg_autodelete(admin):
    API = f"{BASE_URL}/api/admin/telegram/settings"
    d = admin.get(API, timeout=20).json()
    assert d["autodelete_mode"] in ("replies", "all", "off") and isinstance(d["autodelete_minutes"], int)
    print("current autodelete", d["autodelete_mode"], d["autodelete_minutes"])
    assert admin.put(API, json={"autodelete_mode": "bogus"}, timeout=20).status_code == 400
    assert admin.put(API, json={"autodelete_minutes": -1}, timeout=20).status_code == 400
    assert admin.put(API, json={"autodelete_minutes": 2881}, timeout=20).status_code == 400
    r = admin.put(API, json={"autodelete_mode": "all", "autodelete_minutes": 2880}, timeout=20)
    assert r.status_code == 200
    g = admin.get(API, timeout=20).json()
    assert g["autodelete_mode"] == "all" and g["autodelete_minutes"] == 2880
    admin.put(API, json={"autodelete_mode": "off", "autodelete_minutes": 0}, timeout=20)
    g = admin.get(API, timeout=20).json()
    assert g["autodelete_mode"] == "off" and g["autodelete_minutes"] == 0
    admin.put(API, json={"autodelete_mode": d["autodelete_mode"], "autodelete_minutes": d["autodelete_minutes"]}, timeout=20)


def test_tg_morning_preview(admin):
    r = admin.get(f"{BASE_URL}/api/admin/telegram/previews", timeout=20)
    assert r.status_code == 200
    m = next(p for p in r.json()["previews"] if p["kind"] == "morning")
    print(m["text"])
    assert m["text"].rstrip().endswith("Vulnerabilità aperte: 37, dettagli in ARGUS")
    assert "inline_keyboard" not in m["text"] and "callback_data" not in m["text"]


# --- Alert notes
def _mongo(js):
    env = {}
    for line in open(f"{_ROOT}/backend/.env"):
        if "=" in line:
            k, v = line.strip().split("=", 1)
            env[k] = v.strip('"')
    return subprocess.run(["mongosh", env["MONGO_URL"], "--quiet", "--eval", f"db=db.getSiblingDB('{env['DB_NAME']}');{js}"],
                          capture_output=True, text=True, timeout=30).stdout


def test_alert_notes(admin):
    al = admin.get(f"{BASE_URL}/api/alerts", params={"limit": 5}, timeout=30).json()
    al = al if isinstance(al, list) else al.get("alerts") or al.get("items") or []
    assert al, "no alerts"
    aid = al[0]["id"]
    nid = f"TEST_n_{uuid.uuid4().hex[:6]}"
    _mongo(f"db.alerts.updateOne({{id:'{aid}'}},{{$push:{{notes:{{id:'{nid}',text:'TEST_prova',by:'Marco',at:new Date().toISOString(),via:'telegram'}}}}}})")
    try:
        r = admin.get(f"{BASE_URL}/api/alerts/{aid}", timeout=20)
        assert r.status_code == 200
        notes = r.json().get("notes") or []
        assert any(n.get("id") == nid and n.get("text") == "TEST_prova" and n.get("by") == "Marco" for n in notes)
    finally:
        _mongo(f"db.alerts.updateOne({{id:'{aid}'}},{{$pull:{{notes:{{id:'{nid}'}}}}}})")
