"""Interfacce IP aggiuntive, conferma manuale spostamento IP, impostazioni follow e riparazione spostamenti errati."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from database import db
from deps import get_current_user, require_admin
from ip_interfaces import DEFAULTS, INFRA_TYPES, _mgmt_subnet, get_settings, register_secondary
from mac_follow import move_primary, norm_mac

router = APIRouter(prefix="/api", tags=["ip-interfaces"])

REKEY = [
    ("devices", "ip_address"), ("device_credentials", "device_ip"), ("device_poll_status", "device_ip"),
    ("device_status_state", "device_ip"), ("ilo_status", "device_ip"), ("switch_ports", "local_ip"),
    ("port_memory", "local_ip"), ("mac_connections", "from_ip"), ("mac_connections", "to_ip"),
]
STATE_COLLS = {"device_poll_status", "device_status_state", "ilo_status"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mac_variants(mac: str) -> list[str]:
    m = norm_mac(mac)
    return [m, m.upper(), m.replace(":", "-"), m.upper().replace(":", "-")] if m else []


@router.get("/devices/by-ip/{device_ip}/interfaces")
async def device_interfaces(device_ip: str, client_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    q = {"$or": [{"ip": device_ip}, {"ip_address": device_ip}]}
    if client_id:
        q["client_id"] = client_id
    md = await db.managed_devices.find_one(q, {"_id": 0, "id": 1, "ip": 1, "secondary_ips": 1, "ip_static": 1, "ip_mode": 1,
                                               "device_type": 1, "ip_move_pending": 1})
    if not md:
        return {"device_id": None, "primary_ip": device_ip, "secondary_ips": []}
    return {"device_id": md["id"], "primary_ip": md.get("ip"), "primary_static": bool(md.get("ip_static")) or md.get("ip_mode") == "static",
            "secondary_ips": sorted(md.get("secondary_ips") or [], key=lambda s: s.get("last_seen") or "", reverse=True),
            "move_pending": md.get("ip_move_pending")}


class PromoteIn(BaseModel):
    ip: str = Field(min_length=7, max_length=45)


@router.post("/devices/{device_id}/promote-interface")
async def promote_interface(device_id: str, body: PromoteIn, current_user: dict = Depends(get_current_user)):
    """Conferma manuale: l'interfaccia aggiuntiva diventa l'IP principale (il vecchio resta come interfaccia aggiuntiva)."""
    if current_user.get("role") not in ("admin", "operator"):
        raise HTTPException(403, "Riservato ad amministratori e operatori")
    md = await db.managed_devices.find_one({"id": device_id}, {"_id": 0})
    if not md:
        raise HTTPException(404, "Dispositivo non trovato")
    if body.ip not in {s.get("ip") for s in md.get("secondary_ips") or []}:
        raise HTTPException(400, "IP non presente tra le interfacce aggiuntive")
    if await db.managed_devices.find_one({"client_id": md["client_id"], "id": {"$ne": device_id},
                                         "$or": [{"ip": body.ip}, {"ip_address": body.ip}]}, {"_id": 1}):
        raise HTTPException(409, "IP gia' usato da un altro dispositivo gestito")
    mac = norm_mac(md.get("mac") or md.get("mac_address"))
    ch = await move_primary(md["client_id"], md, mac, md.get("ip") or md.get("ip_address"), body.ip, _now(), "manual")
    return {"ok": True, "change": ch}


class SettingsIn(BaseModel):
    move_confirm_checks: int = Field(ge=1, le=20)
    check_interval_min: int = Field(ge=0, le=120)
    alive_window_min: int = Field(ge=1, le=240)


@router.get("/settings/ip-follow")
async def get_ip_follow_settings(current_user: dict = Depends(get_current_user)):
    return {**await get_settings(), "defaults": DEFAULTS}


@router.put("/settings/ip-follow")
async def put_ip_follow_settings(body: SettingsIn, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    await db.ip_follow_settings.update_one({"key": "global"}, {"$set": {**body.model_dump(), "key": "global"}}, upsert=True)
    return await get_settings()


class RepairIn(BaseModel):
    mac: str
    primary_ip: str
    client_id: Optional[str] = None
    client_name: Optional[str] = None
    secondary_ip: Optional[str] = None
    secondary_vlan: Optional[str] = None
    secondary_mode: Optional[Literal["dhcp", "static"]] = None
    dry_run: bool = True


@router.post("/admin/ip-repair")
async def ip_repair(body: RepairIn, current_user: dict = Depends(get_current_user)):
    """Riporta l'IP principale di un device spostato per errato (dry_run=True: mostra solo il piano)."""
    require_admin(current_user)
    q: dict = {"$or": [{"mac": {"$in": _mac_variants(body.mac)}}, {"mac_address": {"$in": _mac_variants(body.mac)}}]}
    if body.client_id:
        q["client_id"] = body.client_id
    elif body.client_name:
        ids = [c["id"] async for c in db.clients.find({"name": {"$regex": re.escape(body.client_name), "$options": "i"}}, {"_id": 0, "id": 1})]
        q["client_id"] = {"$in": ids}
    mds = await db.managed_devices.find(q, {"_id": 0}).to_list(10)
    if not mds:
        raise HTTPException(404, "Nessun dispositivo con questo MAC")
    if len(mds) > 1:
        raise HTTPException(409, f"MAC presente su {len(mds)} dispositivi: specifica client_id")
    md = mds[0]
    cid, cur = md["client_id"], md.get("ip") or md.get("ip_address")
    client = await db.clients.find_one({"id": cid}, {"_id": 0, "name": 1}) or {}
    plan = []
    for coll, field in REKEY:
        n_src = await db[coll].count_documents({"client_id": cid, field: cur}) if cur and cur != body.primary_ip else 0
        n_dst = await db[coll].count_documents({"client_id": cid, field: body.primary_ip})
        action = "nessuna" if not n_src else ("sposta" if not n_dst else
                                               ("tieni quello su IP corretto, elimina stato su IP errato" if coll in STATE_COLLS else "sposta (coesistono)"))
        plan.append({"collection": f"{coll}.{field}", "on_wrong_ip": n_src, "on_correct_ip": n_dst, "action": action})
    other = await db.managed_devices.find_one({"client_id": cid, "id": {"$ne": md["id"]},
                                               "$or": [{"ip": body.primary_ip}, {"ip_address": body.primary_ip}]}, {"_id": 0, "name": 1})
    false_alerts = await db.alerts.count_documents({"client_id": cid, "source_type": "mac_follow_ip_update", "device_ip": cur,
                                                    "status": {"$ne": "resolved"}})
    result = {
        "dry_run": body.dry_run, "client": client.get("name"), "client_id": cid, "device_id": md["id"],
        "device_name": md.get("name"), "mac": norm_mac(md.get("mac") or md.get("mac_address")).upper(),
        "current_primary_ip": cur, "new_primary_ip": body.primary_ip,
        "secondary_to_register": {"ip": body.secondary_ip, "vlan": body.secondary_vlan, "mode": body.secondary_mode} if body.secondary_ip else None,
        "primary_marked_static": True, "rekey_plan": plan, "false_alerts_to_close": false_alerts,
        "conflict_other_device": other.get("name") if other else None,
    }
    if body.dry_run or other:
        return result
    now = _now()
    if cur and cur != body.primary_ip:
        for coll, field in REKEY:
            if coll in STATE_COLLS and await db[coll].count_documents({"client_id": cid, field: body.primary_ip}):
                await db[coll].delete_many({"client_id": cid, field: cur})
            else:
                await db[coll].update_many({"client_id": cid, field: cur}, {"$set": {field: body.primary_ip}})
    hist_push = {"$push": {"ip_history": {"$each": [{"from": cur, "to": body.primary_ip, "at": now, "source": "manual_repair",
                                                     "by": current_user.get("email")}], "$slice": -20}}} if cur != body.primary_ip else {}
    await db.managed_devices.update_one({"id": md["id"]}, {
        "$set": {"ip": body.primary_ip, "ip_address": body.primary_ip, "ip_static": True, "ip_mode": "static", "ip_changed_at": now},
        "$unset": {"ip_move_pending": ""}, **hist_push})
    await db.managed_devices.update_one({"id": md["id"]}, {"$pull": {"secondary_ips": {"ip": body.primary_ip}}})
    if body.secondary_ip:
        await register_secondary(cid, md, body.secondary_ip, now, vlan=body.secondary_vlan, mode=body.secondary_mode)
    await db.alerts.update_many({"client_id": cid, "source_type": "mac_follow_ip_update", "device_ip": cur, "status": {"$ne": "resolved"}},
                                {"$set": {"status": "resolved", "resolved_at": now,
                                          "resolution_note": f"Falso cambio IP: ripristinato {body.primary_ip} (apparato multi-interfaccia)"}})
    try:
        from routes.agent_ws import push_config_to_client
        await push_config_to_client(cid)
    except Exception:  # noqa: BLE001
        pass
    return {**result, "applied": True}


@router.get("/admin/ip-repair/auto-moves")
async def auto_moves(days: int = 30, current_user: dict = Depends(get_current_user)):
    """Dispositivi spostati in automatico dal follow MAC negli ultimi N giorni (solo elenco, nessuna correzione)."""
    require_admin(current_user)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    names = {c["id"]: c.get("name") async for c in db.clients.find({}, {"_id": 0, "id": 1, "name": 1})}
    out = []
    async for md in db.managed_devices.find({"ip_history": {"$elemMatch": {"at": {"$gte": since}}}},
                                            {"_id": 0, "id": 1, "client_id": 1, "name": 1, "device_type": 1, "ip": 1, "mac": 1,
                                             "mac_address": 1, "ip_history": 1, "is_vital": 1}):
        mac = norm_mac(md.get("mac") or md.get("mac_address"))
        for h in md.get("ip_history") or []:
            if (h.get("at") or "") < since or not h.get("from") or h.get("source") in ("manual", "manual_repair"):
                continue
            seen_after = await db.discovered_endpoints.find_one(
                {"client_id": md["client_id"], "ip": h["from"], "mac": {"$in": _mac_variants(mac)}, "last_seen_at": {"$gt": h["at"]}},
                {"_id": 0, "last_seen_at": 1})
            flags = []
            if str(md.get("device_type") or "").lower() in INFRA_TYPES:
                flags.append(f"apparato {md.get('device_type')}")
            if seen_after:
                flags.append("vecchio IP ancora attivo dopo lo spostamento")
            if h["from"].rsplit(".", 1)[0] != h["to"].rsplit(".", 1)[0]:
                flags.append("subnet diversa")
            if await _mgmt_subnet(md["client_id"], h["from"]):
                flags.append("vecchio IP in subnet di management")
            out.append({"client": names.get(md["client_id"]), "client_id": md["client_id"], "device_id": md["id"],
                        "device_name": md.get("name"), "device_type": md.get("device_type"), "mac": mac.upper(),
                        "from_ip": h["from"], "to_ip": h["to"], "at": h["at"], "source": h.get("source"),
                        "current_ip": md.get("ip"), "is_vital": bool(md.get("is_vital")), "suspect_flags": flags,
                        "suspect": bool(flags)})
    out.sort(key=lambda r: (not r["suspect"], r["at"]), reverse=False)
    return {"days": days, "count": len(out), "suspect_count": sum(r["suspect"] for r in out), "items": out}

