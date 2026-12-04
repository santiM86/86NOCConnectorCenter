"""P0.5 TV con chiave per schermo. Richiede backend su localhost:8001.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_tv_auth_p05.py"""
import hashlib
import sys

import pyotp
import requests
from pymongo import MongoClient
import os

B = "http://localhost:8001/api"
db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]


def admin_token():
    r = requests.post(f"{B}/auth/login", json={"email": "info@86bit.it", "password": "Ariel17051986@!@86"}, timeout=20).json()
    code = pyotp.TOTP("NMHDJNO53WLTOSREUXWERE6FDH5TAKC3").now()
    return requests.post(f"{B}/auth/verify-2fa", headers={"Authorization": f"Bearer {r['token']}"},
                         json={"code": code}, timeout=20).json()["token"]


def main():
    ok = 0
    assert requests.get(f"{B}/tv/dashboard", timeout=30).status_code == 401, "TV aperta senza chiave"
    assert requests.get(f"{B}/tv/dashboard?key=sbagliata", timeout=30).status_code == 401
    assert requests.get(f"{B}/tv/clients/x/hardware-health", timeout=30).status_code == 401
    ok += 1
    print("1. senza chiave o con chiave sbagliata → 401 (anche hardware-health) OK")

    H = {"Authorization": f"Bearer {admin_token()}"}
    r = requests.post(f"{B}/admin/tv-keys", json={"name": "TEST schermo sala NOC"}, headers=H, timeout=20)
    assert r.status_code == 200, r.text
    kid, key = r.json()["id"], r.json()["key"]
    doc = db.tv_keys.find_one({"id": kid})
    assert doc and key not in str(doc) and doc["key_hash"] == hashlib.sha256(key.encode()).hexdigest()
    listed = requests.get(f"{B}/admin/tv-keys", headers=H, timeout=20).json()
    assert any(k["id"] == kid for k in listed) and all("key_hash" not in k and "key" not in k for k in listed)
    ok += 1
    print("2. chiave creata da admin, salvata solo hashata, mai restituita nell'elenco OK")

    try:
        assert requests.get(f"{B}/tv/dashboard?key={key}", timeout=60).status_code == 200
        assert requests.get(f"{B}/tv/dashboard", headers={"X-TV-Key": key}, timeout=60).status_code == 200
        assert db.tv_keys.find_one({"id": kid}).get("last_used_at")
        ok += 1
        print("3. chiave valida (?key= o header X-TV-Key) → 200, ultimo uso registrato OK")

        assert requests.get(f"{B}/tv/dashboard", headers=H, timeout=60).status_code == 200
        ok += 1
        print("4. utente loggato (console mobile) → 200 OK")

        assert requests.get(f"{B}/admin/tv-keys", timeout=20).status_code in (401, 403)
        r = requests.post(f"{B}/admin/tv-keys/{kid}/revoke", headers=H, timeout=20)
        assert r.status_code == 200, r.text
        assert requests.get(f"{B}/tv/dashboard?key={key}", timeout=30).status_code == 401
        ok += 1
        print("5. chiave revocata → 401; gestione chiavi solo admin OK")
    finally:
        db.tv_keys.delete_many({"id": kid})
    print(f"PASS {ok}/5")


if __name__ == "__main__":
    sys.exit(main())
