"""Interfacce IP multiple per lo stesso MAC (switch con VLAN, NAS, firewall…) e protezione dell'IP principale.

Prima di spostare l'IP monitorato verso un nuovo IP visto con lo stesso MAC:
- se il VECCHIO IP risponde ancora → e' un apparato multi-interfaccia: il nuovo IP va in `secondary_ips`, nessun alert;
- se l'IP principale e' protetto (statico, switch/firewall/iLO/NAS, subnet di management) → interfaccia aggiuntiva
  + alert INFO "Nuova interfaccia rilevata" (conferma manuale dalla scheda dispositivo), nessuno spostamento;
- altrimenti si sposta solo dopo N controlli consecutivi (default 3, distanziati >= 5 min) col vecchio IP muto.
"""
from __future__ import annotations

import ipaddress
import re
import uuid
from datetime import datetime, timedelta, timezone

from database import db

INFRA_TYPES = {"switch", "firewall", "ilo", "nas", "router", "zyxel-usg", "gateway"}
NAS_OUIS = {"00:11:32", "90:09:d0", "24:5e:be", "00:08:9b"}  # Synology, QNAP
NEW_IFACE_TYPE = "new_interface"
DEFAULTS = {"move_confirm_checks": 3, "check_interval_min": 5, "alive_window_min": 15}


async def get_settings() -> dict:
    doc = await db.ip_follow_settings.find_one({"key": "global"}, {"_id": 0}) or {}
    return {k: doc.get(k, v) for k, v in DEFAULTS.items()}


def _subnet(ip: str) -> str | None:
    try:
        return str(ipaddress.ip_network(f"{ip}/24", strict=False))
    except ValueError:
        return None


def _recent(ts, minutes: int) -> bool:
    if not ts:
        return False
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - t <= timedelta(minutes=minutes)
    except ValueError:
        return False


async def old_ip_alive(client_id: str, ip: str, mac: str, window_min: int) -> tuple[bool, str]:
    """Il vecchio IP risponde ancora? (ping/poll recente o ARP/discovery recente con lo stesso MAC)."""
    st = await db.device_status_state.find_one({"client_id": client_id, "device_ip": ip}, {"_id": 0})
    if st and str(st.get("reachable")).lower() == "true" and _recent(st.get("last_seen_up_at"), window_min):
        return True, "risponde al ping"
    ps = await db.device_poll_status.find_one({"client_id": client_id, "device_ip": ip}, {"_id": 0})
    if ps and str(ps.get("reachable")).lower() == "true" and _recent(ps.get("last_poll_at") or ps.get("updated_at") or ps.get("last_seen"), window_min):
        return True, "risponde al monitoraggio (SNMP/porte)"
    async for ep in db.discovered_endpoints.find({"client_id": client_id, "ip": ip}, {"_id": 0, "mac": 1, "last_seen_at": 1}):
        if str(ep.get("mac") or "").lower().replace("-", ":") == mac and _recent(ep.get("last_seen_at"), window_min):
            return True, "visto in ARP con lo stesso MAC"
    return False, "non risponde"


async def _mgmt_subnet(client_id: str, ip: str) -> bool:
    """IP in subnet di management: configurata sul cliente oppure /24 che ospita >= 2 apparati infrastrutturali."""
    cl = await db.clients.find_one({"id": client_id}, {"_id": 0, "management_subnets": 1}) or {}
    for cidr in cl.get("management_subnets") or []:
        try:
            if ipaddress.ip_address(ip) in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    sn = _subnet(ip)
    if not sn:
        return False
    prefix = sn.rsplit(".", 1)[0] + "."
    n = await db.managed_devices.count_documents({"client_id": client_id, "device_type": {"$in": list(INFRA_TYPES)},
                                                 "ip": {"$regex": "^" + re.escape(prefix)}})
    return n >= 2


async def is_protected(md: dict, client_id: str, cur_ip: str, new_ip: str) -> tuple[bool, str]:
    if md.get("ip_static") or str(md.get("ip_mode") or "").lower() == "static":
        return True, "IP principale statico"
    if str(md.get("device_type") or "").lower() in INFRA_TYPES:
        return True, f"apparato {md.get('device_type')}: l'IP configurato resta il principale"
    mac = str(md.get("mac") or md.get("mac_address") or "").lower().replace("-", ":")
    if mac[:8] in NAS_OUIS:
        return True, "apparato NAS: l'IP configurato resta il principale"
    if await _mgmt_subnet(client_id, cur_ip) and not await _mgmt_subnet(client_id, new_ip):
        return True, "IP principale nella subnet di management"
    return False, ""


async def register_secondary(client_id: str, md: dict, ip: str, now: str, vlan=None, mode=None) -> bool:
    """Registra/aggiorna un'interfaccia aggiuntiva. Ritorna True se e' nuova."""
    if not vlan or not mode:
        ep = await db.discovered_endpoints.find_one({"client_id": client_id, "ip": ip}, {"_id": 0, "vlan_id": 1, "dhcp": 1})
        vlan = vlan or (ep or {}).get("vlan_id")
        if not mode and (ep or {}).get("dhcp") is not None:
            mode = "dhcp" if ep.get("dhcp") else "static"
    upd = {"secondary_ips.$.last_seen": now}
    if vlan:
        upd["secondary_ips.$.vlan"] = str(vlan)
    if mode:
        upd["secondary_ips.$.mode"] = mode
    r = await db.managed_devices.update_one({"id": md["id"], "secondary_ips.ip": ip}, {"$set": upd})
    if r.matched_count:
        return False
    await db.managed_devices.update_one({"id": md["id"]}, {"$push": {"secondary_ips": {
        "ip": ip, "subnet": _subnet(ip), "vlan": str(vlan) if vlan else None, "mode": mode,
        "first_seen": now, "last_seen": now}}})
    return True


async def _new_interface_alert(client_id: str, md: dict, mac: str, cur_ip: str, new_ip: str, reason: str, now: str, emit) -> None:
    if await db.alerts.find_one({"client_id": client_id, "source_type": NEW_IFACE_TYPE, "device_id": md["id"],
                                 "new_ip": new_ip, "status": {"$ne": "resolved"}}, {"_id": 1}):
        return
    name = md.get("name") or md.get("device_name") or cur_ip
    await emit({
        "id": str(uuid.uuid4()), "client_id": client_id, "device_ip": cur_ip, "device_name": name, "device_type": "network",
        "device_id": md["id"], "new_ip": new_ip, "severity": "info", "source_type": NEW_IFACE_TYPE,
        "title": f"Nuova interfaccia rilevata: {name} anche su {new_ip}",
        "message": f"Il MAC {mac.upper()} di {name} e' stato visto anche su {new_ip}. L'IP monitorato resta {cur_ip} ({reason}). "
                   f"Se lo spostamento e' voluto, confermalo dalla scheda dispositivo → Interfacce aggiuntive → Rendi principale.",
        "action": {"type": "promote_interface", "device_id": md["id"], "ip": new_ip},
        "status": "active", "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None, "created_at": now,
    })


async def decide_move(client_id: str, md: dict, mac: str, cur_ip: str, new_ip: str, now: str, emit) -> tuple[bool, str]:
    """True = spostamento consentito (con evidenza per il messaggio). False = trattenuto (interfaccia aggiuntiva/attesa)."""
    cfg = await get_settings()
    alive, ev = await old_ip_alive(client_id, cur_ip, mac, int(cfg["alive_window_min"]))
    if alive:
        await register_secondary(client_id, md, new_ip, now)
        await db.managed_devices.update_one({"id": md["id"]}, {"$unset": {"ip_move_pending": ""}})
        return False, ev
    prot, reason = await is_protected(md, client_id, cur_ip, new_ip)
    if prot:
        await register_secondary(client_id, md, new_ip, now)
        await db.managed_devices.update_one({"id": md["id"]}, {"$unset": {"ip_move_pending": ""}})
        await _new_interface_alert(client_id, md, mac, cur_ip, new_ip, reason, now, emit)
        return False, reason
    pend = md.get("ip_move_pending") or {}
    n_req = max(1, int(cfg["move_confirm_checks"]))
    if pend.get("new_ip") != new_ip:
        pend = {"new_ip": new_ip, "misses": 1, "first_at": now, "last_check_at": now}
    elif not _recent(pend.get("last_check_at"), int(cfg["check_interval_min"])) or int(cfg["check_interval_min"]) == 0:
        pend = {**pend, "misses": int(pend.get("misses", 0)) + 1, "last_check_at": now}
    if pend["misses"] >= n_req:
        await db.managed_devices.update_one({"id": md["id"]}, {"$unset": {"ip_move_pending": ""}})
        return True, f"il vecchio IP {cur_ip} non risponde da {pend['misses']} controlli consecutivi"
    await db.managed_devices.update_one({"id": md["id"]}, {"$set": {"ip_move_pending": pend}})
    return False, f"in verifica ({pend['misses']}/{n_req})"
