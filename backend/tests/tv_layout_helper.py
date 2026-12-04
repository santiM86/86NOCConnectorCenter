# Helper for P1.23 TV layout test: login (2FA) -> token, and count problem/red clients from /api/tv/dashboard
import os, sys, json, requests, pyotp

BASE = os.environ["REACT_APP_BACKEND_URL"].rstrip("/")
INFO = ("mac_follow", "ip_change", "ip_update", "new_interface", "new_device", "rogue_device", "recovery",
        "auto_promoted", "port_device_change", "wan_public_ip_change")


def token():
    r = requests.post(f"{BASE}/api/auth/login", json={"email": "info@86bit.it", "password": "Ariel17051986@!@86"}).json()
    t = r["token"]
    if r.get("requires_2fa"):
        r = requests.post(f"{BASE}/api/auth/verify-2fa", headers={"Authorization": f"Bearer {t}"},
                          json={"code": pyotp.TOTP("NMHDJNO53WLTOSREUXWERE6FDH5TAKC3").now()}).json()
        t = r["token"]
    return t


def stats(t):
    d = requests.get(f"{BASE}/api/tv/dashboard", headers={"Authorization": f"Bearer {t}"}).json()
    reds, probs = [], []
    for c in d.get("clients", []):
        al = [a for a in c.get("alerts", []) if not any(k in (a.get("source_type") or "") for k in INFO)]
        red = bool(c.get("vital_down")) or any(w.get("status") == "offline" for w in c.get("wan_targets", [])) \
            or any(a.get("severity") == "critical" for a in al)
        prob = red or bool(c.get("vital_nodata")) or c.get("connector_online") is False or al \
            or (c.get("backup") or {}).get("failed") or (c.get("backup") or {}).get("missing") \
            or any(w.get("status") == "degraded" for w in c.get("wan_targets", []))
        if red: reds.append(c["name"])
        if prob: probs.append(c["name"])
    return {"total": len(d.get("clients", [])), "problems": len(probs), "reds": reds}


if __name__ == "__main__":
    t = token()
    if len(sys.argv) > 1 and sys.argv[1] == "token":
        print(t)
    else:
        print(json.dumps(stats(t)))
