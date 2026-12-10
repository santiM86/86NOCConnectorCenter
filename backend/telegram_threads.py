"""BLOCCO T: ciclo di vita degli alert su Telegram nello stesso filo.
Scheda con pulsanti, raggruppamento per cliente (2 min), risolto/escalation in risposta,
modifica del messaggio originale con lo stato, silenzia dispositivo 1h."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import telegram_cards as tc
import telegram_notifier as tn

logger = logging.getLogger("telegram_threads")
GROUP_WINDOW_MIN = 2
GROUP_MAX_ITEMS = 25
_ITEM_KEYS = ("id", "severity", "source_type", "title", "device_name", "device_ip", "device_type",
              "created_at", "client_name", "root_cause", "confidence")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def bot_config(db) -> Dict[str, Any]:
    return await db.telegram_bot_config.find_one({"_id": "global"}, {"_id": 0}) or {}


async def base_url(db) -> str:
    return str((await bot_config(db)).get("public_url") or "").rstrip("/")


def _snap(a: Dict[str, Any], state: str = "active") -> Dict[str, Any]:
    out = {k: a.get(k) for k in _ITEM_KEYS if a.get(k) not in (None, "")}
    out["state"] = state
    return out


async def device_for(db, a: Dict[str, Any]) -> Dict[str, Any]:
    ip = a.get("device_ip")
    if not a.get("client_id") or not ip:
        return {}
    return await db.managed_devices.find_one(
        {"client_id": a["client_id"], "ip": ip},
        {"_id": 0, "device_type": 1, "ip": 1, "site_name": 1, "site": 1}) or {}


async def ctx_for(db, a: Dict[str, Any]) -> Dict[str, Any]:
    if not a.get("client_id") or tc.family(a.get("source_type")) != "down":
        return {}
    since = (_now() - timedelta(minutes=10)).isoformat()
    n = await db.alerts.count_documents({
        "client_id": a["client_id"], "status": "active", "id": {"$ne": a.get("id")},
        "created_at": {"$gte": since}, "source_type": {"$regex": "^corr_|offline|down"}})
    return {"client_down_recent": n}


def mute_key(client_id: Any, a: Dict[str, Any]) -> str:
    return f"{client_id or ''}|{a.get('device_ip') or a.get('device_name') or ''}".lower()


async def is_muted(db, a: Dict[str, Any]) -> bool:
    key = mute_key(a.get("client_id"), a)
    if key.endswith("|"):
        return False
    return bool(await db.telegram_mutes.find_one({"key": key, "until": {"$gt": _now().isoformat()}}, {"_id": 1}))


def render(m: Dict[str, Any], base: str) -> tuple:
    items = m.get("items") or []
    resolved = bool(items) and all(i.get("state") == "resolved" for i in items)
    if m.get("group"):
        text = tc.fmt_group(m.get("client_name") or "", items, base, m.get("client_id") or "", m["id"])
        ref, path = f"g:{m['id']}", f"/client/{m.get('client_id')}" if m.get("client_id") else ""
    else:
        text = m.get("base_text") or ""
        aid = (items[0] if items else {}).get("id", "")
        ref, path = f"a:{aid}", f"/alerts/{aid}"
    status = m.get("status_lines") or []
    if status:
        text = f"{text}\n" + "\n".join(status[-6:])
    return tc.cap(text), tc.keyboard(ref, base, path, resolved=resolved)


async def refresh(db, m: Dict[str, Any]) -> bool:
    text, kb = render(m, await base_url(db))
    return await tn.edit_telegram_message(db, m["chat_id"], m["message_id"], text, kb)


async def _record(db, res: Any, chat_id: str, items: List[Dict[str, Any]], client_id: str,
                  client_name: str, group: bool, base_text: str = "") -> Optional[Dict[str, Any]]:
    if not isinstance(res, dict) or not res.get("success") or not res.get("message_id"):
        return None
    doc = {"id": str(uuid.uuid4()), "chat_id": str(res.get("chat_id") or chat_id), "message_id": int(res["message_id"]),
           "alert_ids": [i.get("id") for i in items if i.get("id")], "kind": "alert", "group": group,
           "items": items, "client_id": client_id or "", "client_name": client_name or "",
           "base_text": base_text, "status_lines": [], "sent_at": _now().isoformat(), "deleted": False}
    await db.telegram_messages.insert_one(dict(doc))
    return doc


async def find_thread(db, alert_id: str) -> Optional[Dict[str, Any]]:
    if not alert_id:
        return None
    return await db.telegram_messages.find_one(
        {"alert_ids": alert_id, "kind": "alert", "deleted": False}, {"_id": 0}, sort=[("sent_at", -1)])


async def _try_merge(db, a: Dict[str, Any], chat_id: str) -> Optional[Dict[str, Any]]:
    """Alert dello stesso cliente entro 2 min dal messaggio precedente → un'unica scheda di gruppo."""
    if not a.get("client_id") or not chat_id:
        return None
    since = (_now() - timedelta(minutes=GROUP_WINDOW_MIN)).isoformat()
    m = await db.telegram_messages.find_one(
        {"client_id": a["client_id"], "chat_id": str(chat_id), "kind": "alert", "deleted": False,
         "sent_at": {"$gte": since}, f"items.{GROUP_MAX_ITEMS - 1}": {"$exists": False}},
        {"_id": 0}, sort=[("sent_at", -1)])
    if not m or a.get("id") in (m.get("alert_ids") or []):
        return None
    m["items"] = (m.get("items") or []) + [_snap(a)]
    m["alert_ids"] = (m.get("alert_ids") or []) + [a.get("id")]
    m["group"] = True
    if not await refresh(db, m):
        return None
    await db.telegram_messages.update_one({"id": m["id"]}, {"$set": {
        "items": m["items"], "alert_ids": m["alert_ids"], "group": True}})
    return m


async def send_alert(db, cfg: Dict[str, Any], a: Dict[str, Any], client_name: Optional[str]) -> Any:
    """Invio di un alert: silenziato → niente; stesso cliente entro 2 min → unito al gruppo; altrimenti scheda."""
    a = {**a, "client_name": a.get("client_name") or client_name}
    if await is_muted(db, a):
        return {"success": False, "error": "muted"}
    chat_id = tn.route_chat(cfg, a.get("severity"))
    token = cfg.get("telegram_bot_token") or None
    merged = await _try_merge(db, a, chat_id)
    if merged:
        return {"success": True, "merged": True, "message_id": merged["message_id"], "chat_id": merged["chat_id"]}
    base = await base_url(db)
    device, ctx = await device_for(db, a), await ctx_for(db, a)
    text = tc.fmt_card(a, device, ctx, base)
    aid = a.get("id") or ""
    res = await tn.send_alert_telegram(
        db, title=a.get("title", "Alert"), message=a.get("message", ""), severity=a.get("severity", "high"),
        chat_id=chat_id, token=token, client_name=a.get("client_name"),
        device_name=a.get("device_name") or a.get("device_ip"), text=text,
        reply_markup=tc.keyboard(f"a:{aid}", base, f"/alerts/{aid}") if aid else None)
    await _record(db, res, chat_id, [_snap({**a, "device_type": a.get("device_type") or device.get("device_type")})],
                  a.get("client_id"), a.get("client_name"), False, text)
    return res


async def send_group(db, cfg: Dict[str, Any], alerts: List[Dict[str, Any]], client_id: str, client_name: str) -> Any:
    alerts = [a for a in alerts if not await is_muted(db, {**a, "client_id": client_id})]
    if not alerts:
        return {"success": False, "error": "muted"}
    if len(alerts) == 1:
        return await send_alert(db, cfg, alerts[0], client_name)
    items = sorted((_snap(a) for a in alerts), key=tc.item_sort_key)
    chat_id = tn.route_chat(cfg, items[0].get("severity"))
    tmp = {"id": str(uuid.uuid4()), "group": True, "items": items, "client_id": client_id, "client_name": client_name}
    text, kb = render(tmp, await base_url(db))
    res = await tn.send_telegram_text(db, text, chat_id=chat_id, token=cfg.get("telegram_bot_token") or None, reply_markup=kb)
    doc = await _record(db, res, chat_id, items, client_id, client_name, True)
    if doc:  # il riferimento dei pulsanti usa l'id del record
        await refresh(db, doc)
    return res


async def _set_state(db, m: Dict[str, Any], ids: List[str], state: str, line: Optional[str]) -> None:
    for it in m.get("items") or []:
        if it.get("id") in ids and (it.get("state") != "resolved" or state == "resolved"):
            it["state"] = state
    if line:
        m["status_lines"] = (m.get("status_lines") or []) + [line]
    await db.telegram_messages.update_one({"id": m["id"]}, {"$set": {"items": m["items"], "status_lines": m["status_lines"]}})
    await refresh(db, m)


async def on_recovery(db, cfg: Dict[str, Any], a: Dict[str, Any], detail: str = "") -> Any:
    """Ripristino = risposta al messaggio originale + stato nel messaggio originale."""
    m = await find_thread(db, a.get("id"))
    chat_id = m["chat_id"] if m else tn.route_chat(cfg, a.get("severity"))
    text = tc.fmt_resolved(a, detail)
    msg = (detail.strip() + "\n" if detail else "La condizione è rientrata (problema risolto).\n")
    dur = tc.duration(a.get("created_at"), a.get("resolved_at"))
    res = await tn.send_alert_telegram(
        db, title=f"RIENTRATO: {a.get('title', 'Alert')}", message=msg + (f"Disservizio durato {dur}." if dur else ""),
        severity="recovery", chat_id=chat_id, token=cfg.get("telegram_bot_token") or None,
        client_name=a.get("client_name"), device_name=a.get("device_name") or a.get("device_ip"),
        text=text, reply_to=m["message_id"] if m else None)
    if m:
        name = a.get("device_name") or a.get("device_ip") or ""
        line = tc.status_resolved(a) + (f" · {tc.esc(name)}" if m.get("group") and name else "")
        await _set_state(db, m, [a.get("id")], "resolved", line)
    await record_reply(db, res, chat_id, [a.get("id")], kind="recovery")
    return res


async def on_ack(db, alert_ids: List[str], user_name: str, at: Optional[str] = None) -> int:
    n = 0
    for aid in alert_ids:
        m = await find_thread(db, aid)
        if not m:
            continue
        line = tc.status_ack(user_name, at or _now().isoformat())
        if line in (m.get("status_lines") or []):
            line = None
        await _set_state(db, m, [aid], "acknowledged", line)
        n += 1
    return n


async def on_manual_close(db, alert_id: str, user_name: str) -> None:
    m = await find_thread(db, alert_id)
    if m:
        await _set_state(db, m, [alert_id], "resolved", f"🟢 Chiuso da <b>{tc.esc(user_name)}</b> · {tc.hhmm(_now())}")


async def on_escalation(db, a: Dict[str, Any], wait_min: int, level: int = 2) -> bool:
    m = await find_thread(db, a.get("id"))
    if not m:
        return False
    res = await tn.send_telegram_text(db, tc.fmt_escalation(a, wait_min, level), chat_id=m["chat_id"], reply_to=m["message_id"])
    await record_reply(db, res, m["chat_id"], [a.get("id")])
    return bool(res.get("success"))


async def record_reply(db, res: Any, chat_id: str, alert_ids: List[str], kind: str = "reply", **extra) -> None:
    if isinstance(res, dict) and res.get("success") and res.get("message_id"):
        await db.telegram_messages.insert_one({
            "id": str(uuid.uuid4()), "chat_id": str(res.get("chat_id") or chat_id), "message_id": int(res["message_id"]),
            "alert_ids": alert_ids, "kind": kind, "sent_at": _now().isoformat(), "deleted": False, **extra})


async def find_by_message(db, chat_id: Any, message_id: Any) -> Optional[Dict[str, Any]]:
    return await db.telegram_messages.find_one({"chat_id": str(chat_id), "message_id": int(message_id), "deleted": False}, {"_id": 0})


async def ask_note(db, chat_id: str, card: Dict[str, Any], label: str, tg_id: str) -> None:
    """📝 Nota: il bot chiede la nota in risposta alla scheda (force_reply); la risposta del tecnico diventa la nota."""
    res = await tn.send_telegram_text(db, tc.note_prompt(label), chat_id=chat_id, reply_to=card["message_id"],
                                      reply_markup={"force_reply": True, "selective": True,
                                                    "input_field_placeholder": "Cosa hai fatto / cosa hai visto"})
    await record_reply(db, res, chat_id, card.get("alert_ids") or [], kind="note_prompt", card_id=card.get("id"), tg_id=tg_id)


async def add_note(db, card: Optional[Dict[str, Any]], alert_ids: List[str], user: Dict[str, Any], text: str,
                   via: str = "telegram") -> int:
    """Salva la nota negli alert (notes[]) e la mostra sulla scheda."""
    text = str(text or "").strip()[:2000]
    if not text or not alert_ids:
        return 0
    name = user.get("name") or user.get("email") or "tecnico"
    note = {"id": str(uuid.uuid4()), "text": text, "by": name, "by_id": user.get("id"), "at": _now().isoformat(), "via": via}
    r = await db.alerts.update_many({"id": {"$in": alert_ids}}, {"$push": {"notes": {"$each": [note], "$slice": -50}}})
    if card and card.get("kind") == "alert":
        card["status_lines"] = (card.get("status_lines") or []) + [tc.status_note(name, text)]
        await db.telegram_messages.update_one({"id": card["id"]}, {"$set": {"status_lines": card["status_lines"]}})
        await refresh(db, card)
    return r.modified_count


async def mute_device(db, a: Dict[str, Any], user_name: str, minutes: int = 60) -> str:
    until_dt = _now() + timedelta(minutes=minutes)
    until = until_dt.isoformat()
    await db.telegram_mutes.update_one(
        {"key": mute_key(a.get("client_id"), a)},
        {"$set": {"until": until, "expire_at": until_dt, "by": user_name, "client_id": a.get("client_id"),
                  "device": a.get("device_name") or a.get("device_ip"), "at": _now().isoformat()}}, upsert=True)
    m = await find_thread(db, a.get("id"))
    if m:
        name = a.get("device_name") or a.get("device_ip") or ""
        line = tc.status_muted(user_name, until) + (f" · {tc.esc(name)}" if m.get("group") and name else "")
        m["status_lines"] = (m.get("status_lines") or []) + [line]
        await db.telegram_messages.update_one({"id": m["id"]}, {"$set": {"status_lines": m["status_lines"]}})
        await refresh(db, m)
    return until


async def migrate_defaults(db) -> None:
    """Una sola volta: porta ai nuovi valori (2 min, 08:00) solo le impostazioni rimaste ai vecchi predefiniti."""
    if await db.alert_engine_config.find_one({"_id": "block_t_migrated"}):
        return
    cfg = await db.alert_engine_config.find_one({"_id": "global"}) or {}
    patch = {}
    if cfg.get("telegram_batch_minutes") == 5:
        patch["telegram_batch_minutes"] = 2
    if cfg.get("morning_digest_time") == "07:00":
        patch["morning_digest_time"] = "08:00"
    if patch:
        await db.alert_engine_config.update_one({"_id": "global"}, {"$set": patch})
    await db.alert_engine_config.insert_one({"_id": "block_t_migrated", "at": _now().isoformat(), "changed": patch})
