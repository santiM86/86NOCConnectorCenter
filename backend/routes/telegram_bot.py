"""BLOCCO T3/T6: bot Telegram (webhook pulsanti) + Impostazioni › Telegram (solo admin).
Il segreto del webhook è cifrato con security.py e mai restituito."""
import hmac
import logging
import re
import secrets as _secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

import alert_engine as ae
import telegram_cards as tc
import telegram_notifier as tn
import telegram_samples as ts
import telegram_threads as tt
from audit import AuditAction
from database import db
from deps import audit_logger, get_current_user, limiter, manager

logger = logging.getLogger("telegram_bot")
router = APIRouter(tags=["telegram-bot"])
_CHAT_RX = re.compile(r"^(-?\d{1,20}|@[A-Za-z0-9_]{5,32})$")
_TIME_RX = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_URL_RX = re.compile(r"^https://[A-Za-z0-9.-]+(:\d{2,5})?(/[A-Za-z0-9._~/-]*)?$")
_SEVS = ("critical", "high", "medium", "low")
_SEV_IT = {"critical": "Critico", "high": "Alto", "medium": "Medio", "low": "Info"}
_ELIGIBLE = {"role": {"$nin": ["viewer", "readonly", "customer"]}, "is_active": {"$ne": False}}
_SEND_ERR = {"telegram_chat_id_missing": "Nessuna chat configurata per questa gravità: impostala in Canali per gravità o in Alert Engine",
             "telegram_token_missing": "Token del bot non impostato: configuralo in Impostazioni › Alert Engine"}
_DENY = "Non sei associato a un utente ARGUS: chiedi a un amministratore di collegarti in Impostazioni › Telegram."


def _admin(u: dict) -> None:
    if u.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Solo admin")


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = None
    if not isinstance(b, dict):
        raise HTTPException(status_code=400, detail="Richiesta non valida")
    return b


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- webhook (pubblico, con secret_token)

async def _secret_ok(request: Request) -> bool:
    cfg = await tt.bot_config(db)
    enc = cfg.get("webhook_secret_enc")
    got = request.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
    if not enc or not got:
        return False
    from security import security_manager
    try:
        return hmac.compare_digest(security_manager.decrypt_credential(enc), got)
    except Exception:  # noqa: BLE001
        return False


async def _argus_user(tg_id: str):
    cfg = await tt.bot_config(db)
    m = next((x for x in cfg.get("user_map") or [] if str(x.get("tg_id")) == tg_id), None)
    if not m:
        return None
    u = await db.users.find_one({"id": m.get("user_id")}, {"_id": 0, "id": 1, "name": 1, "email": 1, "role": 1, "is_active": 1})
    if not u or u.get("is_active") is False or u.get("role") in ("viewer", "readonly", "customer"):
        return None
    return u


async def _note_unmapped(frm: dict) -> None:
    entry = {"tg_id": str(frm.get("id")), "tg_name": " ".join(filter(None, [frm.get("first_name"), frm.get("last_name")])) or "",
             "tg_username": frm.get("username") or "", "seen_at": _now()}
    await db.telegram_bot_config.update_one({"_id": "global"}, {"$pull": {"unmapped_seen": {"tg_id": entry["tg_id"]}}}, upsert=True)
    await db.telegram_bot_config.update_one({"_id": "global"}, {"$push": {"unmapped_seen": {"$each": [entry], "$slice": -20}}})


async def _targets(ref: str) -> list:
    kind, _, rid = ref.partition(":")
    if kind == "a":
        a = await db.alerts.find_one({"id": rid}, {"_id": 0})
        return [a] if a else []
    if kind == "g":
        m = await db.telegram_messages.find_one({"id": rid}, {"_id": 0, "alert_ids": 1})
        ids = (m or {}).get("alert_ids") or []
        return await db.alerts.find({"id": {"$in": ids}}, {"_id": 0}).to_list(50) if ids else []
    return []


async def _do_ack(user: dict, alerts: list) -> str:
    ids = [a["id"] for a in alerts if a.get("status") == "active"]
    if not ids:
        return "Già preso in carico o risolto."
    at = _now()
    await db.alerts.update_many({"id": {"$in": ids}, "status": "active"},
                                {"$set": {"status": "acknowledged", "acknowledged_by": user.get("name") or user.get("email"),
                                          "acknowledged_at": at, "acknowledged_via": "telegram"}})
    for aid in ids:
        upd = await db.alerts.find_one({"id": aid}, {"_id": 0})
        await manager.broadcast({"type": "alert_updated", "alert": upd})
    await tt.on_ack(db, ids, user.get("name") or user.get("email"), at)
    return f"Preso in carico da te ({len(ids)})."


async def _do_mute(user: dict, alerts: list) -> str:
    seen = set()
    for a in alerts:
        k = tt.mute_key(a.get("client_id"), a)
        if k.endswith("|") or k in seen:
            continue
        seen.add(k)
        await tt.mute_device(db, a, user.get("name") or user.get("email"))
    return f"Silenziati su Telegram per 1 h: {len(seen)} dispositivi. Gli alert restano in ARGUS."


async def _callback(cb: dict) -> None:
    frm = cb.get("from") or {}
    data = str(cb.get("data") or "")
    action, _, ref = data.partition(":")
    user = await _argus_user(str(frm.get("id")))
    if not user:
        await _note_unmapped(frm)
        await audit_logger.log(AuditAction.UPDATE_ALERT, user_id=f"telegram:{frm.get('id')}", user_email="",
                               resource_type="alert", resource_id=ref, success=False, severity="warning",
                               details={"via": "telegram", "action": action, "reason": "utente non associato"})
        await tn.bot_call(db, "answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": _DENY, "show_alert": True})
        return
    alerts = await _targets(ref)
    if alerts and action == "note":
        chat = ((cb.get("message") or {}).get("chat") or {}).get("id")
        card = await tt.find_by_message(db, chat, (cb.get("message") or {}).get("message_id")) if chat else None
        label = alerts[0].get("device_name") or alerts[0].get("client_name") or "l'alert"
        if card:
            await tt.ask_note(db, str(chat), card, label if len(alerts) == 1 else f"{len(alerts)} alert", str(frm.get("id")))
        await tn.bot_call(db, "answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": "Rispondi al messaggio con la nota."})
        return
    if not alerts or action not in ("ack", "mute"):
        msg = "Alert non trovato."
    else:
        msg = await (_do_ack(user, alerts) if action == "ack" else _do_mute(user, alerts))
    await audit_logger.log(AuditAction.UPDATE_ALERT, user_id=user["id"], user_email=user.get("email") or "",
                           resource_type="alert", resource_id=ref, success=bool(alerts),
                           details={"via": "telegram", "action": action, "alerts": [a.get("id") for a in alerts][:25],
                                    "tg_id": str(frm.get("id"))})
    await tn.bot_call(db, "answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": msg[:190]})


@router.post("/api/telegram/webhook")
@limiter.limit("300/minute")
async def telegram_webhook(request: Request):
    if not await _secret_ok(request):
        raise HTTPException(status_code=401, detail="Non autorizzato")
    upd = await _body(request)
    if upd.get("callback_query"):
        await _callback(upd["callback_query"])
        return {"ok": True}
    msg = upd.get("message") or upd.get("channel_post") or (upd.get("my_chat_member") or {})
    chat = msg.get("chat") or {}
    if chat.get("id") is not None:
        title = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])) or str(chat["id"])
        await db.telegram_seen_chats.update_one({"chat_id": str(chat["id"])}, {"$set": {
            "chat_id": str(chat["id"]), "title": title, "type": chat.get("type"), "seen_at": _now()}}, upsert=True)
    frm = msg.get("from") or {}
    if msg.get("reply_to_message") and msg.get("text") and chat.get("id") is not None:
        await _reply_note(msg, chat, frm)
        return {"ok": True}
    if chat.get("type") == "private" and frm.get("id") and not await _argus_user(str(frm["id"])):
        await _note_unmapped(frm)
    return {"ok": True}


async def _reply_note(msg: dict, chat: dict, frm: dict) -> None:
    """Risposta del tecnico alla scheda (o alla richiesta 📝 Nota) → nota sull'alert, con audit."""
    target = await tt.find_by_message(db, chat["id"], msg["reply_to_message"].get("message_id"))
    if not target or target.get("kind") not in ("alert", "note_prompt"):
        return
    user = await _argus_user(str(frm.get("id")))
    if not user:
        await _note_unmapped(frm)
        await tn.send_telegram_text(db, tc.esc(_DENY), chat_id=str(chat["id"]), reply_to=msg.get("message_id"))
        return
    card = target if target.get("kind") == "alert" else await db.telegram_messages.find_one({"id": target.get("card_id")}, {"_id": 0})
    ids = target.get("alert_ids") or []
    n = await tt.add_note(db, card, ids, user, msg.get("text"))
    await audit_logger.log(AuditAction.UPDATE_ALERT, user_id=user["id"], user_email=user.get("email") or "",
                           resource_type="alert", resource_id=",".join(ids[:5]), success=bool(n),
                           details={"via": "telegram", "action": "note", "alerts": ids[:25], "chars": len(msg.get("text") or ""),
                                    "tg_id": str(frm.get("id"))})


# ---------------------------------------------------------------- Impostazioni › Telegram (solo admin)

async def _settings_out() -> dict:
    cfg = await ae.get_config(db)
    bot = await tt.bot_config(db)
    users = await db.users.find(_ELIGIBLE, {"_id": 0, "id": 1, "name": 1, "email": 1, "role": 1}).to_list(500)
    return {
        "public_url": bot.get("public_url") or "",
        "webhook_active": bool(bot.get("webhook_active")),
        "webhook_set_at": bot.get("webhook_set_at"),
        "user_map": bot.get("user_map") or [],
        "unmapped_seen": list(reversed(bot.get("unmapped_seen") or [])),
        "routes": {s: (cfg.get("telegram_routes") or {}).get(s, "") for s in _SEVS},
        "default_chat_id": cfg.get("telegram_chat_id") or "",
        "quiet_enabled": bool(cfg.get("telegram_quiet_enabled")),
        "quiet_start": cfg.get("telegram_quiet_start"), "quiet_end": cfg.get("telegram_quiet_end"),
        "quiet_severities": cfg.get("telegram_quiet_severities") or [],
        "autodelete_mode": cfg.get("telegram_autodelete_mode") or "replies",
        "autodelete_minutes": int(cfg.get("telegram_autodelete_resolved_minutes") or 0),
        "group_minutes": int(cfg.get("telegram_batch_minutes") or 2),
        "morning_enabled": bool(cfg.get("morning_digest_enabled", True)),
        "morning_time": cfg.get("morning_digest_time") or "08:00",
        "morning_days": cfg.get("morning_digest_days") or [],
        "token_set": bool(cfg.get("telegram_bot_token")),
        "users": users,
        "preview_kinds": [{"kind": k, "label": v} for k, v in ts.LABELS.items()],
    }


@router.get("/api/admin/telegram/settings")
async def get_settings(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    return await _settings_out()


def _clean_settings(b: dict, user_ids: set) -> tuple:
    eng, bot = {}, {}
    if "public_url" in b:
        url = str(b.get("public_url") or "").strip().rstrip("/")
        if url and not _URL_RX.match(url):
            raise HTTPException(status_code=400, detail="Indirizzo pubblico non valido (serve https://...)")
        bot["public_url"] = url
    if "routes" in b:
        routes = {}
        for s in _SEVS:
            v = str((b.get("routes") or {}).get(s) or "").strip()
            if v and not _CHAT_RX.match(v):
                raise HTTPException(status_code=400, detail=f"Chat non valida per {_SEV_IT[s]}")
            if v:
                routes[s] = v
        eng["telegram_routes"] = routes
    if "quiet_severities" in b:
        eng["telegram_quiet_severities"] = [s for s in _SEVS + ("info",) if s in (b.get("quiet_severities") or [])]
    for k, ek in (("quiet_start", "telegram_quiet_start"), ("quiet_end", "telegram_quiet_end"), ("morning_time", "morning_digest_time")):
        if k in b:
            if not _TIME_RX.match(str(b.get(k) or "")):
                raise HTTPException(status_code=400, detail=f"Orario non valido: {k}")
            eng[ek] = b[k]
    for k, ek in (("quiet_enabled", "telegram_quiet_enabled"), ("morning_enabled", "morning_digest_enabled")):
        if k in b:
            eng[ek] = bool(b[k])
    if "autodelete_mode" in b:
        if b["autodelete_mode"] not in ("replies", "all", "off"):
            raise HTTPException(status_code=400, detail="Cancellazione automatica non valida")
        eng["telegram_autodelete_mode"] = b["autodelete_mode"]
    if "autodelete_minutes" in b:
        try:
            am = int(b["autodelete_minutes"])
        except (TypeError, ValueError):
            am = -1
        if not 0 <= am <= 2880:
            raise HTTPException(status_code=400, detail="Minuti di cancellazione: da 0 a 2880")
        eng["telegram_autodelete_resolved_minutes"] = am
    if "morning_days" in b:
        eng["morning_digest_days"] = sorted({int(d) for d in (b.get("morning_days") or []) if str(d).isdigit() and 0 <= int(d) <= 6})
    if "group_minutes" in b:
        try:
            gm = int(b["group_minutes"])
        except (TypeError, ValueError):
            gm = 0
        if not 1 <= gm <= 30:
            raise HTTPException(status_code=400, detail="Raggruppamento: da 1 a 30 minuti")
        eng["telegram_batch_minutes"] = gm
    if "user_map" in b:
        out, seen = [], set()
        for x in b.get("user_map") or []:
            tg_id, uid = str((x or {}).get("tg_id") or "").strip(), str((x or {}).get("user_id") or "")
            if not re.fullmatch(r"\d{1,20}", tg_id) or uid not in user_ids or tg_id in seen:
                raise HTTPException(status_code=400, detail=f"Associazione non valida: {tg_id or '?'}")
            seen.add(tg_id)
            out.append({"tg_id": tg_id, "tg_name": str(x.get("tg_name") or "")[:80], "user_id": uid})
        bot["user_map"] = out
    return eng, bot


@router.put("/api/admin/telegram/settings")
async def put_settings(request: Request, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    b = await _body(request)
    user_ids = {u["id"] async for u in db.users.find(_ELIGIBLE, {"_id": 0, "id": 1})}
    eng, bot = _clean_settings(b, user_ids)
    if eng:
        await ae.save_config(db, eng)
    if bot:
        bot["updated_at"] = _now()
        if bot.get("user_map") is not None:
            mapped = {x["tg_id"] for x in bot["user_map"]}
            await db.telegram_bot_config.update_one({"_id": "global"}, {"$pull": {"unmapped_seen": {"tg_id": {"$in": list(mapped)}}}})
        await db.telegram_bot_config.update_one({"_id": "global"}, {"$set": bot}, upsert=True)
    await audit_logger.log(AuditAction.SYSTEM_SETTINGS_CHANGE, user_id=current_user["id"], user_email=current_user.get("email") or "",
                           resource_type="telegram_settings", details={"keys": sorted(list(eng) + list(bot))})
    return await _settings_out()


@router.post("/api/admin/telegram/webhook/enable")
async def enable_webhook(request: Request, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    b = await _body(request)
    url = str(b.get("public_url") or (await tt.bot_config(db)).get("public_url") or "").strip().rstrip("/")
    if not _URL_RX.match(url):
        raise HTTPException(status_code=400, detail="Serve l'indirizzo pubblico https:// di ARGUS")
    secret = _secrets.token_urlsafe(32)
    res = await tn.bot_call(db, "setWebhook", {"url": f"{url}/api/telegram/webhook", "secret_token": secret,
                                                "allowed_updates": ["callback_query", "message", "my_chat_member"]})
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=f"Telegram ha rifiutato: {str(res.get('description') or '')[:160]}")
    from security import security_manager
    await db.telegram_bot_config.update_one({"_id": "global"}, {"$set": {
        "public_url": url, "webhook_secret_enc": security_manager.encrypt_credential(secret),
        "webhook_active": True, "webhook_set_at": _now(), "webhook_set_by": current_user.get("email")}}, upsert=True)
    await audit_logger.log(AuditAction.SYSTEM_SETTINGS_CHANGE, user_id=current_user["id"], user_email=current_user.get("email") or "",
                           resource_type="telegram_webhook", details={"action": "enable", "url": url})
    return await _settings_out()


@router.post("/api/admin/telegram/webhook/disable")
async def disable_webhook(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    await tn.bot_call(db, "deleteWebhook", {})
    await db.telegram_bot_config.update_one({"_id": "global"}, {"$set": {"webhook_active": False},
                                                                "$unset": {"webhook_secret_enc": ""}}, upsert=True)
    await audit_logger.log(AuditAction.SYSTEM_SETTINGS_CHANGE, user_id=current_user["id"], user_email=current_user.get("email") or "",
                           resource_type="telegram_webhook", details={"action": "disable"})
    return await _settings_out()


@router.get("/api/admin/telegram/previews")
async def previews(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    base = await tt.base_url(db)
    return {"previews": [{"kind": k, "label": v, "text": ts.text(k, base)} for k, v in ts.LABELS.items()]}


@router.post("/api/admin/telegram/previews/{kind}/send")
async def send_preview(kind: str, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    if kind not in ts.LABELS:
        raise HTTPException(status_code=404, detail="Tipo sconosciuto")
    cfg = await ae.get_config(db)
    sev = (ts.alerts().get(kind) or {}).get("severity") or ("critical" if kind in ("group", "escalation") else "low")
    chat = tn.route_chat(cfg, sev)
    body = "🧪 <i>Messaggio di prova</i>\n" + ts.text(kind, await tt.base_url(db))
    res = await tn.send_telegram_text(db, tc.cap(body), chat_id=chat)
    if not res.get("success"):
        err = res.get("error")
        raise HTTPException(status_code=400, detail=_SEND_ERR.get(err) or "Telegram ha rifiutato l'invio: controlla token e chat")
    return {"ok": True, "chat_id": res.get("chat_id")}
