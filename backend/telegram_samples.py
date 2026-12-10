"""BLOCCO T: esempi realistici per anteprima/prova in Impostazioni › Telegram e per i test."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

import telegram_cards as tc

LABELS = {
    "vital_down": "Vitale giù", "wan": "WAN / sede", "backup_vm": "Backup VM", "datto": "Datto",
    "security": "Sicurezza / SOC", "ilo": "iLO hardware", "resolved": "Risolto (risposta)",
    "escalation": "Escalation (risposta)", "group": "Gruppo sede giù", "morning": "Riepilogo 08:00",
}


def _ago(m: int, now: datetime) -> str:
    return (now - timedelta(minutes=m)).isoformat()


def alerts(now: Optional[datetime] = None) -> Dict[str, dict]:
    now = now or datetime.now(timezone.utc)
    c = {"client_id": "demo", "client_name": "Galvan S.r.l."}
    return {
        "vital_down": {**c, "id": "a1b2c3d4-0001", "severity": "critical", "source_type": "corr_server_down",
                       "title": "CRITICO: SRV-DC01 — SERVER DOWN", "device_name": "SRV-DC01", "device_ip": "192.168.10.5",
                       "device_type": "server", "created_at": _ago(6, now), "confidence": 85},
        "wan": {**c, "id": "a1b2c3d4-0002", "severity": "critical", "source_type": "corr_isp_down",
                "title": "Linea internet giù", "device_name": "FW-SEDE", "device_ip": "192.168.10.1",
                "device_type": "firewall", "created_at": _ago(4, now), "confidence": 90},
        "backup_vm": {**c, "id": "vmbackup-demo-0003", "severity": "high", "source_type": "backup",
                      "title": "Backup VM KO: GESTIONALE (host HV01)", "device_name": "GESTIONALE",
                      "created_at": _ago(95, now)},
        "datto": {**c, "id": "a1b2c3d4-0004", "severity": "high", "source_type": "datto_server_offline",
                  "title": "Server Datto offline da 2 h: SRV-FILE", "device_name": "SRV-FILE", "created_at": _ago(130, now)},
        "security": {**c, "id": "a1b2c3d4-0005", "severity": "critical", "source_type": "osint_c2",
                     "title": "Comunicazione con IP malevolo (C2) da PC-MARIO <script>", "device_name": "PC-MARIO",
                     "device_ip": "192.168.10.44", "device_type": "workstation", "created_at": _ago(2, now)},
        "ilo": {**c, "id": "a1b2c3d4-0006", "severity": "high", "source_type": "redfish_direct",
                "title": "Alimentatore PSU 2 guasto", "device_name": "SRV-HV01", "device_ip": "192.168.10.20",
                "device_type": "server", "created_at": _ago(12, now), "reopened_count": 2},
    }


def group_items(now: Optional[datetime] = None) -> list:
    now = now or datetime.now(timezone.utc)
    base = [("FW-SEDE", "192.168.10.1", "firewall"), ("SRV-DC01", "192.168.10.5", "server"),
            ("SW-CORE", "192.168.10.2", "switch"), ("NAS-BACKUP", "192.168.10.30", "nas"),
            ("AP-UFFICI", "192.168.10.60", "ap"), ("STAMPANTE-1P", "192.168.10.80", "printer"),
            ("PC-MARIO", "192.168.10.44", "workstation")]
    return [{"id": f"g-{i}", "severity": "critical", "source_type": "corr_site_isolated" if t == "firewall" else "corr_unreachable",
             "device_name": n, "device_ip": ip, "device_type": t, "created_at": _ago(3, now), "state": "active"}
            for i, (n, ip, t) in enumerate(reversed(base))]


def morning_rows() -> list:
    return [
        {"client_name": "Galvan S.r.l.", "total": 4, "alerts": [
            {"severity": "critical", "title": "CRITICO: SRV-DC01 — SERVER DOWN", "device_name": "SRV-DC01", "acknowledged_by": "Marco",
             "source_type": "corr_server_down", "device_type": "server"},
            {"severity": "high", "title": "Backup VM KO: GESTIONALE", "device_name": "GESTIONALE", "source_type": "backup"},
            {"severity": "high", "title": "Alimentatore PSU 2 guasto", "device_name": "SRV-HV01"}]},
        {"client_name": "Studio Rossi", "total": 1, "alerts": [
            {"severity": "high", "title": "Server Datto offline da 2 h", "device_name": "SRV-FILE"}]},
    ]


def text(kind: str, base_url: str = "", now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    a = alerts(now)
    if kind in a:
        return tc.fmt_card(a[kind], ctx={"client_down_recent": 0}, base_url=base_url)
    if kind == "resolved":
        return tc.fmt_resolved({**a["vital_down"], "created_at": _ago(14, now), "resolved_at": now.isoformat()})
    if kind == "escalation":
        return tc.fmt_escalation(a["vital_down"], 15)
    if kind == "group":
        return tc.fmt_group("Galvan S.r.l.", group_items(now), base_url, "demo", "g-demo-01")
    if kind == "morning":
        return tc.fmt_morning(morning_rows(), 6, f"{now.astimezone(tc._TZ):%d/%m} 08:00", vulns=37)
    raise KeyError(kind)
