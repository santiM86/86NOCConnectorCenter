"""P1.1 — falsi "ICMP FILTERED L2" sui server quando Datto e' momentaneamente non affidabile.
Test puri (niente MongoDB). Esegui: cd /app/backend && python -m pytest -v tests/test_correlation_icmp_filtered_p11.py
"""
import sys

sys.path.insert(0, "/app/backend")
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
