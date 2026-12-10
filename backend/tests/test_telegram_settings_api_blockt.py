# BLOCCO T – Impostazioni › Telegram API (admin settings, validation, RBAC, webhook auth, previews)
import os
import uuid

import pyotp
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api/admin/telegram"
ADMIN = {"email": "info@86bit.it", "password": "Ariel17051986@!@86"}
TOTP = "NMHDJNO53WLTOSREUXWERE6FDH5TAKC3"
KINDS = ["vital_down", "wan", "backup_vm", "datto", "security", "ilo", "resolved", "escalation", "group", "morning"]
RESTORE = {"routes": {"critical": "", "high": "", "medium": "", "low": ""}, "user_map": [],
           "quiet_severities": ["medium", "low", "info"], "group_minutes": 2,
           "morning_time": "08:00", "morning_days": [0, 1, 2, 3, 4, 5]}


@pytest.fixture(scope="module")
def admin():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json=ADMIN, timeout=20)
    assert r.status_code == 200, r.text
    d = r.json()
    tok = d["token"]
    if d.get("requires_2fa"):
        r2 = s.post(f"{BASE_URL}/api/auth/verify-2fa", json={"code": pyotp.TOTP(TOTP).now()},
                    headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        assert r2.status_code == 200, r2.text
        tok = r2.json()["token"]
    s.headers.update({"Authorization": f"Bearer {tok}"})
    yield s
    r = s.put(f"{API}/settings", json=RESTORE, timeout=20)
    assert r.status_code == 200, r.text


@pytest.fixture(scope="module")
def operator(admin):
    email = f"TEST_tg_{uuid.uuid4().hex[:6]}@test.it"
    pw = "TestPass!2345xyz"
    r = admin.post(f"{BASE_URL}/api/admin/users", json={"email": email, "name": "TEST_tg op", "password": pw, "role": "operator"}, timeout=20)
    assert r.status_code == 200, r.text
    uid = r.json()["id"]
    s = requests.Session()
    lr = s.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pw}, timeout=20)
    yield {"session": s, "login": lr, "id": uid}
    admin.delete(f"{BASE_URL}/api/admin/users/{uid}", timeout=20)


# --- GET settings shape
def test_get_settings_shape(admin):
    r = admin.get(f"{API}/settings", timeout=20)
    assert r.status_code == 200
    d = r.json()
    for k in ("public_url", "webhook_active", "routes", "quiet_severities", "group_minutes", "morning_time",
              "morning_days", "users", "user_map", "unmapped_seen", "preview_kinds"):
        assert k in d, k
    assert set(d["routes"]) == {"critical", "high", "medium", "low"}
    assert d["group_minutes"] == 2
    assert d["morning_time"] == "08:00"
    assert d["morning_days"] == [0, 1, 2, 3, 4, 5], d["morning_days"]
    assert [p["kind"] for p in d["preview_kinds"]] == KINDS
    assert all(u.get("role") not in ("viewer", "customer") for u in d["users"])


# --- PUT validation
@pytest.mark.parametrize("payload,frag", [
    ({"routes": {"critical": "not a chat!"}}, "Chat non valida"),
    ({"morning_time": "25:00"}, "Orario non valido"),
    ({"quiet_start": "7am"}, "Orario non valido"),
    ({"group_minutes": 0}, "1 a 30"),
    ({"group_minutes": 31}, "1 a 30"),
    ({"group_minutes": "abc"}, "1 a 30"),
    ({"public_url": "http://example.com"}, "https"),
    ({"user_map": [{"tg_id": "123456", "user_id": "nope-unknown"}]}, "Associazione non valida"),
    ({"user_map": [{"tg_id": "abc", "user_id": "nope"}]}, "Associazione non valida"),
])
def test_put_validation(admin, payload, frag):
    r = admin.put(f"{API}/settings", json=payload, timeout=20)
    assert r.status_code == 400, r.text
    assert frag in r.json().get("detail", ""), r.text


def test_put_non_dict_body(admin):
    r = admin.put(f"{API}/settings", data="[1,2]", headers={"Content-Type": "application/json"}, timeout=20)
    assert r.status_code == 400


# --- PUT valid persists
def test_put_valid_persists(admin):
    me = admin.get(f"{BASE_URL}/api/auth/me", timeout=20).json()
    uid = me.get("id") or (me.get("user") or {}).get("id")
    payload = {"routes": {"critical": "-1001234567890", "high": "@TEST_noc_chan", "medium": "", "low": ""},
               "group_minutes": 5, "morning_time": "07:30", "morning_days": [0, 2, 4, 9, "x"],
               "quiet_severities": ["low", "bogus"],
               "user_map": [{"tg_id": "900000001", "tg_name": "TEST_<b>Mario</b>", "user_id": uid}]}
    r = admin.put(f"{API}/settings", json=payload, timeout=20)
    assert r.status_code == 200, r.text
    g = admin.get(f"{API}/settings", timeout=20).json()
    assert g["routes"]["critical"] == "-1001234567890"
    assert g["routes"]["high"] == "@TEST_noc_chan"
    assert g["routes"]["medium"] == ""
    assert g["group_minutes"] == 5
    assert g["morning_time"] == "07:30"
    assert g["morning_days"] == [0, 2, 4]
    assert g["quiet_severities"] == ["low"]
    assert g["user_map"][0]["tg_id"] == "900000001" and g["user_map"][0]["user_id"] == uid
    # restore immediately
    r = admin.put(f"{API}/settings", json=RESTORE, timeout=20)
    assert r.status_code == 200
    g = r.json()
    assert g["user_map"] == [] and g["group_minutes"] == 2 and g["morning_days"] == [0, 1, 2, 3, 4, 5]
    assert g["quiet_severities"] == ["medium", "low", "info"]


def test_user_map_duplicate_rejected(admin):
    me = admin.get(f"{BASE_URL}/api/auth/me", timeout=20).json()
    uid = me.get("id") or (me.get("user") or {}).get("id")
    r = admin.put(f"{API}/settings", json={"user_map": [{"tg_id": "1", "user_id": uid}, {"tg_id": "1", "user_id": uid}]}, timeout=20)
    assert r.status_code == 400


# --- RBAC
def test_non_admin_forbidden(operator):
    lr = operator["login"]
    if lr.status_code != 200:
        pytest.skip(f"operator login failed {lr.status_code}")
    d = lr.json()
    if d.get("requires_2fa") or d.get("requires_2fa_setup"):
        pytest.skip("operator requires 2fa")
    h = {"Authorization": f"Bearer {d['token']}"}
    s = operator["session"]
    assert s.get(f"{API}/settings", headers=h, timeout=20).status_code == 403
    assert s.put(f"{API}/settings", json={"group_minutes": 3}, headers=h, timeout=20).status_code == 403
    assert s.get(f"{API}/previews", headers=h, timeout=20).status_code == 403
    assert s.post(f"{API}/previews/wan/send", headers=h, timeout=20).status_code == 403
    assert s.post(f"{API}/webhook/enable", json={"public_url": "https://x.example.com"}, headers=h, timeout=20).status_code == 403
    assert s.post(f"{API}/webhook/disable", headers=h, timeout=20).status_code == 403


def test_unauthenticated(admin):
    assert requests.get(f"{API}/settings", timeout=20).status_code in (401, 403)


# --- webhook secret
def test_webhook_no_secret():
    r = requests.post(f"{BASE_URL}/api/telegram/webhook", json={"update_id": 1}, timeout=20)
    assert r.status_code == 401


def test_webhook_wrong_secret():
    r = requests.post(f"{BASE_URL}/api/telegram/webhook", json={"callback_query": {"id": "1", "from": {"id": 5}, "data": "ack:a:x"}},
                      headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}, timeout=20)
    assert r.status_code == 401


# --- previews
def test_previews(admin):
    r = admin.get(f"{API}/previews", timeout=20)
    assert r.status_code == 200
    pv = r.json()["previews"]
    assert [p["kind"] for p in pv] == KINDS
    for p in pv:
        t = p["text"]
        assert isinstance(t, str) and len(t) > 30
        for bad in ("corr_", "source_type", "osint_", "redfish", "datto_server_offline", "<script>", "None", "undefined"):
            assert bad not in t, f"{p['kind']} leaks {bad}: {t[:300]}"
    card = next(p for p in pv if p["kind"] == "vital_down")["text"]
    assert "CRITICO" in card and "Galvan" in card
    sec = next(p for p in pv if p["kind"] == "security")["text"]
    assert "&lt;script&gt;" in sec


def test_preview_send_unknown(admin):
    r = admin.post(f"{API}/previews/nope/send", timeout=20)
    assert r.status_code == 404


def test_preview_send_fails_400(admin):
    # routes are empty and no default chat -> must fail before contacting Telegram
    g = admin.get(f"{API}/settings", timeout=20).json()
    if any(g["routes"].values()) or g.get("default_chat_id"):
        pytest.skip("chat configured - would contact Telegram")
    r = admin.post(f"{API}/previews/wan/send", timeout=20)
    assert r.status_code == 400
    assert r.json().get("detail")
    print("send detail:", r.json()["detail"])


def test_enable_webhook_http_rejected(admin):
    r = admin.post(f"{API}/webhook/enable", json={"public_url": "http://insecure.example.com"}, timeout=20)
    assert r.status_code == 400
    assert "https" in r.json()["detail"]
