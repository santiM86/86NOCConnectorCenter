"""API Regole Alert Engine: regole su metrica, dipendenze padre → figli, gruppi MAC condiviso, storico MAC."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from alert_rules import METRICS, nic_groups, run_metric_rules
from database import db
from deps import get_current_user, require_admin
from mac_follow import norm_mac

router = APIRouter(prefix="/api", tags=["alert-rules"])


class MetricRuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    metric: Literal["packet_loss", "latency", "cpu", "ram", "disk", "temperature"]
    operator: Literal[">", "<"] = ">"
    threshold: float
    duration_min: int = Field(ge=0, le=1440, default=15)
    severity: Literal["low", "medium", "high", "critical"] = "high"
    scope: Literal["all", "client", "device"] = "all"
    client_id: Optional[str] = None
    device_ip: Optional[str] = None
    enabled: bool = True


class DependencyIn(BaseModel):
    client_id: str
    parent_ip: str
    child_ips: list[str] = Field(min_length=1)
    source: Literal["manual", "suggested"] = "manual"


class NicHostIn(BaseModel):
    mac: str
    host_ip: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_scope(r: MetricRuleIn) -> dict:
    if r.scope in ("client", "device") and not r.client_id:
        raise HTTPException(400, "Seleziona il cliente per questa regola")
    if r.scope == "device" and not r.device_ip:
        raise HTTPException(400, "Seleziona il dispositivo per questa regola")
    d = r.model_dump()
    if r.scope == "all":
        d["client_id"] = None
        d["device_ip"] = None
    elif r.scope == "client":
        d["device_ip"] = None
    return d


@router.get("/alert-rules/metrics")
async def list_metrics(current_user: dict = Depends(get_current_user)):
    return [{"key": k, "label": v} for k, v in METRICS.items()]


@router.get("/alert-rules")
async def list_rules(current_user: dict = Depends(get_current_user)):
    return await db.alert_metric_rules.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)


@router.post("/alert-rules")
async def create_rule(body: MetricRuleIn, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    doc = {"id": str(uuid.uuid4()), **_validate_scope(body), "created_at": _now(), "created_by": current_user.get("email")}
    await db.alert_metric_rules.insert_one(dict(doc))
    return doc


@router.put("/alert-rules/{rule_id}")
async def update_rule(rule_id: str, body: MetricRuleIn, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    res = await db.alert_metric_rules.update_one({"id": rule_id}, {"$set": {**_validate_scope(body), "updated_at": _now()}})
    if not res.matched_count:
        raise HTTPException(404, "Regola non trovata")
    await db.metric_rule_state.delete_many({"rule_id": rule_id})
    return await db.alert_metric_rules.find_one({"id": rule_id}, {"_id": 0})


@router.delete("/alert-rules/{rule_id}")
async def delete_rule(rule_id: str, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    await db.alert_metric_rules.delete_one({"id": rule_id})
    await db.metric_rule_state.delete_many({"rule_id": rule_id})
    return {"ok": True}


@router.post("/alert-rules/run")
async def run_rules_now(current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    return {"ok": True, "emitted": await run_metric_rules()}


@router.get("/alert-dependencies")
async def list_dependencies(client_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    q = {"client_id": client_id} if client_id else {}
    return await db.alert_dependencies.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)


@router.post("/alert-dependencies")
async def create_dependency(body: DependencyIn, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    kids = sorted({c.strip() for c in body.child_ips if c.strip() and c.strip() != body.parent_ip})
    if not kids:
        raise HTTPException(400, "Seleziona almeno un figlio diverso dal padre")
    existing = await db.alert_dependencies.find_one({"client_id": body.client_id, "parent_ip": body.parent_ip}, {"_id": 0})
    if existing:
        merged = sorted(set(existing.get("child_ips") or []) | set(kids))
        await db.alert_dependencies.update_one({"id": existing["id"]}, {"$set": {"child_ips": merged, "updated_at": _now()}})
        return {**existing, "child_ips": merged}
    doc = {"id": str(uuid.uuid4()), "client_id": body.client_id, "parent_ip": body.parent_ip, "child_ips": kids,
           "source": body.source, "created_at": _now(), "created_by": current_user.get("email")}
    await db.alert_dependencies.insert_one(dict(doc))
    return doc


@router.delete("/alert-dependencies/{dep_id}")
async def delete_dependency(dep_id: str, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    await db.alert_dependencies.delete_one({"id": dep_id})
    return {"ok": True}


@router.get("/alert-dependencies/suggestions")
async def dependency_suggestions(client_id: str, current_user: dict = Depends(get_current_user)):
    """Proposte 'host → sue VM' dai gruppi MAC condiviso non ancora coperti da una dipendenza."""
    deps = await db.alert_dependencies.find({"client_id": client_id}, {"_id": 0}).to_list(1000)
    covered = {(d["parent_ip"], c) for d in deps for c in d.get("child_ips") or []}
    out = []
    for g in await nic_groups(client_id):
        missing = [c for c in g["child_ips"] if (g["host_ip"], c) not in covered]
        if missing:
            out.append({**g, "child_ips": missing})
    return out


@router.get("/clients/{client_id}/nic-groups")
async def get_nic_groups(client_id: str, current_user: dict = Depends(get_current_user)):
    return await nic_groups(client_id)


@router.post("/clients/{client_id}/nic-groups/host")
async def set_nic_host(client_id: str, body: NicHostIn, current_user: dict = Depends(get_current_user)):
    mac = norm_mac(body.mac)
    groups = {g["mac"]: g for g in await nic_groups(client_id)}
    g = groups.get(mac)
    if not g or body.host_ip not in {m["ip"] for m in g["members"]}:
        raise HTTPException(400, "Il server host deve essere uno dei dispositivi che condividono questo MAC")
    await db.nic_hosts.update_one({"client_id": client_id, "mac": mac},
                                  {"$set": {"host_ip": body.host_ip, "set_by": current_user.get("email"), "set_at": _now()}}, upsert=True)
    return {"ok": True, "mac": mac, "host_ip": body.host_ip}


@router.get("/devices/by-ip/{device_ip}/nic-ports")
async def nic_ports(device_ip: str, client_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    return await nic_ports_data(device_ip, client_id)


async def nic_ports_data(device_ip: str, client_id: Optional[str] = None) -> dict:
    """Porte di rete (MAC) dell'apparato su questo IP + quella che risponde ora."""
    from routes.user_search import _locate
    from mac_follow import is_sibling_nic as _sibling
    q = {"$or": [{"ip": device_ip}, {"ip_address": device_ip}]}
    if client_id:
        q["client_id"] = client_id
    md = await db.managed_devices.find_one(q, {"_id": 0, "client_id": 1, "mac": 1, "mac_address": 1, "nic_macs": 1,
                                               "nic_seen": 1, "nic_active_mac": 1, "mac_history": 1})
    if not md:
        md = {"client_id": client_id}
    cur = norm_mac(md.get("mac") or md.get("mac_address"))
    ep_seen: dict = {}
    if md.get("client_id"):
        async for ep in db.discovered_endpoints.find({"client_id": md["client_id"], "ip": device_ip, "mac": {"$nin": [None, ""]}},
                                                     {"_id": 0, "mac": 1, "last_seen_at": 1}):
            m = norm_mac(ep.get("mac"))
            if m and (ep.get("last_seen_at") or "") > ep_seen.get(m, ""):
                ep_seen[m] = ep.get("last_seen_at") or ""
        arp = await db.arp_cache.find_one({"client_id": md["client_id"], "ip": device_ip, "mac": {"$nin": [None, ""]}},
                                          {"_id": 0, "mac": 1, "last_seen": 1}, sort=[("last_seen", -1)])
        am = norm_mac((arp or {}).get("mac"))
        if am and str(arp.get("last_seen") or "") > ep_seen.get(am, ""):
            ep_seen[am] = str(arp.get("last_seen") or "")
    hist = {norm_mac(h.get(k)) for h in (md.get("mac_history") or []) for k in ("from", "to")}
    macs = sorted(({norm_mac(m) for m in (md.get("nic_macs") or [])} | set(ep_seen)
                   | {m for m in hist if cur and (m == cur or _sibling(m, cur))} | ({cur} if cur else set())) - {""})
    seen = {**ep_seen, **(md.get("nic_seen") or {})}
    active = norm_mac(md.get("nic_active_mac")) or (max(seen, key=lambda k: seen[k] or "") if seen else None)
    ports = []
    for m in macs:
        loc = await _locate(md["client_id"], {m}, set())
        ports.append({"mac": m, "active": m == active, "last_seen": seen.get(m) or (loc or {}).get("seen_at"),
                      "switch_ip": (loc or {}).get("switch_ip"), "switch_name": (loc or {}).get("switch_name"),
                      "port": (loc or {}).get("port"), "port_name": (loc or {}).get("port_name")})
    return {"ports": ports, "active_mac": active}


@router.get("/devices/by-ip/{device_ip}/mac-history")
async def mac_history(device_ip: str, client_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    q = {"$or": [{"ip": device_ip}, {"ip_address": device_ip}]}
    if client_id:
        q["client_id"] = client_id
    md = await db.managed_devices.find_one(q, {"_id": 0, "mac": 1, "mac_address": 1, "mac_history": 1, "mac_previous": 1,
                                               "mac_changed_at": 1, "mac_change_pending": 1})
    if not md:
        return {"current_mac": None, "history": [], "pending": None}
    hist = sorted(md.get("mac_history") or [], key=lambda h: h.get("at") or "", reverse=True)
    return {"current_mac": norm_mac(md.get("mac") or md.get("mac_address")) or None, "history": hist,
            "pending": md.get("mac_change_pending")}


class IcmpFilteredIn(BaseModel):
    value: bool
    client_id: Optional[str] = None


@router.put("/devices/by-ip/{device_ip}/icmp-filtered")
async def set_icmp_filtered(device_ip: str, body: IcmpFilteredIn, current_user: dict = Depends(get_current_user)):
    """Opzione "ICMP sempre filtrato": il ping fallito non conta come segnale negativo."""
    if current_user.get("role") not in ("admin", "operator"):
        raise HTTPException(403, "Riservato ad amministratori e operatori")
    q = {"$or": [{"ip": device_ip}, {"ip_address": device_ip}]}
    if body.client_id:
        q["client_id"] = body.client_id
    r = await db.managed_devices.update_many(q, {"$set": {"icmp_always_filtered": body.value,
                                                         "icmp_always_filtered_by": current_user.get("email"),
                                                         "icmp_always_filtered_at": datetime.now(timezone.utc).isoformat()}})
    if not r.matched_count:
        raise HTTPException(404, "Dispositivo non trovato")
    return {"ok": True, "icmp_always_filtered": body.value}


@router.get("/devices/by-ip/{device_ip}/icmp-filtered")
async def get_icmp_filtered(device_ip: str, client_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    q = {"$or": [{"ip": device_ip}, {"ip_address": device_ip}]}
    if client_id:
        q["client_id"] = client_id
    md = await db.managed_devices.find_one(q, {"_id": 0, "icmp_always_filtered": 1})
    return {"icmp_always_filtered": bool((md or {}).get("icmp_always_filtered")), "found": md is not None}


# ---- P0.2 Garanzia consegna alert: prova allarme + controllo del controllore ----

@router.post("/admin/alert-guard/chain-test")
async def run_alert_chain_test(current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    from alert_chain_test import run_chain_test
    return await run_chain_test(db, trigger=f"manual:{current_user.get('email')}")


@router.get("/admin/alert-guard/status")
async def alert_guard_status(current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    import engine_heartbeat
    from alert_chain_test import history
    return {"heartbeat": await engine_heartbeat.status(db), "chain_tests": await history(db)}
