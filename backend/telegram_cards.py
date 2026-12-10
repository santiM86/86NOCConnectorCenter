"""BLOCCO T: testo delle schede Telegram (funzioni pure, nessun I/O).
Scheda singola, gruppo sede, risolto, escalation, presa in carico, riepilogo mattutino."""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Rome")
except Exception:  # noqa: BLE001
    _TZ = timezone.utc

MAX_LEN = 4096


def _clock() -> datetime:  # sostituibile nei test
    return datetime.now(timezone.utc)  # noqa

SEV = {"critical": ("🔴", "CRITICO"), "high": ("🟠", "ALTO"), "medium": ("🟡", "MEDIO"),
       "low": ("🔵", "INFO"), "info": ("🔵", "INFO")}
SEV_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 3}

TYPES = {  # tipo: (etichetta, impatto)
    "firewall": ("Firewall", "internet, VPN e collegamenti tra sedi interrotti"),
    "dc": ("Domain controller", "accesso utenti, DNS e cartelle condivise a rischio"),
    "server": ("Server", "servizi e applicazioni ospitati non disponibili"),
    "switch": ("Switch", "i dispositivi collegati a valle restano senza rete"),
    "nas": ("NAS", "file condivisi e backup non disponibili"),
    "ap": ("Access point", "Wi-Fi assente nella zona coperta"),
    "ups": ("UPS", "rischio spegnimento degli apparati in caso di blackout"),
    "ilo": ("Gestione server (iLO)", "controllo hardware del server non disponibile"),
    "printer": ("Stampante", "stampa non disponibile"),
    "pc": ("PC", "una sola postazione di lavoro ferma"),
}
TYPE_RANK = {t: i for i, t in enumerate(TYPES)}
_TYPE_ALIASES = {
    "router": "firewall", "zyxel-usg": "firewall", "usg": "firewall", "gateway": "firewall",
    "l3_switch": "switch", "core_switch": "switch", "access_switch": "switch",
    "access_point": "ap", "wifi": "ap", "qnap": "nas", "synology": "nas", "storage": "nas",
    "stampante": "printer", "workstation": "pc", "endpoint": "pc", "laptop": "pc", "desktop": "pc",
    "hypervisor": "server", "vm": "server", "idrac": "ilo",
}

FAMILIES = {  # famiglia: (etichetta italiana, impatto se il tipo non è noto, azioni)
    "down": ("Dispositivo irraggiungibile", "servizio del dispositivo non disponibile",
             ["Verifica alimentazione e cavo di rete", "Chiedi al referente in sede se è in uso",
              "Apri ticket se non torna entro 15 min"]),
    "wan": ("Connessione internet", "sede senza internet/VPN: servizi cloud e telefonia a rischio",
            ["Verifica lo stato linea sul portale dell'operatore", "Controlla il firewall da remoto (Nebula)",
             "Chiama il referente e apri ticket all'operatore"]),
    "backbone": ("Dorsale di rete", "i dispositivi a valle dello switch sono senza rete",
                 ["Controlla la porta dorsale sullo switch padre", "Verifica cavo/fibra tra i due switch",
                  "Chiama il referente in sede"]),
    "backup": ("Backup VM", "nessun backup recente: in caso di guasto si perdono i dati dall'ultimo backup riuscito",
               ["Apri il job nella console di backup e leggi l'errore", "Rilancia il job manualmente",
                "Verifica lo spazio sul repository"]),
    "datto": ("Datto RMM", "monitoraggio remoto e patch del PC non attivi",
              ["Apri il dispositivo nel portale Datto RMM", "Riavvia il servizio agente se il PC è acceso"]),
    "security": ("Sicurezza", "possibile compromissione o esposizione: rischio per i dati",
                 ["Isola l'host se l'attività è confermata", "Verifica l'attività con l'utente",
                  "Apri un incidente di sicurezza"]),
    "hardware": ("Hardware server (iLO)", "rischio guasto fisico del server o dell'apparato",
                 ["Apri la console iLO e verifica il componente", "Apri ticket al produttore se in garanzia",
                  "Pianifica la sostituzione"]),
    "vm": ("Macchina virtuale", "servizi della VM non disponibili",
           ["Avvia la VM dalla console Hyper-V", "Controlla gli eventi dell'host"]),
    "connector": ("Connettore ARGUS", "ARGUS non vede più la sede: allarmi della sede ciechi",
                  ["Verifica che il PC connettore sia acceso", "Controlla internet della sede"]),
    "perf": ("Prestazioni", "rallentamenti per gli utenti",
             ["Controlla i processi che consumano risorse", "Valuta un riavvio in orario concordato"]),
    "generic": ("Avviso", "da valutare", ["Apri l'alert in ARGUS e verifica i dettagli"]),
}

_ACTIONS_BY_TYPE = {
    "firewall": ["Verifica la WAN dal portale Nebula/firewall", "Chiama il referente in sede", "Apri ticket all'operatore se la linea è giù"],
    "switch": ["Controlla alimentazione e uplink dello switch", "Verifica la porta dorsale sul core", "Chiama il referente in sede"],
    "server": ["Verifica dalla console iLO/Hyper-V se è acceso", "Controlla i servizi critici (AD, DNS, file)", "Avvisa il cliente se supera 15 min"],
}
_ACTIONS_BY_TYPE["dc"] = _ACTIONS_BY_TYPE["server"]
_ACTIONS_BY_TYPE["nas"] = ["Verifica dalla pagina di gestione del NAS", "Controlla alimentazione e dischi", "Verifica i backup che lo usano"]

ROOT_CAUSES = {
    "site_isolated": "tutta la sede irraggiungibile: probabile WAN/firewall",
    "site_power_down": "sede spenta: probabile mancanza corrente o linea giù",
    "isp_down": "linea internet dell'operatore giù",
    "switch_down": "switch a monte giù: i dispositivi collegati non rispondono",
    "switch_unreachable": "switch a monte non raggiungibile",
    "switch_mgmt_down": "switch non gestibile (il traffico potrebbe passare)",
    "firewall_mgmt_down": "firewall non gestibile (il traffico potrebbe passare)",
    "server_down": "solo questo host: server spento o bloccato",
    "server_powered_off": "server spento",
    "vm_powered_off": "VM spenta",
    "vm_unexpected_shutdown": "VM spenta in modo anomalo",
    "os_hung": "sistema operativo bloccato (l'hardware risponde)",
    "os_unresponsive_hyperv": "sistema operativo bloccato (la VM è accesa)",
    "unreachable": "solo questo host",
    "connector_blind": "connettore ARGUS della sede non risponde",
    "monitoring_blind": "monitoraggio della sede non disponibile",
    "datto_agent_issue": "agente Datto non funziona, l'host è raggiungibile",
}
_PREFIX_RX = re.compile(r"^\s*(rientrato|critico|critical|alert|allarme|warning|attenzione|info|escalation)\s*[:\-\u2014·]\s*", re.I)


def cap(text: str) -> str:
    """Taglia a fine riga sotto il limite Telegram (mai a metà di un tag)."""
    if len(text) <= MAX_LEN:
        return text
    return text[:text.rfind("\n", 0, MAX_LEN - 20)] + "\n…"


def esc(v: Any) -> str:
    return html.escape(str(v or ""), quote=False)


def device_kind(device_type: Any, name: Any = "") -> Optional[str]:
    t = str(device_type or "").strip().lower()
    n = str(name or "").lower()
    if re.search(r"(^|[^a-z])(dc\d*|domain|pdc|ad\d*)([^a-z]|$)", n) and t in ("server", "", "generic"):
        return "dc"
    t = _TYPE_ALIASES.get(t, t)
    return t if t in TYPES else None


def family(source_type: Any) -> str:
    s = str(source_type or "").lower()
    if s == "corr_backbone_down":
        return "backbone"
    if s in ("corr_isp_down", "corr_site_power_down", "corr_site_isolated", "site_blackout", "isp_outage_watch") \
            or s.startswith(("external_monitor", "wan_")) or s == "vendor_vpn_down":
        return "wan"
    if s.startswith("datto"):
        return "datto"
    if s.startswith(("connector", "agent_")):
        return "connector"
    if s == "backup" or "vmbackup" in s or s.startswith("backup"):
        return "backup"
    if s.startswith(("osint", "seclog", "security", "rogue", "kev")) or s in ("new_devices_detected", "traffic_anomaly"):
        return "security"
    if s.startswith(("redfish", "ilo", "vendor_", "predictive")) or s == "threshold_temp":
        return "hardware"
    if s.startswith("hyperv_vm"):
        return "vm"
    if s.startswith(("threshold_", "metric_rule", "latency")):
        return "perf"
    if s.startswith("corr_") or "offline" in s or "down" in s or s.startswith("vital"):
        return "down"
    return "generic"


def _dt(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def hhmm(v: Any) -> str:
    d = _dt(v)
    return d.astimezone(_TZ).strftime("%H:%M") if d else ""


def duration(start: Any, end: Any = None) -> str:
    s, e = _dt(start), _dt(end) or _clock()
    if not s:
        return ""
    m = max(0, int((e - s).total_seconds() // 60))
    if m < 1:
        return "meno di 1 min"
    if m < 60:
        return f"{m} min"
    h, mm = divmod(m, 60)
    if h < 24:
        return f"{h} h {mm} min" if mm else f"{h} h"
    d, hh = divmod(h, 24)
    return f"{d} g {hh} h" if hh else f"{d} g"


def _clean_title(a: Dict[str, Any]) -> str:
    t = str(a.get("title") or "")
    while _PREFIX_RX.match(t):
        t = _PREFIX_RX.sub("", t, count=1)
    t = re.sub(r"\s+[\u2014-]\s+[A-Z_ ]{4,}$", "", t)  # suffisso tecnico "— SERVER DOWN"
    for rep in (a.get("client_name"),):
        if rep and len(str(rep)) > 2:
            t = re.sub(re.escape(str(rep)) + r"\s*[:\-\u2014·]?\s*", "", t, flags=re.I)
    return re.sub(r"\s{2,}", " ", t).strip(" -—·:") or FAMILIES[family(a.get("source_type"))][0]


def what(a: Dict[str, Any], kind: Optional[str]) -> str:
    fam = family(a.get("source_type"))
    name = a.get("device_name") or a.get("device_ip") or ""
    label = TYPES[kind][0] if kind else "Dispositivo"
    st = str(a.get("source_type") or "")
    if st == "corr_site_power_down":
        return "Sede irraggiungibile: possibile mancanza corrente"
    if st in ("corr_site_isolated", "site_blackout"):
        return "Sede irraggiungibile"
    if fam == "down" and name:
        return f"{label} {name} non risponde"
    if fam == "backbone" and name:
        return f"Dorsale verso lo switch {name} interrotta"
    return _clean_title(a)[:140]


def impact(a: Dict[str, Any], kind: Optional[str]) -> str:
    fam = family(a.get("source_type"))
    if kind and fam in ("down", "generic"):
        return TYPES[kind][1]
    return FAMILIES[fam][1]


def cause(a: Dict[str, Any], ctx: Dict[str, Any]) -> str:
    st = str(a.get("source_type") or "")
    rc = st[5:] if st.startswith("corr_") else str(a.get("root_cause") or "")
    txt = ROOT_CAUSES.get(rc)
    if not txt and family(st) == "down":
        n = int(ctx.get("client_down_recent") or 0)
        txt = (f"altri {n} dispositivi della sede giù: probabile WAN/firewall" if n >= 2 else "solo questo host")
    if not txt:
        return ""
    conf = a.get("confidence")
    try:
        conf = float(conf)
        conf = conf * 100 if conf <= 1 else conf
        return f"{txt} (confidenza {int(round(conf))}%)"
    except (TypeError, ValueError):
        return txt


def actions(a: Dict[str, Any], kind: Optional[str]) -> List[str]:
    fam = family(a.get("source_type"))
    if fam == "down" and kind in _ACTIONS_BY_TYPE:
        return _ACTIONS_BY_TYPE[kind]
    return FAMILIES[fam][2]


def link_line(a_id: str, base_url: str, path: Optional[str] = None, tail: str = "") -> str:
    a_id = str(a_id or "")
    tail = tail or "ID " + esc(a_id[:8] if re.match(r"^[0-9a-f]{8}-", a_id) else a_id[-8:])
    if base_url:
        url = esc(base_url.rstrip("/") + (path or f"/alerts/{a_id}"))
        return f'🔗 <a href="{url}">Apri in ARGUS</a> · {tail}'
    return tail


def _sev(a: Dict[str, Any]):
    return SEV.get(str(a.get("severity") or "medium").lower(), SEV["medium"])


def fmt_card(a: Dict[str, Any], device: Optional[Dict[str, Any]] = None,
             ctx: Optional[Dict[str, Any]] = None, base_url: str = "") -> str:
    ctx, device = ctx or {}, device or {}
    icon, lbl = _sev(a)
    kind = device_kind(device.get("device_type") or a.get("device_type"), a.get("device_name"))
    site = a.get("site_name") or device.get("site_name") or device.get("site")
    head = f"{icon} {lbl} · <b>{esc(a.get('client_name') or 'Cliente sconosciuto')}</b>" + (f" · {esc(site)}" if site else "")
    lines = [head, f"<b>Cosa:</b> {esc(what(a, kind))}"]
    if str(a.get("device_name") or "").upper().startswith("ARGUS-PROVA-ALLARME"):
        lines.insert(0, "🧪 <b>PROVA ALLARME</b> settimanale – nessun intervento richiesto")
    dev = [x for x in (a.get("device_name"), a.get("device_ip") or device.get("ip"), TYPES[kind][0] if kind else None) if x]
    if dev:
        lines.append("<b>Dispositivo:</b> " + " · ".join(esc(x) for x in dict.fromkeys(dev)))
    since = hhmm(a.get("created_at"))
    if since:
        rep = int(a.get("occurrences") or a.get("reopened_count") or 0)
        lines.append(f"<b>Da quando:</b> {since} (da {duration(a.get('created_at'))})" + (f" · ripetuto {rep + 1} volte" if rep >= 1 else ""))
    lines.append(f"<b>Impatto:</b> {esc(impact(a, kind))}")
    c = cause(a, ctx)
    if c:
        lines.append(f"<b>Causa probabile:</b> {esc(c)}")
    acts = actions(a, kind)[:3]
    lines.append("<b>Cosa fare:</b> " + " ".join(f"{i}) {esc(x)}" for i, x in enumerate(acts, 1)))
    lines.append(link_line(a.get("id"), base_url))
    return cap("\n".join(lines))


def item_sort_key(it: Dict[str, Any]):
    kind = device_kind(it.get("device_type"), it.get("device_name"))
    return (SEV_RANK.get(str(it.get("severity")).lower(), 9), TYPE_RANK.get(kind, 99), str(it.get("device_name") or ""))


_SITE_CAUSES = ("site_power_down", "site_isolated", "isp_down", "switch_down", "switch_unreachable")


def group_cause(items: List[Dict[str, Any]]) -> str:
    rcs = {str(i.get("source_type") or "")[5:] for i in items}
    for rc in _SITE_CAUSES:
        if rc in rcs:
            return ROOT_CAUSES[rc]
    kinds = {device_kind(i.get("device_type"), i.get("device_name")) for i in items}
    downs = sum(1 for i in items if family(i.get("source_type")) in ("down", "wan", "backbone"))
    if downs >= 3 or "firewall" in kinds:
        return "probabile WAN/firewall"
    return ""


_STATE_MARK = {"acknowledged": "✅ ", "resolved": "🟢 "}


def fmt_group(client_name: str, items: List[Dict[str, Any]], base_url: str = "", client_id: str = "",
              gid: str = "") -> str:
    items = sorted(items, key=item_sort_key)
    icon, lbl = _sev(items[0])
    downs = all(family(i.get("source_type")) in ("down", "wan", "backbone") for i in items)
    what_txt = f"{len(items)} dispositivi giù" if downs else f"{len(items)} problemi"
    gc = group_cause(items)
    lines = [f"{icon} {lbl} · <b>{esc(client_name)}</b> · {what_txt}" + (f" – {esc(gc)}" if gc else "")]
    first = min((i.get("created_at") for i in items if i.get("created_at")), default=None)
    if first:
        lines.append(f"<b>Da quando:</b> {hhmm(first)} (da {duration(first)})")
    for it in items[:12]:
        kind = device_kind(it.get("device_type"), it.get("device_name"))
        name = it.get("device_name") or it.get("device_ip") or _clean_title(it)
        bits = [TYPES[kind][0] if kind else None, name, it.get("device_ip") if it.get("device_ip") != name else None]
        row = " · ".join(esc(b) for b in bits if b)
        if family(it.get("source_type")) not in ("down", "wan", "backbone"):
            row += f" – {esc(_clean_title(it)[:70])}"
        st = it.get("state")
        lines.append(f"• {_STATE_MARK.get(st, '')}" + (f"<s>{row}</s>" if st == "resolved" else row))
    if len(items) > 12:
        lines.append(f"… e altri {len(items) - 12}")
    top = items[0]
    lines.append("<b>Cosa fare:</b> " + " ".join(
        f"{i}) {esc(x)}" for i, x in enumerate(actions(top, device_kind(top.get("device_type"), top.get("device_name")))[:3], 1)))
    lines.append(link_line(gid or top.get("id"), base_url, f"/client/{client_id}" if client_id else None, f"{len(items)} alert"))
    return cap("\n".join(lines))


def fmt_resolved(a: Dict[str, Any], detail: str = "") -> str:
    name = a.get("device_name") or a.get("device_ip") or _clean_title(a)
    start, end = a.get("created_at"), a.get("resolved_at") or _clock().isoformat()
    dur = duration(start, end)
    txt = f"🟢 RISOLTO · <b>{esc(a.get('client_name') or 'Cliente')}</b> · {esc(name)}"
    if dur:
        txt += f" – giù per {dur} ({hhmm(start)}–{hhmm(end)})"
    if detail:
        txt += f"\n{esc(detail[:300])}"
    return txt


def fmt_escalation(a: Dict[str, Any], wait_min: int, level: int = 2) -> str:
    name = a.get("device_name") or a.get("device_ip") or _clean_title(a)
    return (f"⏫ <b>ESCALATION livello {level}</b> – nessuno ha preso in carico da {int(wait_min)} min\n"
            f"<b>{esc(a.get('client_name') or 'Cliente')}</b> · {esc(name)}")


def status_ack(user_name: str, at: Any = None) -> str:
    return f"✅ Preso in carico da <b>{esc(user_name)}</b>" + (f" · {hhmm(at)}" if at else "")


def status_resolved(a: Dict[str, Any]) -> str:
    end = a.get("resolved_at") or _clock().isoformat()
    dur = duration(a.get("created_at"), end)
    return f"🟢 Risolto alle {hhmm(end)}" + (f" (giù per {dur})" if dur else "")


def status_note(user_name: str, text: str) -> str:
    t = str(text or "").strip().replace("\n", " ")
    return f"📝 <b>{esc(user_name)}</b>: {esc(t[:120] + ('…' if len(t) > 120 else ''))}"


def note_prompt(a_label: str) -> str:
    return f"📝 Scrivi la nota per <b>{esc(a_label)}</b> rispondendo a questo messaggio."


def status_muted(user_name: str, until: Any) -> str:
    return f"🔕 Silenziato fino alle {hhmm(until)} da <b>{esc(user_name)}</b>"


def keyboard(ref: str, base_url: str = "", path: str = "", resolved: bool = False) -> Dict[str, Any]:
    rows = []
    if not resolved:
        rows.append([{"text": "👤 Prendo io", "callback_data": f"ack:{ref}"[:64]},
                     {"text": "🔕 Silenzia 1h", "callback_data": f"mute:{ref}"[:64]},
                     {"text": "📝 Nota", "callback_data": f"note:{ref}"[:64]}])
    if base_url.startswith("https://") and path:
        rows.append([{"text": "🔗 Apri", "url": base_url.rstrip("/") + path}])
    return {"inline_keyboard": rows}


# Riepilogo mattutino: solo ciò che è GIÙ o guasto reale; niente rumore (vulnerabilità, patch, certificati, licenze, sync Datto).
MORNING_INCLUDE_RX = (r"^(corr_|vital|zyxel|external_monitor|wan_|isp_|site_|backup|vmbackup|redfish|ilo|vendor_|"
                      r"predictive|hyperv_vm|connector|agent_|osint_c2|seclog|security|rogue|port_link|switch_)|offline|down")
MORNING_NOISE_RX = r"kev|cve|vuln|patch|cert|licen|sync|osint_new_port|new_devices"
VULN_RX = r"kev|cve|vuln"


def morning_relevant(source_type: Any) -> bool:
    s = str(source_type or "").lower()
    return bool(re.search(MORNING_INCLUDE_RX, s)) and not re.search(MORNING_NOISE_RX, s)


def fmt_morning(rows: List[Dict[str, Any]], resolved_night: int, time_lbl: str, max_clients: int = 15,
                vulns: int = 0) -> str:
    """rows: [{client_name, alerts:[{severity, title, device_name, acknowledged_by}], total}] già filtrati."""
    head = f"☀️ <b>Buongiorno · ARGUS</b> ({esc(time_lbl)})"
    tot = sum(r.get("total", len(r.get("alerts") or [])) for r in rows)
    lines = [head, f"Giù o guasti (critici/alti): <b>{tot}</b> in {len(rows)} clienti · risolti stanotte: <b>{resolved_night}</b>"]
    if not rows:
        lines.append("Nessun dispositivo giù o guasto critico aperto. ✅")
    rows = sorted(rows, key=lambda r: (min((SEV_RANK.get(x.get("severity"), 9) for x in r["alerts"]), default=9), -r.get("total", 0)))
    for r in rows[:max_clients]:
        lines.append(f"\n<b>{esc(r['client_name'])}</b> ({r.get('total', len(r['alerts']))})")
        for x in sorted(r["alerts"], key=lambda x: SEV_RANK.get(x.get("severity"), 9))[:3]:
            icon = SEV.get(x.get("severity"), SEV["medium"])[0]
            who = f" · ✅ {esc(x['acknowledged_by'])}" if x.get("acknowledged_by") else " · da prendere"
            name = x.get("device_name")
            w = what(x, device_kind(x.get("device_type"), name))[:80]
            lines.append(f"{icon} {esc(w)}" + (f" ({esc(name)})" if name and str(name) not in w else "") + who)
        extra = r.get("total", 0) - min(3, len(r["alerts"]))
        if extra > 0:
            lines.append(f"   … e altri {extra}")
    if len(rows) > max_clients:
        lines.append(f"\n… e altri {len(rows) - max_clients} clienti")
    if vulns:
        lines.append(f"\nVulnerabilità aperte: {vulns}, dettagli in ARGUS")
    return cap("\n".join(lines))
