import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.1 — falsi "ICMP FILTERED L2" sui server quando Datto e' momentaneamente non affidabile.
Test puri (niente MongoDB). Esegui: cd /app/backend && python -m pytest -v tests/test_correlation_icmp_filtered_p11.py
"""
import sys

sys.path.insert(0, f"{_ROOT}/backend")
from correlation_engine import verdict_generic, verdict_server  # noqa: E402


def sig(**kw):
    base = {"ping": False, "l2_alive": False, "datto": None, "datto_minutes": None, "datto_reliable": True,
            "datto_matched": False, "hyperv_state": None, "vm_alert_on_off": False, "connector_live": True}
    return {**base, **kw}


# Caso del 3/12 18:31: server Datto, ping filtrato, MAC vivo, sync Datto vecchio/blackout → Datto scartato
def test_server_l2_alive_datto_unreliable_no_alert():
    v = verdict_server(sig(l2_alive=True, datto_reliable=False, datto_matched=True), None)
    assert v["alertable"] is False and v["up"] is True
    assert v["root_cause"].startswith("icmp_filtered") and "non affidabile" in v["reasoning"]


def test_server_no_mac_datto_unreliable_alerts_unreachable():
    v = verdict_server(sig(l2_alive=False, datto_reliable=False, datto_matched=True), None)
    assert v["alertable"] is True and v["root_cause"] == "unreachable" and v["severity"] == "high"


def test_server_datto_reliable_offline_still_alerts():
    v = verdict_server(sig(l2_alive=True, datto="offline", datto_minutes=20, datto_matched=True), None)
    assert v["alertable"] is True and v["root_cause"] == "unresponsive_l2_present"


def test_server_datto_reliable_online_is_icmp_filtered_no_alert():
    v = verdict_server(sig(l2_alive=True, datto="online", datto_matched=True), None)
    assert v["alertable"] is False and v["root_cause"] == "icmp_filtered"


def test_server_not_in_datto_l2_alive_unchanged():
    # Server non presente in Datto: l'affidabilita' di Datto non c'entra → comportamento invariato
    v = verdict_server(sig(l2_alive=True, datto_reliable=False, datto_matched=False), None)
    assert v["alertable"] is True and v["root_cause"] == "icmp_filtered_l2"


def test_generic_l2_alive_never_alerts():
    # verdict_generic: con MAC vivo il device e' gia' "healthy" (la riga icmp_filtered_l2 e' irraggiungibile)
    assert verdict_generic(sig(l2_alive=True, datto_reliable=False))["alertable"] is False
    assert verdict_generic(sig(l2_alive=False))["root_cause"] == "unreachable"


# ── Percorso reale: gather_signals() con contesto finto → verdict_server() ─────
def _ctx(cid, mac, ip, reason="sync_stale", mac_alive=True):
    """Contesto come build_context(): chiavi MAC normalizzate (maiuscolo, ":")."""
    mac = mac.upper()
    dev = {"online": True, "datto_last_seen": None}
    return {
        "ip_ev": {}, "mac_ev": ({mac: True} if mac_alive else {}), "offline_clients": set(),
        "source_health": {cid: {"connector_reliable": True, "datto_reliable": False, "datto_reason": reason}},
        "datto": {cid: {"by_uid": {"u1": dev}, "by_mac": {mac: dev}, "by_ip": {ip: dev}, "by_name": {}, "by_host": {}}},
        "wan": {}, "hyperv": {},
    }


def test_gather_signals_server_in_datto_unreliable_l2_alive_no_alert():
    from correlation_engine import gather_signals
    cid, mac, ip = "cli-galvan", "00:15:5d:aa:bb:01", "192.168.10.5"
    md = {"client_id": cid, "ip": ip, "mac": mac.upper(), "name": "SRVDATIGAL", "device_type": "server"}
    pd = {"reachable": False, "consecutive_failures": 10, "last_poll": "2026-12-03T17:00:00+00:00"}
    s = gather_signals(md, pd, _ctx(cid, mac, ip))
    assert s["ping"] is False and s["l2_alive"] is True
    assert s["datto_matched"] is True and s["datto_reliable"] is False and s["datto"] is None
    v = verdict_server(s, None)
    assert v["alertable"] is False and v["root_cause"] == "icmp_filtered_datto_unreliable"


def test_gather_signals_server_in_datto_unreliable_mac_gone_alerts():
    from correlation_engine import gather_signals
    cid, mac, ip = "cli-galvan", "00:15:5d:aa:bb:01", "192.168.10.5"
    md = {"client_id": cid, "ip": ip, "mac": mac, "name": "SRVDATIGAL", "device_type": "server"}
    pd = {"reachable": False, "consecutive_failures": 10, "last_poll": "2026-12-03T17:00:00+00:00"}
    v = verdict_server(gather_signals(md, pd, _ctx(cid, mac, ip, mac_alive=False)), None)
    assert v["alertable"] is True and v["root_cause"] == "unreachable"
