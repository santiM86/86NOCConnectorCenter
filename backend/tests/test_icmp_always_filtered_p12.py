import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.2 — opzione dispositivo "ICMP sempre filtrato": il ping fallito non conta come segnale negativo.
Test puri. Esegui: cd /app/backend && python -m pytest -v tests/test_icmp_always_filtered_p12.py
"""
import sys
from datetime import datetime, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from correlation_engine import gather_signals, verdict_generic, verdict_server  # noqa: E402

CID, MAC, IP = "cli-x", "00:15:5D:AA:BB:02", "10.0.0.9"


def ctx(mac_alive=True, datto_online=None, reliable=True):
    dev = {"online": datto_online, "datto_last_seen": None}
    b = {"by_uid": {"u": dev}, "by_mac": {MAC: dev}, "by_ip": {}, "by_name": {}, "by_host": {}} if datto_online is not None else None
    return {"ip_ev": {}, "mac_ev": ({MAC: True} if mac_alive else {}), "offline_clients": set(),
            "source_health": {CID: {"datto_reliable": reliable}}, "datto": ({CID: b} if b else {}), "wan": {}, "hyperv": {}}


def md(flag=True, dtype="server"):
    return {"client_id": CID, "ip": IP, "mac": MAC, "name": "SRV-FILTRATO", "device_type": dtype, "icmp_always_filtered": flag}


PD = {"reachable": False, "consecutive_failures": 30, "last_poll": "2026-12-03T17:00:00+00:00"}


def test_flag_mac_alive_no_datto_no_alert():
    s = gather_signals(md(), PD, ctx())
    assert s["icmp_always_filtered"] is True
    v = verdict_server(s, None)
    assert v["alertable"] is False and v["up"] is True and v["root_cause"] == "icmp_filtered_configured"


def test_without_flag_same_signals_still_alert():
    v = verdict_server(gather_signals(md(flag=False), PD, ctx()), None)
    assert v["alertable"] is True and v["root_cause"] == "icmp_filtered_l2"


def test_flag_datto_online_no_mac_no_alert():
    v = verdict_server(gather_signals(md(), PD, ctx(mac_alive=False, datto_online=True)), None)
    assert v["alertable"] is False and v["root_cause"] == "icmp_filtered_configured"


def test_flag_datto_offline_still_alerts():
    v = verdict_server(gather_signals(md(), PD, ctx(mac_alive=False, datto_online=False)), None)
    assert v["alertable"] is True and v["root_cause"] == "server_down"


def test_flag_no_positive_evidence_alerts_unreachable():
    v = verdict_server(gather_signals(md(), PD, ctx(mac_alive=False)), None)
    assert v["alertable"] is True and v["root_cause"] == "unreachable"


def test_generic_flag_datto_online_no_alert():
    s = gather_signals(md(dtype="workstation"), PD, ctx(mac_alive=False, datto_online=True))
    assert verdict_generic(s)["alertable"] is False


def test_vital_direct_down_ignores_ping_when_flagged():
    from alert_engine import _vital_direct_down
    now = datetime.now(timezone.utc)
    pd = {"reachable": False, "last_ping_at": now.isoformat()}
    base = {"consecutive_ping_failures": 50, "is_vital": True}
    assert _vital_direct_down(base, pd, now) is True
    assert _vital_direct_down({**base, "icmp_always_filtered": True}, pd, now) is False
