"""TV Dashboard - Full-screen NOC monitoring view for wall displays.
Provides aggregated, enriched data optimized for at-a-glance monitoring."""
import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
import hashlib
import secrets
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from database import db
from deps import get_current_user

logger = logging.getLogger("tv_dashboard")
router = APIRouter(prefix="/api/tv", tags=["tv-dashboard"])
admin_router = APIRouter(prefix="/api/admin/tv-keys", tags=["tv-keys"])


# ---- P0.5 Chiave TV per schermo (hashata, revocabile) ----
def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def require_tv_access(request: Request, key: Optional[str] = Query(None)) -> dict:
    """Accesso TV: chiave schermo valida (?key= o header X-TV-Key) oppure utente loggato."""
    k = key or request.headers.get("X-TV-Key")
    if k:
        doc = await db.tv_keys.find_one({"key_hash": _hash_key(k), "revoked_at": None}, {"_id": 0, "id": 1, "name": 1})
        if doc:
            now = datetime.now(timezone.utc)
            await db.tv_keys.update_one(
                {"id": doc["id"], "$or": [{"last_used_at": None},
                                          {"last_used_at": {"$lt": (now - timedelta(minutes=1)).isoformat()}}]},
                {"$set": {"last_used_at": now.isoformat(),
                          "last_ip": request.client.host if request.client else None}})
            return {"tv_key": doc["id"]}
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        from fastapi.security import HTTPAuthorizationCredentials
        return await get_current_user(request, HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth[7:]))
    raise HTTPException(status_code=401, detail="Chiave TV mancante o revocata")


class TvKeyCreate(BaseModel):
    name: str


def _admin(current_user: dict) -> None:
    if current_user.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Solo admin")


@admin_router.get("")
async def list_tv_keys(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    return await db.tv_keys.find({}, {"_id": 0, "key_hash": 0}).sort("created_at", -1).to_list(None)


@admin_router.post("")
async def create_tv_key(body: TvKeyCreate, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    name = body.name.strip()[:80]
    if not name:
        raise HTTPException(status_code=400, detail="Nome schermo obbligatorio")
    key = "tv_" + secrets.token_urlsafe(24)
    doc = {"id": str(uuid.uuid4()), "name": name, "key_hash": _hash_key(key), "prefix": key[:7],
           "created_at": datetime.now(timezone.utc).isoformat(), "created_by": current_user.get("email"),
           "revoked_at": None, "last_used_at": None, "last_ip": None}
    await db.tv_keys.insert_one(dict(doc))
    logger.info("[tv-keys] creata chiave '%s' da %s", name, current_user.get("email"))
    return {"id": doc["id"], "name": name, "key": key, "prefix": doc["prefix"]}


@admin_router.post("/{key_id}/revoke")
async def revoke_tv_key(key_id: str, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    r = await db.tv_keys.update_one({"id": key_id, "revoked_at": None}, {"$set": {
        "revoked_at": datetime.now(timezone.utc).isoformat(), "revoked_by": current_user.get("email")}})
    if not r.matched_count:
        raise HTTPException(status_code=404, detail="Chiave non trovata o gia' revocata")
    return {"ok": True}


# --- Soglie TV (Impostazioni › Schermi TV, solo admin) ------------------------
TV_SETTINGS_DEFAULT = {"connector_offline_min": 5, "feed_min_severity": "high", "feed_per_client": 30,
                       "refresh_sec": 5, "popup_sec": 30, "stale_banner_sec": 30}
_TV_LIMITS = {"connector_offline_min": (2, 60), "feed_per_client": (5, 100), "refresh_sec": (3, 60),
              "popup_sec": (5, 300), "stale_banner_sec": (10, 600)}


async def get_tv_settings() -> dict:
    doc = await db.tv_settings.find_one({"_id": "global"}, {"_id": 0}) or {}
    return {k: doc.get(k, v) for k, v in TV_SETTINGS_DEFAULT.items()}


@admin_router.get("/settings")
async def read_tv_settings(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    return await get_tv_settings()


@admin_router.put("/settings")
async def write_tv_settings(body: dict, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    patch = {}
    for k, (lo, hi) in _TV_LIMITS.items():
        if k in body:
            raw = body[k]
            v = int(raw) if isinstance(raw, (int, str)) and not isinstance(raw, bool) and str(raw).strip().lstrip("-").isdigit() else lo - 1
            if not lo <= v <= hi:
                raise HTTPException(status_code=400, detail=f"Valore fuori limite per {k}: da {lo} a {hi}")
            patch[k] = v
    if "feed_min_severity" in body:
        if body["feed_min_severity"] not in ("critical", "high"):
            raise HTTPException(status_code=400, detail="Gravità minima: critical o high")
        patch["feed_min_severity"] = body["feed_min_severity"]
    if patch:
        patch.update(updated_at=datetime.now(timezone.utc).isoformat(), updated_by=current_user.get("email"))
        await db.tv_settings.update_one({"_id": "global"}, {"$set": patch}, upsert=True)
        _tv_cache["data"] = None
        from deps import audit_logger
        from audit import AuditAction
        await audit_logger.log(AuditAction.SYSTEM_SETTINGS_CHANGE, user_id=current_user.get("id"), user_email=current_user.get("email") or "",
                               resource_type="tv_settings", details={k: v for k, v in patch.items() if k not in ("updated_at", "updated_by")})
    return await get_tv_settings()


# --- Hardware Health Matrix aggregation helpers ------------------------------

_RANK = {"critical": 3, "warning": 2, "ok": 1, "unknown": 0}
_SUBSYSTEM_KEYS = ("system", "thermal", "fans", "power", "memory", "storage", "processors", "network")

# --- Feed "Altri allarmi critici" per la TV ----------------------------------
# Allarmi critical/high da mostrare sul wallboard che NON sono coperti dalle
# sezioni esistenti (vitali offline / WAN / backup / ticker sicurezza-ISP).
# Escludiamo i source_type ridondanti (già visibili altrove) e il rumore
# (recovery, stale informativi, rogue/nuovi device, stampanti/toner).
_TV_ALERT_EXCLUDE = {
    # WAN / operatore: già nel ticker ISP o nella sezione WAN della card
    "isp_outage_watch", "external_monitor", "external_monitor_line", "wan_public_ip_change",
    # blackout / correlazioni sito: i device risultano già offline nei "vitali"
    "site_blackout", "corr_site_power_down", "corr_site_isolated", "corr_backbone_down",
    # backup: coperto dalla sezione BACKUP
    "backup", "backup_failed",
    # sicurezza / OSINT: già nel ticker sicurezza
    "osint_c2", "osint", "kev_exposure", "traffic_anomaly", "movement_anomaly",
    "latency_anomaly", "security_identity_change", "security_mac_change",
    "security_mac_ip_roam", "security_ip_mac_change",
    # rogue / nuovi device: già popup + sezione dedicata
    "rogue_device", "new_devices_detected",
    # ridondante con la sezione "vitali offline"
    "vital_device_offline",
    # recovery / stale informativi / test
    "connector_recovery", "agent_recovery", "datto_sync_recovery", "datto_server_recovery",
    "monitoring_stale", "datto_sync_stale", "pre_down_warning", "test",
}


def _looks_generic_name(name: str) -> bool:
    """Nome non identificativo: categoria Fingerbank ("A/B"), vuoto, "<nil>", solo vendor."""
    from display_name import _looks_categorical
    n = (name or "").strip()
    if not n or n.lower() in ("<nil>", "nil", "null", "sconosciuto", "unknown"):
        return True
    return _looks_categorical(n)


def _tv_alert_included(sev: str, source_type: str, title: str, min_sev: str = "high") -> bool:
    """True se l'allarme va nel feed 'altri allarmi critici' della TV."""
    if sev not in (("critical",) if min_sev == "critical" else ("critical", "high")):
        return False
    st = (source_type or "").lower()
    if st in _TV_ALERT_EXCLUDE:
        return False
    t = (title or "").lower()
    if "stampant" in t or "toner" in t:
        return False
    # NIC link iLO silenziabile: escluso (i guasti HW iLO restano inclusi)
    if st in ("redfish", "redfish_direct", "redfish_health_monitor") and (
        "nic" in t or "link" in t):
        return False
    return True


def _norm_health(h):
    h = (h or "").lower().strip()
    if h in ("critical", "failed", "fatal"):
        return "critical"
    if h in ("warning", "degraded", "predictive"):
        return "warning"
    if h in ("ok", "good"):
        return "ok"
    return "unknown"


def _worst(a: str, b: str) -> str:
    return a if _RANK.get(a, 0) >= _RANK.get(b, 0) else b


def _agg(items, getter=lambda x: x.get("health")):
    """Return worst-of across items, ignoring unknown. Returns 'unknown' if no valid item."""
    worst = "unknown"
    seen = False
    for it in items or []:
        v = _norm_health(getter(it))
        if v == "unknown":
            continue
        seen = True
        worst = _worst(worst, v)
    return worst if seen else "unknown"


def _compute_subsystems_for_device(poll_doc: dict) -> dict:
    """Compute 8-subsystem health from a single device_poll_status doc (iLO)."""
    rf = (poll_doc.get("redfish") or {}) if poll_doc else {}
    hw = (poll_doc.get("hardware") or {}) if poll_doc else {}
    # Thermal from hardware.temperatures (filter stale)
    temps = [t for t in (hw.get("temperatures") or []) if not t.get("stale")]
    thermal = _agg(temps, lambda t: t.get("condition") or t.get("health"))
    # Fans
    fans = [f for f in (hw.get("fans") or []) if not f.get("stale")]
    fans_h = _agg(fans, lambda f: f.get("condition") or f.get("health"))
    # PSUs
    psus = hw.get("power_supplies") or []
    power_h = _agg(psus, lambda p: p.get("condition") or p.get("health"))
    # Memory
    dimms = [d for d in (rf.get("memory_dimms") or []) if (d.get("capacity_mb") or 0) > 0]
    memory_h = _agg(dimms)
    # Storage (controllers + drives + failure_predicted)
    storage_items = []
    for ctrl in (rf.get("storage_controllers") or []):
        storage_items.append({"health": ctrl.get("health")})
        for dr in (ctrl.get("drives") or []):
            storage_items.append({"health": dr.get("health")})
            if dr.get("failure_predicted"):
                storage_items.append({"health": "warning"})
    storage_h = _agg(storage_items)
    # Network (only NICs that are up or were configured)
    nic_items = []
    for nic in (rf.get("network_adapters") or []):
        ls = (nic.get("link_status") or "").lower()
        if ls == "linkdown" and nic.get("speed_mbps"):
            nic_items.append({"health": "warning"})
        elif ls in ("linkup", "up"):
            nic_items.append({"health": nic.get("health") or "ok"})
    network_h = _agg(nic_items)
    # Processors: aggregated from CPU-named temperature sensors (proxy)
    cpu_t = [t for t in temps if (t.get("locale") or t.get("name") or "").lower() and
             ("cpu" in (t.get("locale") or t.get("name") or "").lower() or
              "processor" in (t.get("locale") or t.get("name") or "").lower())]
    processors_h = _agg(cpu_t, lambda t: t.get("condition") or t.get("health"))
    # System
    system_h = _norm_health(hw.get("health_status"))
    return {
        "system": system_h,
        "thermal": thermal,
        "fans": fans_h,
        "power": power_h,
        "memory": memory_h,
        "storage": storage_h,
        "processors": processors_h,
        "network": network_h,
    }


def _rollup_subsystems(list_of_subsystems):
    """Rollup worst-of across multiple device subsystems dicts."""
    out = {k: "unknown" for k in _SUBSYSTEM_KEYS}
    for subs in list_of_subsystems or []:
        if not subs:
            continue
        for k in _SUBSYSTEM_KEYS:
            out[k] = _worst(out[k], _norm_health(subs.get(k)))
    return out



def _time_ago(iso_str: str) -> str:
    """Convert ISO timestamp to human-readable 'time ago' string in Italian."""
    if not iso_str:
        return ""
    try:
        then = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        diff = now - then
        secs = int(diff.total_seconds())
        if secs < 60:
            return f"{secs}s fa"
        elif secs < 3600:
            return f"{secs // 60}m fa"
        elif secs < 86400:
            h = secs // 3600
            m = (secs % 3600) // 60
            return f"{h}h {m}m fa" if m > 0 else f"{h}h fa"
        else:
            d = secs // 86400
            return f"{d}g fa"
    except Exception:
        return ""


# Cache breve (4s) + dedup richieste concorrenti: più TV/browser in polling ogni 5s
# condividono UN solo calcolo → bassa latenza e nessun carico ripetuto sul DB.
_TV_TTL_S = 4
_tv_cache: dict = {"at": 0.0, "data": None}
_tv_lock = asyncio.Lock()

# P1.22: niente troncamenti silenziosi; avviso se i volumi superano le soglie attese
_TV_WARN = {"clients": 300, "connector_status": 500, "managed_agents": 3000, "device_poll_status": 30000,
            "managed_devices": 30000, "printer_status": 3000, "wan_client_diagnosis": 500,
            "wan_probe_results": 5000, "backup_status": 5000}


def _warn_big(name: str, rows: list) -> list:
    if len(rows) > _TV_WARN[name]:
        logger.warning("tv/dashboard: %s ha %d documenti (soglia %d) — dashboard piu' lenta", name, len(rows), _TV_WARN[name])
    return rows


@router.get("/dashboard")
async def tv_dashboard_data(_access: dict = Depends(require_tv_access)):
    """Aggregated data for TV display. Richiede chiave TV dello schermo o utente loggato (P0.5)."""
    if _tv_cache["data"] is not None and time.monotonic() - _tv_cache["at"] < _TV_TTL_S:
        return _tv_cache["data"]
    async with _tv_lock:
        if _tv_cache["data"] is not None and time.monotonic() - _tv_cache["at"] < _TV_TTL_S:
            return _tv_cache["data"]
        t0 = time.monotonic()
        try:
            data = await _compute_tv_dashboard()
        except Exception as e:  # noqa: BLE001
            logger.exception("tv/dashboard failed: %s", e)
            if _tv_cache["data"] is not None:
                return _tv_cache["data"]
            raise
        _tv_cache["data"] = data
        _tv_cache["at"] = time.monotonic()
        dt = time.monotonic() - t0
        if dt > 2:
            logger.warning("tv/dashboard lento: %.2fs", dt)
        return data


async def _compute_tv_dashboard():
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    tv_cfg = await get_tv_settings()
    five_min_ago = (now - timedelta(minutes=int(tv_cfg["connector_offline_min"]))).isoformat()

    # 1. All clients
    clients_raw = _warn_big("clients", await db.clients.find({}, {"_id": 0, "api_key": 0}).to_list(None))
    client_name_map = {c["id"]: c["name"] for c in clients_raw}

    # 2. All connector statuses (LEGACY connector_status + agent v4 managed_agents)
    connectors = _warn_big("connector_status", await db.connector_status.find({}, {"_id": 0}).to_list(None))
    connector_map = {c.get("client_id"): c for c in connectors}
    # v2026-06 FIX: gli agent v4 scrivono l'heartbeat in `managed_agents`, non in
    # `connector_status` (legacy). Senza questo, ogni cliente risultava "NO SONDA".
    # Una sonda è ONLINE se il cliente ha almeno un agent connesso o con heartbeat
    # recente (< 5 min) in managed_agents.
    online_sonda_clients = set()
    agent_version_by_client = {}
    agents_all = await db.managed_agents.find(
        {}, {"_id": 0, "client_id": 1, "connected": 1, "last_heartbeat_at": 1,
             "last_seen_at": 1, "agent_version": 1, "version": 1}).to_list(None)
    _warn_big("managed_agents", agents_all)
    for a in agents_all:
        acid = a.get("client_id")
        if not acid:
            continue
        hb = a.get("last_heartbeat_at") or ""
        ls = a.get("last_seen_at") or ""
        alive = bool(a.get("connected")) or (hb and hb > five_min_ago) or (ls and ls > five_min_ago)
        if alive:
            online_sonda_clients.add(acid)
            ver = a.get("agent_version") or a.get("version")
            if ver and acid not in agent_version_by_client:
                agent_version_by_client[acid] = ver

    # 3. All device poll statuses
    all_devices = _warn_big("device_poll_status", await db.device_poll_status.find({}, {"_id": 0}).to_list(None))
    # Fonte UNICA: stessa scelta del record di poll del motore alert (liveness_resolver).
    from liveness_resolver import dedup_poll_records
    all_devices = dedup_poll_records(all_devices)

    # 4. Managed devices (for names)
    managed = _warn_big("managed_devices", await db.managed_devices.find({}, {"_id": 0}).to_list(None))
    # Mappa poll per chiave (cid:ip) per risolvere sys_name/hostname nel nome.
    poll_by_key = {}
    for _d in all_devices:
        _k = (_d.get("client_id"), _d.get("device_ip") or _d.get("ip"))
        if _k[0] and _k[1]:
            poll_by_key[_k] = _d
    managed_by_key = {(m.get("client_id"), m.get("ip")): m for m in managed}
    managed_name_map = {}
    vital_map = {}
    for m in managed:
        managed_name_map[f"{m.get('client_id')}:{m.get('ip')}"] = m.get("name", m.get("ip", ""))
        if m.get("is_vital"):
            vital_map[f"{m.get('client_id')}:{m.get('ip')}"] = m.get("device_type") or "device"

    # Nome "migliore" unificato (sys_name SNMP > hostname > mDNS > nome > vendor+IP > IP)
    from display_name import best_display_name

    def _disp_name(cid, ip):
        md = managed_by_key.get((cid, ip), {})
        pd = poll_by_key.get((cid, ip), {})
        return best_display_name(md, pd, ip)

    # 5. Active alerts - enriched with device/client names
    # v2026-06 FIX: prima si prendevano solo i 50 alert PIÙ RECENTI (.to_list(50)) e i
    # contatori per-cliente erano calcolati su quel campione → con molti alert attivi i
    # critici più vecchi sparivano dalla TV e i numeri erano SBAGLIATI. Ora:
    #  - i CONTATORI (per-cliente + globali) arrivano da un'AGGREGAZIONE su TUTTI gli
    #    alert attivi (esatti, qualunque sia il volume);
    #  - la LISTA mostrata dà priorità a critical→high→medium così nessun allarme
    #    importante viene tagliato.
    severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}

    # Conteggi esatti per cliente/severità su TUTTI gli alert attivi
    counts_by_client: dict = {}
    try:
        import alert_counts  # BLOCCO 1d: funzione unica di conteggio
        counts_by_client = await alert_counts.counts_by_client(db)
    except Exception as _ae:
        logger.debug(f"alert count aggregation failed: {_ae}")

    # Lista da mostrare: prima tutti i critici, poi high, infine un po' di medium.
    # P1.22: i piu' recenti PER CLIENTE e severita' (prima: 300/500/200 globali → un cliente
    # rumoroso faceva sparire gli alert degli altri).
    _feed_groups = await db.alerts.aggregate([
        {"$match": {"status": "active", "severity": {"$in": ["critical", "high", "medium"]}}},
        {"$project": {"_id": 0, "id": 1, "severity": 1, "source_type": 1, "title": 1, "trap_type": 1, "value": 1,
                      "message": 1, "description": 1, "device_name": 1, "device_ip": 1, "source_ip": 1,
                      "device_id": 1, "client_id": 1, "created_at": 1}},
        {"$sort": {"created_at": -1}},
        {"$group": {"_id": {"c": "$client_id", "s": "$severity"}, "rows": {"$push": "$$ROOT"}}},
        {"$project": {"rows": {"$slice": ["$rows", int(tv_cfg["feed_per_client"])]}}},
    ], allowDiskUse=True).to_list(None)
    active_alerts_raw = [a for g in _feed_groups for a in g["rows"]]
    active_alerts_raw.sort(key=lambda a: str(a.get("created_at") or ""), reverse=True)
    active_alerts_raw.sort(key=lambda a: severity_order.get(a.get("severity", "low"), 4))

    # Build device_id -> info map for enrichment
    device_id_map = {}
    for m in managed:
        device_id_map[m.get("id", "")] = {"name": m.get("name", ""), "ip": m.get("ip", "")}

    enriched_alerts = []
    for a in active_alerts_raw:
        cid = a.get("client_id", "")
        dev_ip = a.get("device_ip", a.get("source_ip", ""))
        dev_name = a.get("device_name", "")
        # Resolve from device_id if name/ip missing
        did = a.get("device_id", "")
        if did and did in device_id_map:
            if not dev_name:
                dev_name = device_id_map[did]["name"]
            if not dev_ip:
                dev_ip = device_id_map[did]["ip"]
        if not dev_name:
            dev_name = managed_name_map.get(f"{cid}:{dev_ip}", dev_ip or "Sconosciuto")
        # Nome congruo col resto della TV: se il nome salvato nell'alert è una
        # categoria (es. "Hardware Manufacturer/Hewlett Packard") o generico,
        # usa il resolver unificato (sys_name > hostname > vendor+IP) così i
        # device senza hostname restano distinguibili tra loro.
        if dev_ip and ((cid, dev_ip) in managed_by_key or (cid, dev_ip) in poll_by_key):
            _resolved = _disp_name(cid, dev_ip)
            if _resolved and (_looks_generic_name(dev_name) or not dev_name):
                dev_name = _resolved
        elif dev_name and _looks_generic_name(dev_name) and dev_ip:
            dev_name = f"{dev_name.split('/')[-1].strip()} · {dev_ip}"
        enriched_alerts.append({
            "id": a.get("id", ""),
            "severity": a.get("severity", "low"),
            "source_type": a.get("source_type", ""),
            "title": a.get("title", a.get("trap_type", "")),
            "message": a.get("value", a.get("message", a.get("description", ""))),
            "device_name": dev_name,
            "device_ip": dev_ip,
            "client_name": client_name_map.get(cid, ""),
            "client_id": cid,
            "created_at": a.get("created_at", ""),
            "time_ago": _time_ago(a.get("created_at", "")),
        })

    # Feed "altri allarmi critici" (critical+high, esclusi i tipi ridondanti):
    # alimenta il pannello dedicato della TV + le righe nella card cliente + i
    # popup/suono. Raggruppato anche per cliente.
    tv_alert_feed = []
    _seen_feed: set = set()
    for a in enriched_alerts:
        if not _tv_alert_included(a["severity"], a["source_type"], a["title"], tv_cfg["feed_min_severity"]):
            continue
        # Dedup visivo: stesso cliente + titolo + device → una sola riga
        _t = a["title"].strip().lower()
        _fk = (a["client_id"], _t, a["device_ip"] or a["device_name"])
        _fn = (a["client_id"], _t, (a["device_name"] or "").strip().lower())
        if _fk in _seen_feed or _fn in _seen_feed:
            continue
        _seen_feed.add(_fk); _seen_feed.add(_fn)
        tv_alert_feed.append(a)
    alerts_by_client: dict = {}
    for a in tv_alert_feed:
        alerts_by_client.setdefault(a["client_id"], []).append(a)

    # 6. Printer status
    low_toner_printers = []
    all_printers = _warn_big("printer_status", await db.printer_status.find({}, {"_id": 0}).to_list(None))
    printers_online = sum(1 for p in all_printers if p.get("reachable"))
    printers_offline = len(all_printers) - printers_online
    for p in all_printers:
        for s in p.get("supplies", []):
            level = s.get("level_pct")
            if level is not None and 0 < level <= 15:
                low_toner_printers.append({
                    "printer_name": p.get("device_name", p.get("device_ip")),
                    "printer_ip": p.get("device_ip"),
                    "client_name": client_name_map.get(p.get("client_id"), ""),
                    "supply_name": s.get("name", "?"),
                    "level_pct": level,
                    "color_hex": s.get("color_hex", "#9e9e9e"),
                })

    # 7. Build per-client summary + collect ALL offline devices
    # FONTE UNICA DI LIVENESS: compute_status (evidence + debounce + cascade-stale +
    # blackout) — identica a scheda cliente (/api/devices) e dashboard (overview).
    from liveness_resolver import (build_evidence_maps, compute_status,
                                   build_clients_without_online_agent, build_blackout_clients)
    _ip_ev, _mac_ev = await build_evidence_maps(db, window_minutes=15)
    _off_clients = await build_clients_without_online_agent(db)
    _blackout = await build_blackout_clients(db, _off_clients)
    _managed_by_key = {(m.get("client_id"), m.get("ip")): m for m in managed}
    # UNIFICAZIONE come Overview: unione di poll (device_poll_status) + managed
    # (managed_devices). Cosi' i vitali GESTITI senza poll-record (es. Server iLO
    # via Redfish) non vengono piu' persi dalla TV. compute_status gestisce pd=None.
    unified_units = []
    _seen_keys = set()
    for _d in all_devices:
        _cid = _d.get("client_id"); _ip = _d.get("device_ip") or _d.get("ip")
        if not _cid or not _ip:
            continue
        _key = (_cid, _ip); _seen_keys.add(_key)
        unified_units.append({"client_id": _cid, "device_ip": _ip,
                              "md": _managed_by_key.get(_key, {}), "pd": _d})
    for _m in managed:
        _cid = _m.get("client_id"); _ip = _m.get("ip")
        if not _cid or not _ip:
            continue
        _key = (_cid, _ip)
        if _key in _seen_keys:
            continue
        _seen_keys.add(_key)
        unified_units.append({"client_id": _cid, "device_ip": _ip, "md": _m, "pd": None})

    from liveness_resolver import build_positive_evidence
    _pos_ev = await build_positive_evidence(db)
    _status_map = {}
    for _u in unified_units:
        try:
            _st, _ = compute_status(_u["pd"], _u["md"], _ip_ev, _mac_ev, _off_clients, _blackout)
        except Exception:
            _pd = _u["pd"] or {}
            _st = "online" if (_pd.get("ping_reachable") or _pd.get("reachable")) else "offline"
        # Stesse evidenze positive della scheda cliente (Datto online, Hyper-V Running)
        _st = _pos_ev.apply(_st, _u["md"] or {}, _u["device_ip"])
        _status_map[f"{_u['client_id']}:{_u['device_ip']}"] = _st

    def _ukey(u):
        return f"{u['client_id']}:{u['device_ip']}"

    def _u_online(u):
        return _status_map.get(_ukey(u)) == "online"

    def _u_offline(u):
        return _status_map.get(_ukey(u)) == "offline"

    # P1.22: i VITALI vengono dalla Panoramica (stesso calcolo, stessi numeri su tutte le pagine)
    from routes.overview import overview_data
    _ov = await overview_data()
    _ov_vitals = {c.get("id"): (c.get("detail") or {}).get("vital_list") or [] for c in _ov.get("clients", [])}

    client_summaries = []
    all_offline_devices = []
    total_online = 0
    total_offline = 0
    total_devices_count = 0

    for client in clients_raw:
        cid = client["id"]
        # UNIONE poll + managed (come Overview): include vitali gestiti senza poll.
        client_units = [u for u in unified_units if u["client_id"] == cid]
        client_devices = [u["pd"] for u in client_units if u["pd"] is not None]
        online = sum(1 for u in client_units if _u_online(u))
        offline = sum(1 for u in client_units if _u_offline(u))
        total_online += online
        total_offline += offline
        total_devices_count += len(client_units)

        # Contatori ESATTI dall'aggregazione (non dal campione mostrato)
        _cc = counts_by_client.get(cid, {"critical": 0, "high": 0, "medium": 0, "low": 0, "total": 0})
        client_alerts = [a for a in enriched_alerts if a.get("client_id") == cid]
        critical_count = _cc["critical"]
        high_count = _cc["high"]
        client_alert_total = _cc["total"]

        connector = connector_map.get(cid)
        connector_online = cid in online_sonda_clients  # v2026-06: fonte primaria managed_agents
        connector_version = agent_version_by_client.get(cid, "")
        last_heartbeat = ""
        if connector:
            last_seen = connector.get("last_seen", "")
            # fallback legacy: se non risulta online da managed_agents, prova connector_status
            if not connector_online and last_seen and last_seen > five_min_ago:
                connector_online = True
            if not connector_version:
                connector_version = connector.get("connector_version", "")
            last_heartbeat = _time_ago(last_seen) if last_seen else "mai"

        # Offline devices (status == "offline", non stale) — su UNIONE poll+managed.
        problem_devices = []
        _seen_names: set = set()
        for u in client_units:
            if _u_offline(u):
                dev_ip = u["device_ip"]
                dev_name = _disp_name(cid, dev_ip)
                _nk = (dev_name or dev_ip).strip().lower()
                if _nk in _seen_names:
                    continue
                _seen_names.add(_nk)
                _pd = u["pd"] or {}
                _md = u["md"] or {}
                last_seen_dev = (_pd.get("unreachable_since") or _pd.get("last_seen")
                                 or _pd.get("updated_at") or _md.get("last_seen_at")
                                 or _md.get("last_poll_at") or _md.get("updated_at") or "")
                offline_dev = {
                    "ip": dev_ip,
                    "name": dev_name,
                    "client_name": client["name"],
                    "client_id": cid,
                    "last_seen": last_seen_dev,
                    "down_since": _time_ago(last_seen_dev) or "mai visto online",
                    "vital": (f"{cid}:{dev_ip}" in vital_map) or bool(_md.get("is_vital")),
                    "device_type": vital_map.get(f"{cid}:{dev_ip}", _md.get("device_type", "")),
                }
                problem_devices.append(offline_dev)
                all_offline_devices.append(offline_dev)

        _pd_by_ip = {u["device_ip"]: (u["pd"] or {}, u["md"] or {}) for u in client_units}

        def _last_data(ip):
            _pd, _md = _pd_by_ip.get(ip, ({}, {}))
            return (_pd.get("unreachable_since") or _pd.get("last_ping_at") or _pd.get("last_poll")
                    or _pd.get("last_seen") or _md.get("last_seen_at") or "")
        _vl = _ov_vitals.get(cid, [])
        vital_down, vital_nodata = [], []
        for v in _vl:
            if v.get("status") in ("online", "off"):  # "off" = VM spenta intenzionalmente: non e' un problema
                continue
            _ip = v.get("ip", "")
            _last = _last_data(_ip)
            row = {"ip": _ip, "name": _disp_name(cid, _ip) if _ip else v.get("name"), "client_name": client["name"],
                   "client_id": cid, "vital": True, "device_type": v.get("type", ""), "status": v.get("status") or "unknown",
                   "last_seen": _last, "last_data": _last}
            if v.get("status") == "offline":
                vital_down.append({**row, "down_since": _time_ago(_last) or "mai visto online"})
            else:
                vital_nodata.append({**row, "since": _time_ago(_last) or "mai ricevuti dati"})

        # Online devices list for this client (solo status == "online")
        online_devices = []
        for u in client_units:
            if _u_online(u):
                dev_ip = u["device_ip"]
                online_devices.append({"ip": dev_ip, "name": _disp_name(cid, dev_ip)})

        health = round((online / max(online + offline, 1)) * 100)

        # Conteggio VITALI: dalla Panoramica (fonte unica)
        vital_total = len(_vl)
        vital_online = sum(1 for v in _vl if v.get("status") == "online")

        # Hardware Health Matrix (rollup worst-of across iLO servers of this client)
        ilo_docs = [d for d in client_devices
                    if d.get("device_class") == "hpe-ilo"
                    or d.get("monitor_type") == "redfish_direct"
                    or (d.get("redfish") or {}).get("server_model")]
        ilo_subs = [_compute_subsystems_for_device(d) for d in ilo_docs]
        hw_health = _rollup_subsystems(ilo_subs) if ilo_subs else None

        client_summaries.append({
            "id": cid,
            "name": client["name"],
            "total_devices": len(client_devices),
            "online": online,
            "offline": offline,
            "health_pct": health,
            "alert_count": client_alert_total,
            "critical_alerts": critical_count,
            "high_alerts": high_count,
            "connector_online": connector_online,
            "connector_version": connector_version,
            "last_heartbeat": last_heartbeat,
            "problem_devices": problem_devices[:8],
            "vital_down": vital_down[:12],
            "vital_down_count": len(vital_down),
            "vital_total": vital_total,
            "vital_online": vital_online,
            "vital_nodata": vital_nodata,
            "online_devices": online_devices[:20],
            "printer_count": sum(1 for p in all_printers if p.get("client_id") == cid),
            "hardware_health": hw_health,
            "ilo_server_count": len(ilo_docs),
            "alerts": alerts_by_client.get(cid, [])[:6],
            "alert_count_extra": len(alerts_by_client.get(cid, [])),
        })

    # 8. Open incidents (enriched)
    open_incidents_raw = await db.incidents.find(
        {"status": {"$in": ["open", "in_progress"]}}, {"_id": 0}
    ).sort("created_at", -1).to_list(10)
    open_incidents = []
    for inc in open_incidents_raw:
        open_incidents.append({
            "id": inc.get("id", ""),
            "title": inc.get("title", ""),
            "priority": inc.get("priority", "medium"),
            "status": inc.get("status", "open"),
            "client_name": client_name_map.get(inc.get("client_id"), ""),
            "created_at": inc.get("created_at", ""),
            "time_ago": _time_ago(inc.get("created_at", "")),
        })

    # 9. Connector status list
    connector_list = []
    for client in clients_raw:
        cid = client["id"]
        conn = connector_map.get(cid)
        if conn:
            last_seen = conn.get("last_seen", "")
            online = last_seen > five_min_ago if last_seen else False
            connector_list.append({
                "client_name": client["name"],
                "hostname": conn.get("hostname", ""),
                "version": conn.get("connector_version", ""),
                "online": online,
                "last_seen": _time_ago(last_seen) if last_seen else "mai",
                "ip": conn.get("local_ip", ""),
            })

    # 10. Recent events for ticker (last 10 alerts/events)
    recent_events = await db.alerts.find(
        {}, {"_id": 0}
    ).sort("created_at", -1).to_list(15)
    ticker_events = []
    for ev in recent_events:
        cid = ev.get("client_id", "")
        dev_ip = ev.get("device_ip", ev.get("source_ip", ""))
        dev_name = ev.get("device_name", managed_name_map.get(f"{cid}:{dev_ip}", dev_ip))
        ticker_events.append({
            "severity": ev.get("severity", "low"),
            "message": f"{dev_name} ({dev_ip}) - {ev.get('title', ev.get('trap_type', ''))} - {ev.get('value', ev.get('message', ''))}",
            "client_name": client_name_map.get(cid, ""),
            "time_ago": _time_ago(ev.get("created_at", "")),
        })

    # 11. WAN monitoring data (external probe results)
    wan_diagnoses = _warn_big("wan_client_diagnosis", await db.wan_client_diagnosis.find({}, {"_id": 0}).to_list(None))
    wan_diag_map = {d["client_id"]: d for d in wan_diagnoses}
    wan_results = _warn_big("wan_probe_results", await db.wan_probe_results.find({}, {"_id": 0}).to_list(None))
    # P1.26: come la Panoramica, solo target WAN esistenti e attivi (niente "SEDE OFFLINE" da target cancellati)
    _wan_on = {t["id"] async for t in db.wan_targets.find({"enabled": True}, {"_id": 0, "id": 1}) if t.get("id")}
    wan_results = [w for w in wan_results if w.get("target_id") in _wan_on]
    wan_by_client = {}
    for wr in wan_results:
        cid = wr.get("client_id", "")
        if cid not in wan_by_client:
            wan_by_client[cid] = []
        wan_by_client[cid].append({
            "label": wr.get("label", ""),
            "device_type": wr.get("device_type", ""),
            "public_ip": wr.get("public_ip", ""),
            "status": wr.get("status", "unknown"),
            "latency_ms": wr.get("ping", {}).get("latency_ms"),
            "packet_loss_pct": wr.get("ping", {}).get("packet_loss_pct"),
            "ports": wr.get("ports", []),
            "nebula_monitored": wr.get("nebula_monitored", False),
            "nebula_status": wr.get("nebula_status"),
            "checked_at": wr.get("checked_at", ""),
        })

    # Enrich client summaries with WAN data
    # Backup: fonde legacy + 365 Total Backup + VM Altaro (fonte unica, come
    # il desktop). Fix discrepanza mobile "Non monitorato" per clienti con solo
    # VM Backup mappato (es. Zitac → giambarinigroup.onmicrosoft.com).
    from backup_aggregation import build_backup_by_client
    backup_by_client = await build_backup_by_client(db)
    backup_docs = _warn_big("backup_status", await db.backup_status.find({}, {"_id": 0, "client_id": 1, "updated_at": 1}).to_list(None))
    backup_updated_map = {b.get("client_id"): b.get("updated_at", "") for b in backup_docs}
    for cs in client_summaries:
        cid = cs["id"]
        cs["wan_targets"] = wan_by_client.get(cid, [])
        diag = wan_diag_map.get(cid)
        cs["wan_diagnosis"] = diag.get("diagnosis", "not_configured") if diag else "not_configured"
        cs["wan_diagnosis_text"] = diag.get("diagnosis_text", "Non configurato") if diag else "Non configurato"
        agg = backup_by_client.get(cid)
        if agg and agg.get("total", 0) > 0:
            cs["backup"] = {
                "total": agg["total"],
                "ok": agg["ok"],
                "warning": agg["warning"] + agg["stale"],
                "failed": agg["error"],
                "missing": agg["missing"],
                "stale": agg["stale"],
                "source": agg.get("source"),
                "updated_ago": _time_ago(backup_updated_map.get(cid, "")),
            }
        else:
            cs["backup"] = None

    # Ultimo re-poll dei dispositivi VITALI: conferma a colpo d'occhio che il loop
    # forzato ogni 2 min e' vivo (senza riempire il monitor). Prendiamo il timestamp
    # PIU' RECENTE tra i poll-record dei vitali gestiti.
    vital_repoll_times = []
    for m in managed:
        if not m.get("is_vital"):
            continue
        pd = poll_by_key.get((m.get("client_id"), m.get("ip")))
        if pd:
            ts = (pd.get("last_poll") or pd.get("last_update")
                  or pd.get("last_seen") or pd.get("updated_at"))
            if ts:
                vital_repoll_times.append(ts)
    vital_last_repoll = max(vital_repoll_times) if vital_repoll_times else None

    # Eventi critici extra per i popup/banner TV: outage operatore + incidenti sicurezza.
    # SOLO eventi di OGGI (fuso Europe/Rome), niente storici (richiesta utente).
    _name_map = {cs["id"]: cs["name"] for cs in client_summaries}
    try:
        from zoneinfo import ZoneInfo
        _local_now = now.astimezone(ZoneInfo("Europe/Rome"))
        _today_start = _local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_iso = _today_start.astimezone(timezone.utc).isoformat()
    except Exception:
        today_start_iso = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    isp_rows = await db.alerts.find(
        {"status": "active", "source_type": "isp_outage_watch",
         "created_at": {"$gte": today_start_iso}},
        {"_id": 0, "id": 1, "title": 1, "affected_clients": 1},
    ).to_list(50)
    isp_outages = [{
        "id": a.get("id"),
        "title": (a.get("title") or "Guasto operatore").replace("OUTAGE OPERATORE", "").strip(),
        "clients": [c.get("name", "?") for c in (a.get("affected_clients") or [])][:10],
    } for a in isp_rows]
    sec_rows = await db.alerts.find(
        {"status": "active", "severity": {"$in": ["critical", "high"]},
         "created_at": {"$gte": today_start_iso},
         "source_type": {"$regex": "c2|ransom|security|situation|threat|malware|intrusion", "$options": "i"}},
        {"_id": 0, "id": 1, "title": 1, "client_id": 1, "client_name": 1, "source_type": 1, "severity": 1},
    ).sort("created_at", -1).to_list(50)
    security_incidents = [{
        "id": a.get("id"),
        "title": a.get("title") or "Incidente sicurezza",
        "severity": a.get("severity", "high"),
        "client_name": _name_map.get(a.get("client_id")) or a.get("client_name") or "—",
    } for a in sec_rows]

    # Nuovi dispositivi con MAC sconosciuto (rogue / NAC-lite) comparsi OGGI
    rogue_rows = await db.alerts.find(
        {"status": "active", "source_type": "rogue_device",
         "created_at": {"$gte": today_start_iso}},
        {"_id": 0, "id": 1, "raw_data": 1, "rogue_vendor": 1, "device_name": 1,
         "client_id": 1, "client_name": 1, "investigating": 1},
    ).sort("created_at", -1).to_list(50)
    new_devices = [{
        "id": a.get("id"),
        "mac": a.get("raw_data") or "?",
        "vendor": a.get("rogue_vendor") or "vendor sconosciuto",
        "name": a.get("device_name") or a.get("raw_data") or "?",
        "client_name": _name_map.get(a.get("client_id")) or a.get("client_name") or "—",
        "investigating": bool(a.get("investigating")),
    } for a in rogue_rows]

    _vt = sum(c["vital_total"] for c in client_summaries)
    return {
        "timestamp": now_iso,
        "tv_settings": {k: tv_cfg[k] for k in ("refresh_sec", "popup_sec", "stale_banner_sec")},
        "global_stats": {
            "vital_total": _vt,
            "vital_online": sum(c["vital_online"] for c in client_summaries),
            "vital_down": sum(c["vital_down_count"] for c in client_summaries),
            "vital_nodata": sum(len(c["vital_nodata"]) for c in client_summaries),
            "sites_offline": sum(1 for c in client_summaries
                                 if any(w.get("status") == "offline" for w in c.get("wan_targets") or [])),
            "clients_backup_ko": sum(1 for c in client_summaries if (c.get("backup") or {}).get("failed")),
            "total_clients": len(clients_raw),
            "total_devices": total_devices_count,
            "total_online": total_online,
            "total_offline": total_offline,
            "total_alerts": sum(v["total"] for v in counts_by_client.values()),
            "critical_alerts": sum(v["critical"] for v in counts_by_client.values()),
            "high_alerts": sum(v["high"] for v in counts_by_client.values()),
            "open_incidents": len(open_incidents),
            "total_printers": len(all_printers),
            "printers_online": printers_online,
            "printers_offline": printers_offline,
            "low_toner_count": len(low_toner_printers),
        },
        "clients": client_summaries,
        "offline_devices": all_offline_devices,
        "alerts": enriched_alerts[:20],
        "alert_feed": tv_alert_feed[:40],
        "incidents": open_incidents,
        "connectors": connector_list,
        "low_toner": low_toner_printers[:10],
        "ticker": ticker_events[:15],
        "isp_outages": isp_outages,
        "security_incidents": security_incidents,
        "new_devices": new_devices,
        "vital_repoll": {
            "last": vital_last_repoll,
            "time_ago": _time_ago(vital_last_repoll) if vital_last_repoll else "",
            "count": len(vital_repoll_times),
        },
    }



@router.get("/clients/{client_id}/hardware-health")
async def client_hardware_health(client_id: str, _access: dict = Depends(require_tv_access)):
    """Aggregate hardware Health Matrix for all iLO servers of a client.
    Returns {subsystems, ilo_server_count, per_device[]}. No auth (same as TV board)."""
    docs = await db.device_poll_status.find(
        {
            "client_id": client_id,
            "$or": [
                {"device_class": "hpe-ilo"},
                {"monitor_type": "redfish_direct"},
                {"redfish.server_model": {"$nin": [None, ""]}},
            ],
        },
        {"_id": 0}
    ).to_list(None)
    per_device = []
    all_subs = []
    for d in docs:
        subs = _compute_subsystems_for_device(d)
        per_device.append({
            "device_ip": d.get("device_ip"),
            "device_name": d.get("device_name") or d.get("device_ip"),
            "subsystems": subs,
        })
        all_subs.append(subs)
    return {
        "client_id": client_id,
        "ilo_server_count": len(docs),
        "subsystems": _rollup_subsystems(all_subs) if all_subs else None,
        "per_device": per_device,
    }
