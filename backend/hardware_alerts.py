"""Alert proattivi hardware da metriche SNMP vendor.

Valuta i valori raccolti dall'Agent Go (v4.30+) e salvati in
`device_poll_status.vendor_metrics` contro le soglie definite nel profilo
device (`device_profiles/__init__.py` -> `thresholds`) ed emette alert
WARNING (severity "high") / CRITICAL (severity "critical") quando i valori
superano le soglie o quando lo stato di ventole/alimentatori indica un guasto.

Comportamento:
- 1 solo alert ATTIVO per (client_id, device_ip, metrica): dedup via campo
  `dedup_key` in `db.alerts`. Nessun doppione ad ogni poll (~60s).
- Quando la metrica rientra sotto soglia (o il guasto rientra) l'alert attivo
  viene AUTO-RISOLTO (status "resolved") con nota di ripristino.
- Escalation: se un WARNING attivo passa a CRITICAL (o viceversa) la severity
  dell'alert esistente viene aggiornata e la notifica ri-dispatchata.
- Notifiche via dispatcher esistente (Telegram/WebPush) in alert_engine.
"""
from __future__ import annotations
import silent_errors

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from pymongo import ReturnDocument

from alert_engine import _dispatch_notification, _mk_alert, get_config, notify_recovery_telegram
from alert_filter import insert_alert_if_emit

logger = logging.getLogger("hardware_alerts")

SOURCE_TYPE = "hardware_snmp"

# Debounce CPU: numero di cicli di polling consecutivi sopra soglia richiesti
# prima di emettere l'alert (ignora picchi momentanei innocui). Override
# opzionale via alert_engine_config.hw_cpu_breach_cycles.
CPU_BREACH_CYCLES_DEFAULT = 3

# ---------------------------------------------------------------------------
# Regole stato Fan/PSU per profilo (conservative: alert SOLO su guasto certo).
# `healthy` = set di valori numerici da considerare sani o non-applicabili
# (es. H3C notSupported(1)/normal(2), Cisco normal(1)/notPresent(5)).
# Qualsiasi valore FUORI da `healthy` viene trattato come guasto fisico.
# I profili NON presenti in mappa NON generano alert fan/psu (zero falsi
# positivi finche' l'enum del vendor non e' verificato).
# ---------------------------------------------------------------------------
FAN_PSU_HEALTHY_STATES: dict[str, set[int]] = {
    # HH3C-LswDEVM-MIB hh3cDevMFanStatus/hh3cDevMPowerStatus: active(1),
    # deactive(2)=guasto, not-install(3), unsupport(4). Sani = 1, 3, 4.
    "hpe_comware": {1, 3, 4},
    # CISCO-ENVMON-MIB: normal(1), warning(2), critical(3), shutdown(4),
    # notPresent(5), notFunctioning(6). Sani = normal + notPresent.
    "cisco_catalyst": {1, 5},
}

# Stati "assente/non applicabile" per profilo: non sono guasti ma nemmeno OK.
FAN_PSU_ABSENT_STATES: dict[str, set[int]] = {
    "hpe_comware": {3, 4},
    "cisco_catalyst": {5},
}

# Stati AMBIGUI (Comware deactive(2) = slot vuoto/RPS non collegato OPPURE PSU
# guasta): sono guasto SOLO se quell'indice è stato visto attivo in precedenza.
FAN_PSU_INACTIVE_STATES: dict[str, set[int]] = {
    "hpe_comware": {2},
}


def _active_idx_key(client_id: str, device_ip: str, kind: str) -> str:
    return f"{client_id}:{device_ip}:{kind}_active_idx"


async def load_active_seen(db, client_id: str, device_ip: str, kind: str) -> set:
    """Indici (PSU/fan) visti almeno una volta in stato attivo per il device."""
    doc = await db.hardware_alert_state.find_one(
        {"dedup_key": _active_idx_key(client_id, device_ip, kind)}, {"_id": 0, "idx": 1})
    return set(str(i) for i in (doc or {}).get("idx") or [])


def normalize_fan_psu_states(profile_key: Optional[str], states: Any, max_idx: int = 12,
                             active_seen: Optional[set] = None) -> dict:
    """{idx: {"code": int, "state": ok|fault|absent}} per la scheda device.
    Usa lo stesso enum del motore alert così UI e allarmi sono sempre congrui."""
    healthy = FAN_PSU_HEALTHY_STATES.get(profile_key or "")
    absent = FAN_PSU_ABSENT_STATES.get(profile_key or "", set())
    inactive = FAN_PSU_INACTIVE_STATES.get(profile_key or "", set())
    seen = active_seen or set()
    if not isinstance(states, dict):
        return {}
    out: dict = {}
    for k, v in states.items():
        try:
            idx = int(k)
        except (ValueError, TypeError):
            continue
        if not (1 <= idx <= max_idx):
            continue
        f = _to_float(v)
        if not _state_plausible(f):
            continue
        code = int(f)
        if healthy is None:
            state = "ok" if code <= 2 else "fault"
        elif code in absent:
            state = "absent"
        elif code in inactive:
            state = "fault" if str(idx) in seen else "absent"
        elif code in healthy:
            state = "ok"
        else:
            state = "fault"
        out[str(idx)] = {"code": code, "state": state}
    return out

# Valori sentinella SNMP "non disponibile" (0xFFFF, 0xFFFFFFFF, ecc.) che
# alcuni vendor (H3C in primis) ritornano per sensori/entita' assenti. Vanno
# ignorati ovunque per non generare falsi alert (es. temperatura 65535).
SENTINELS = {65535, 65536, 2147483647, 4294967295, -1}


def _pct_ok(n: float) -> bool:
    return 0 <= n <= 100


def _temp_ok(n: float) -> bool:
    return -40 < n <= 150


def _state_plausible(n: Optional[float]) -> bool:
    """True se `n` e' un codice di stato enum plausibile (non sentinella, non 0
    'entita' non applicabile', non valore enorme). Le tabelle entPhysicalIndex
    H3C ritornano righe anche per porte/slot che non sono ventole/PSU reali."""
    return n is not None and 0 < n < 1000 and int(n) not in SENTINELS


def _to_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        # MAC/OctetString binari ("hex:ec:9b:..", "ec:9b:8b:91:5c:20") non sono numeri
        if s.lower().startswith("hex:") or re.fullmatch(r"([0-9a-f]{2}[:\-]){5,}[0-9a-f]{2}", s, re.I):
            return None
        m = re.search(r"-?\d+(?:\.\d+)?", s.replace(",", "."))
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _values(metric_val: Any) -> list[float]:
    """Normalizza uno scalare o un dict {index: value} in lista di float."""
    out: list[float] = []
    if isinstance(metric_val, dict):
        for v in metric_val.values():
            f = _to_float(v)
            if f is not None:
                out.append(f)
    else:
        f = _to_float(metric_val)
        if f is not None:
            out.append(f)
    return out


def _classify(key: str) -> Optional[str]:
    k = (key or "").lower()
    if not k:
        return None
    # stato ventole / alimentatori (prima di cpu/mem/temp per evitare collisioni)
    if "fan" in k and ("state" in k or "status" in k):
        return "fan"
    if ("psu" in k or "power" in k or "supply" in k) and ("state" in k or "status" in k):
        return "psu"
    if "temp" in k and "template" not in k and ("state" not in k and "status" not in k):
        return "temp"
    if "cpu" in k and any(t in k for t in ("usage", "util", "load", "total", "percent")):
        return "cpu"
    if "mem" in k and ("usage" in k or "util" in k):
        return "mem"
    return None


def _threshold(thresholds: dict, *keys: str) -> Optional[float]:
    for key in keys:
        if key in thresholds:
            f = _to_float(thresholds[key])
            if f is not None:
                return f
    return None


# Soglie temperatura di DEFAULT per tipo di dispositivo (warn_c, crit_c).
# Gli switch/router girano caldi (ASIC): 70°C è NORMALE, non critico. I NAS/stampanti
# molto meno. Questi default si applicano SOLO se il device non ha soglie esplicite.
_DEFAULT_TEMP_THRESHOLDS = {
    "switch":   (68.0, 82.0),
    "router":   (68.0, 82.0),
    "firewall": (70.0, 85.0),
    "ap":       (60.0, 75.0),
    "server":   (70.0, 88.0),
    "ilo":      (70.0, 88.0),
    "hypervisor": (70.0, 88.0),
    "printer":  (55.0, 70.0),
    "nas":      (55.0, 68.0),
    "storage":  (55.0, 68.0),
    "ups":      (45.0, 55.0),
}
_DEFAULT_TEMP_FALLBACK = (65.0, 80.0)


def _temp_thresholds(thresholds: dict, device_type: Optional[str]) -> tuple:
    """(warn_c, crit_c) per la temperatura: usa le soglie esplicite del device se
    presenti, altrimenti i default per tipo di dispositivo. Mai None → gestione
    coerente per TUTTI i dispositivi."""
    dt = (device_type or "").lower()
    base = _DEFAULT_TEMP_THRESHOLDS.get(dt, _DEFAULT_TEMP_FALLBACK)
    warn = _threshold(thresholds, "temp_warn_c", "inlet_temp_warn_c", "cpu_temp_warn_c")
    crit = _threshold(thresholds, "temp_crit_c", "inlet_temp_crit_c", "cpu_temp_crit_c")
    return (warn if warn is not None else base[0],
            crit if crit is not None else base[1])


def _first_num(*vals) -> Optional[float]:
    for v in vals:
        f = _to_float(v)
        if f is not None:
            return f
    return None


# Chiavi per "tipo" di temperatura (generale / aria in ingresso / disco).
_TEMP_KIND_KEYS = {
    "general": {"pw": ("temp_warn_c", "inlet_temp_warn_c", "cpu_temp_warn_c"),
                "pc": ("temp_crit_c", "inlet_temp_crit_c", "cpu_temp_crit_c"),
                "dw": "warn", "dc": "crit", "cw": "warn", "cc": "crit"},
    "inlet":   {"pw": ("inlet_temp_warn_c",), "pc": ("inlet_temp_crit_c",),
                "dw": "inlet_warn", "dc": "inlet_crit", "cw": "inlet_warn", "cc": "inlet_crit"},
    "disk":    {"pw": ("disk_temp_warn_c",), "pc": ("disk_temp_crit_c",),
                "dw": "disk_warn", "dc": "disk_crit", "cw": "disk_warn", "cc": "disk_crit"},
}


_TEMP_TYPE_ALIASES = {
    "access-point": "ap", "access_point": "ap", "accesspoint": "ap", "wifi": "ap", "wlan": "ap",
    "unifi": "ap", "wifi-ap": "ap", "wifi_ap": "ap",
    "server_oob": "ilo", "server-oob": "ilo", "bmc": "ilo", "idrac": "ilo", "drac": "ilo",
    "ipmi": "ilo", "oob": "ilo", "imm": "ilo",
    "vm": "hypervisor", "hyperv": "hypervisor", "hyper-v": "hypervisor", "esxi": "hypervisor",
    "vmware": "hypervisor", "proxmox": "hypervisor", "xen": "hypervisor",
    "san": "storage", "synology": "nas", "qnap": "nas",
    "zyxel-usg": "firewall", "usg": "firewall", "utm": "firewall", "fortigate": "firewall",
    "stampante": "printer", "mfp": "printer",
}
_TEMP_TYPE_SUBSTR = (
    ("switch", "switch"), ("router", "router"), ("firewall", "firewall"), ("usg", "firewall"),
    ("fortigate", "firewall"), ("fortinet", "firewall"), ("printer", "printer"),
    ("hyperv", "hypervisor"), ("esxi", "hypervisor"), ("proxmox", "hypervisor"), ("vmware", "hypervisor"),
    ("ilo", "ilo"), ("idrac", "ilo"), ("synology", "nas"), ("qnap", "nas"), ("nas", "nas"),
    ("storage", "storage"), ("ups", "ups"), ("access", "ap"), ("wifi", "ap"), ("omada_ap", "ap"),
    ("server", "server"),
)


def temp_type_key(*hints) -> str:
    """Normalizza device_type / device_class / profile family / profile_key nella chiave
    usata dalle soglie temperatura per tipo (switch, firewall, ap, ilo, nas, …).
    Prova gli hint in ordine; '' se nessuno è riconoscibile (→ fallback generico)."""
    for h in hints:
        if isinstance(h, (list, tuple)):
            r = temp_type_key(*h)
            if r:
                return r
            continue
        s = str(h or "").strip().lower()
        if not s:
            continue
        if s in _DEFAULT_TEMP_THRESHOLDS:
            return s
        a = _TEMP_TYPE_ALIASES.get(s)
        if a:
            return a
        for sub, key in _TEMP_TYPE_SUBSTR:
            if sub in s:
                return key
    return ""


def resolve_temp_thresholds(profile_thresholds: Optional[dict], device_type,
                            device_override: Optional[dict] = None,
                            client_by_type: Optional[dict] = None,
                            kind: str = "general",
                            fallback: Optional[tuple] = None) -> tuple:
    """Risoluzione UNIFICATA delle soglie temperatura (warn_c, crit_c) con priorità:
      1) override per SINGOLO dispositivo (managed_devices)
      2) soglia per TIPO impostata dal cliente (alert_thresholds.temp_by_type[<type>])
      3) soglia esplicita del PROFILO vendor
      4) default: per `kind='general'` = `_DEFAULT_TEMP_THRESHOLDS` per tipo; per
         inlet/disk = `fallback` passato dal chiamante (può essere None).
    `kind` = general|inlet|disk. warn e crit risolti indipendentemente.
    `device_type` può essere una stringa o una sequenza di hint (type, class, profile_key,
    family): viene SEMPRE normalizzato con `temp_type_key` così 'zyxel-usg' → firewall,
    'access-point' → ap, 'hpe_ilo' → ilo, ecc."""
    dt = temp_type_key(device_type)
    km = _TEMP_KIND_KEYS.get(kind, _TEMP_KIND_KEYS["general"])
    if kind == "general" and fallback is None:
        base = _DEFAULT_TEMP_THRESHOLDS.get(dt, _DEFAULT_TEMP_FALLBACK)
    else:
        base = fallback
    pt = profile_thresholds or {}
    prof_warn = _threshold(pt, *km["pw"])
    prof_crit = _threshold(pt, *km["pc"])
    dov = device_override or {}
    cbt = (client_by_type or {}).get(dt or "other") or {}
    bw = base[0] if base else None
    bc = base[1] if base else None
    warn = _first_num(dov.get(km["dw"]), cbt.get(km["cw"]), prof_warn, bw)
    crit = _first_num(dov.get(km["dc"]), cbt.get(km["cc"]), prof_crit, bc)
    return warn, crit


async def _bump_streak(db, dedup_key: str) -> int:
    """Incrementa e ritorna il contatore di breach consecutivi per la metrica."""
    doc = await db.hardware_alert_state.find_one_and_update(
        {"dedup_key": dedup_key},
        {"$inc": {"streak": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int((doc or {}).get("streak", 1))


async def _reset_streak(db, dedup_key: str) -> None:
    await db.hardware_alert_state.update_one(
        {"dedup_key": dedup_key}, {"$set": {"streak": 0}}, upsert=True)


async def _resolve_alert(db, cfg, dedup_key: str, recovery_msg: str) -> None:
    active = await db.alerts.find_one({"dedup_key": dedup_key, "status": "active"}, {"_id": 0})
    if not active:
        return
    now = datetime.now(timezone.utc).isoformat()
    await db.alerts.update_one(
        {"id": active["id"]},
        {"$set": {"status": "resolved", "resolved_at": now, "resolution_reason": "recovered",
                  "resolution_note": recovery_msg[:300]}},
    )
    # Web push di ripristino (best-effort)
    rec = dict(active)
    rec["status"] = "resolved"
    rec["resolved_at"] = now
    rec["title"] = "Ripristino: " + active.get("title", "")
    rec["message"] = recovery_msg
    rec["severity"] = "low"
    try:
        import webpush as _wp
        await _wp.notify_new_alert(db, rec)
    except Exception as _se:  # noqa: BLE001
        silent_errors.note("hardware_alerts._resolve_alert", _se)
    # Telegram: UN solo messaggio di rientro, SOLO se l'apertura era stata
    # notificata su Telegram (mantiene 1 apertura + 1 rientro, chat non intasata).
    # Passa per notify_recovery_telegram che bypassa la soglia severità (il rientro
    # è "low" ma va comunque inviato) e riporta la durata del disservizio.
    if active.get("telegram_notified") and not active.get("flapping"):
        try:
            _act = dict(active)
            _act["resolved_at"] = now
            await notify_recovery_telegram(db, _act, detail=recovery_msg)
        except Exception as _se:  # noqa: BLE001
            silent_errors.note("hardware_alerts._resolve_alert", _se)


_SEV_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


async def _emit_or_update(db, cfg, *, client_id: str, client_name: str,
                          device_name: str, device_ip: str, device_type: str,
                          dedup_key: str, severity: str, title: str,
                          message: str, source_type: str = SOURCE_TYPE) -> None:
    active = await db.alerts.find_one({"dedup_key": dedup_key, "status": "active"}, {"_id": 0})
    if active:
        old_sev = active.get("severity")
        changed = old_sev != severity or active.get("message") != message
        if not changed:
            from alert_filter import touch_alert
            await touch_alert(db, {"id": active["id"]})
        if changed:
            await db.alerts.update_one(
                {"id": active["id"]},
                {"$set": {"severity": severity, "title": title, "message": message,
                          "last_seen_at": datetime.now(timezone.utc).isoformat()}},
            )
        # Ri-notifica su Telegram SOLO se la severità è PEGGIORATA (escalation),
        # non a ogni cambio di messaggio (es. CPU 85%→86% o temperatura che oscilla)
        # → così resta 1 messaggio di apertura, niente flood in chat.
        escalated = _SEV_RANK.get(severity, 0) > _SEV_RANK.get(old_sev, 0)
        if escalated:
            upd = {**active, "severity": severity, "title": title, "message": message,
                   "force_telegram": True}
            try:
                await _dispatch_notification(db, cfg, upd)
            except Exception as _se:  # noqa: BLE001
                silent_errors.note("hardware_alerts._emit_or_update", _se)
        return
    # Anti-flapping: se lo stesso problema si era chiuso da <30 min, lo riapre in silenzio.
    from datetime import timedelta
    _since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    recent = await db.alerts.find_one(
        {"dedup_key": dedup_key, "status": "resolved", "resolved_at": {"$gte": _since}},
        {"_id": 0, "id": 1}, sort=[("resolved_at", -1)])
    if recent:
        await db.alerts.update_one(
            {"id": recent["id"]},
            {"$set": {"status": "active", "severity": severity, "title": title, "message": message,
                      "last_seen_at": datetime.now(timezone.utc).isoformat(), "flapping": True},
             "$unset": {"resolved_at": "", "resolution_reason": ""}, "$inc": {"flap_count": 1}})
        return
    alert = _mk_alert(client_id, client_name, device_name, device_ip,
                      device_type, severity, source_type, title, message)
    alert["dedup_key"] = dedup_key
    # Gli allarmi hardware switch (ventole/PSU/temp/CPU/memoria) vanno SEMPRE su
    # Telegram, anche i "high", bypassando la soglia minima (come per iLO).
    alert["force_telegram"] = True
    try:
        inserted = await insert_alert_if_emit(db, alert)
        if inserted:
            await _dispatch_notification(db, cfg, alert)
    except Exception as e:  # noqa: BLE001
        logger.debug("hardware alert emit failed key=%s err=%s", dedup_key, e)


def _eval_percent(vm: dict, kind: str, warn: Optional[float], crit: Optional[float],
                  ok=None):
    """Ritorna (severity|None, value|None) per metriche numeriche (cpu/mem/temp).
    `ok` = validatore di range opzionale per scartare valori implausibili/sentinella."""
    peak: Optional[float] = None
    for key, val in vm.items():
        if _classify(key) != kind:
            continue
        for v in _values(val):
            if int(v) in SENTINELS:
                continue
            if ok is not None and not ok(v):
                continue
            if peak is None or v > peak:
                peak = v
    if peak is None:
        return None, None
    if crit is not None and peak >= crit:
        return "critical", peak
    if warn is not None and peak >= warn:
        return "high", peak
    return None, peak


async def evaluate_hardware_alerts(db, *, client_id: str, device_ip: str,
                                   vendor_metrics: dict,
                                   profile_key: Optional[str] = None,
                                   sys_name: Optional[str] = None) -> None:
    """Valuta le vendor_metrics contro le soglie del profilo ed emette/risolve
    gli alert hardware. Chiamata dal bridge SNMP solo se il device e' reachable
    e ha vendor_metrics."""
    if not isinstance(vendor_metrics, dict) or not vendor_metrics:
        return
    try:
        from device_profiles import get_effective_profile
    except Exception:  # noqa: BLE001
        return

    # Contesto per l'alert (client + device name/type + profile_key)
    device_name = sys_name or ""
    device_type = ""
    device_temp_override = {}
    mdoc = None
    try:
        mdoc = await db.managed_devices.find_one(
            {"client_id": client_id, "ip": device_ip},
            {"_id": 0, "hostname": 1, "name": 1, "device_name": 1, "device_class": 1,
             "device_type": 1, "profile_key": 1, "temp_warn_c": 1, "temp_crit_c": 1},
        )
        if mdoc:
            device_name = mdoc.get("hostname") or mdoc.get("name") or mdoc.get("device_name") or device_name
            device_type = mdoc.get("device_type") or ""
            if not profile_key:
                profile_key = mdoc.get("profile_key")
            device_temp_override = {"warn": mdoc.get("temp_warn_c"), "crit": mdoc.get("temp_crit_c")}
    except Exception as _se:  # noqa: BLE001
        silent_errors.note("hardware_alerts.evaluate_hardware_alerts", _se)
    if not profile_key:
        try:
            ps = await db.device_poll_status.find_one(
                {"client_id": client_id, "device_ip": device_ip},
                {"_id": 0, "profile_key": 1},
            )
            if ps:
                profile_key = ps.get("profile_key")
        except Exception as _se:  # noqa: BLE001
            silent_errors.note("hardware_alerts.evaluate_hardware_alerts", _se)
    if not profile_key:
        return
    prof = await get_effective_profile(db, profile_key) or {}
    thresholds = prof.get("thresholds") or {}
    # Soglie temperatura per-tipo impostate dal cliente (override profilo/default)
    client_temp_by_type = {}
    try:
        _at = await db.alert_thresholds.find_one(
            {"client_id": client_id}, {"_id": 0, "temp_by_type": 1})
        if _at:
            client_temp_by_type = _at.get("temp_by_type") or {}
    except Exception as _se:  # noqa: BLE001
        silent_errors.note("hardware_alerts.evaluate_hardware_alerts", _se)
    _dt = temp_type_key(device_type, mdoc.get("device_class") if mdoc else None, profile_key, prof.get("family"))
    device_type = _dt or device_type
    _has_temp_override = any(
        isinstance(v, (int, float)) for v in (device_temp_override or {}).values())
    _has_client_temp = bool(client_temp_by_type.get(_dt))
    # Prima si usciva se il profilo non aveva soglie; ora si prosegue anche solo
    # per valutare la TEMPERATURA se c'è un override device o una soglia cliente.
    if not thresholds and not _has_temp_override and not _has_client_temp:
        return

    cfg = await get_config(db)
    client_name = ""
    try:
        cdoc = await db.clients.find_one({"id": client_id}, {"_id": 0, "name": 1})
        if cdoc:
            client_name = cdoc.get("name") or ""
    except Exception as _se:  # noqa: BLE001
        silent_errors.note("hardware_alerts.evaluate_hardware_alerts", _se)
    device_name = device_name or device_ip

    # ---- CPU % (con debounce: solo dopo N cicli consecutivi sopra soglia) ----
    cpu_cycles = int(cfg.get("hw_cpu_breach_cycles") or CPU_BREACH_CYCLES_DEFAULT)
    if cpu_cycles < 1:
        cpu_cycles = 1
    sev, val = _eval_percent(vendor_metrics, "cpu",
                             _threshold(thresholds, "cpu_warn_pct"),
                             _threshold(thresholds, "cpu_crit_pct"), ok=_pct_ok)
    dk = f"{client_id}:{device_ip}:cpu"
    if sev:
        streak = await _bump_streak(db, dk)
        # Se un alert e' gia' attivo (breach confermato) aggiorna sempre;
        # altrimenti emetti solo dopo `cpu_cycles` breach consecutivi.
        already = await db.alerts.find_one({"dedup_key": dk, "status": "active"}, {"_id": 0, "id": 1})
        if already or streak >= cpu_cycles:
            lbl = "critica" if sev == "critical" else "elevata"
            await _emit_or_update(
                db, cfg, client_id=client_id, client_name=client_name,
                device_name=device_name, device_ip=device_ip, device_type=device_type,
                dedup_key=dk, severity=sev,
                title=f"CPU {lbl} su {device_name}",
                message=(f"Utilizzo CPU al {val:.0f}% (soglia {sev.upper()} superata) "
                         f"per {streak} cicli consecutivi su {device_name} ({device_ip})."),
            )
        # else: breach in corso ma non ancora confermato -> nessun alert (picco)
    elif val is not None:
        await _reset_streak(db, dk)
        await _resolve_alert(db, cfg, dk, f"CPU rientrata al {val:.0f}% su {device_name} ({device_ip}).")

    # ---- RAM % ----
    sev, val = _eval_percent(vendor_metrics, "mem",
                             _threshold(thresholds, "mem_warn_pct"),
                             _threshold(thresholds, "mem_crit_pct"), ok=_pct_ok)
    dk = f"{client_id}:{device_ip}:mem"
    if sev:
        lbl = "critica" if sev == "critical" else "elevata"
        await _emit_or_update(
            db, cfg, client_id=client_id, client_name=client_name,
            device_name=device_name, device_ip=device_ip, device_type=device_type,
            dedup_key=dk, severity=sev,
            title=f"Memoria {lbl} su {device_name}",
            message=f"Utilizzo memoria al {val:.0f}% (soglia {sev.upper()} superata) su {device_name} ({device_ip}).",
        )
    elif val is not None:
        await _resolve_alert(db, cfg, dk, f"Memoria rientrata al {val:.0f}% su {device_name} ({device_ip}).")

    # ---- Temperatura (C) ----  soglie: override device > cliente-per-tipo > profilo > default-tipo
    _tw, _tc = resolve_temp_thresholds(thresholds, device_type, device_temp_override, client_temp_by_type)
    sev, val = _eval_percent(
        vendor_metrics, "temp", _tw, _tc, ok=_temp_ok,
    )
    dk = f"{client_id}:{device_ip}:temp"
    if sev:
        lbl = "critica" if sev == "critical" else "elevata"
        _soglia = _tc if sev == "critical" else _tw
        await _emit_or_update(
            db, cfg, client_id=client_id, client_name=client_name,
            device_name=device_name, device_ip=device_ip, device_type=device_type,
            dedup_key=dk, severity=sev,
            title=f"Temperatura {lbl} su {device_name}",
            message=(f"Temperatura a {val:.0f}\u00b0C su {device_name} ({device_ip}) — "
                     f"superata soglia {sev.upper()} di {_soglia:.0f}\u00b0C "
                     f"(tipo dispositivo: {device_type or 'generico'})."),
        )
    elif val is not None:
        await _resolve_alert(db, cfg, dk, f"Temperatura rientrata a {val:.0f}\u00b0C su {device_name} ({device_ip}).")

    # ---- Ventole / Alimentatori (solo profili con enum verificato) ----
    healthy = FAN_PSU_HEALTHY_STATES.get(profile_key)
    if healthy is not None:
        for kind, label in (("fan", "ventola"), ("psu", "alimentatore")):
            merged: dict = {}
            for key, mv in vendor_metrics.items():
                if _classify(key) != kind:
                    continue
                merged.update(mv if isinstance(mv, dict) else {"1": mv})
            seen = await load_active_seen(db, client_id, device_ip, kind)
            states = normalize_fan_psu_states(profile_key, merged, active_seen=seen)
            now_active = {i for i, s in states.items() if s["state"] == "ok"}
            if now_active - seen:
                await db.hardware_alert_state.update_one(
                    {"dedup_key": _active_idx_key(client_id, device_ip, kind)},
                    {"$addToSet": {"idx": {"$each": sorted(now_active - seen)}}}, upsert=True)
            faulty = [f"#{i}={s['code']}" for i, s in states.items() if s["state"] == "fault"]
            dk = f"{client_id}:{device_ip}:{kind}_fault"
            if faulty:
                await _emit_or_update(
                    db, cfg, client_id=client_id, client_name=client_name,
                    device_name=device_name, device_ip=device_ip, device_type=device_type,
                    dedup_key=dk, severity="critical",
                    title=f"Guasto {label} su {device_name}",
                    message=(f"Stato {label}/e anomalo su {device_name} ({device_ip}): "
                             f"{', '.join(faulty)}. Verifica hardware necessaria."),
                )
            else:
                await _resolve_alert(db, cfg, dk,
                                     f"{label.capitalize()}/e tornata/e normale/i su {device_name} ({device_ip}).")
