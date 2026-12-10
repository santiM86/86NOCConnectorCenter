"""
Telegram notifier — invio messaggi di alert via Telegram Bot API.

Approccio leggero via httpx (nessuna dipendenza extra), coerente con
notifications.py. Il token e il chat_id sono letti dalla config
dell'Alert Engine (alert_engine_config._id="global") oppure da env
TELEGRAM_BOT_TOKEN come fallback.

Uso principale (dall'Alert Engine):
    from telegram_notifier import send_alert_telegram
    await send_alert_telegram(db, title, message, severity, chat_id=..., token=...)
"""
from __future__ import annotations

import os
import html
import logging
from typing import Optional

import httpx

logger = logging.getLogger("telegram_notifier")

_API_BASE = "https://api.telegram.org/bot{token}/{method}"



def _fmt(title: str, message: str, severity: str,
         client_name: Optional[str] = None, device_name: Optional[str] = None,
         alert_doc: Optional[dict] = None, device: Optional[dict] = None,
         ctx: Optional[dict] = None, base_url: str = "") -> str:
    """BLOCCO T: formato unico "scheda" (telegram_cards.fmt_card)."""
    import telegram_cards as tc
    a = dict(alert_doc or {})
    a.setdefault("title", title)
    a.setdefault("message", message)
    a.setdefault("severity", severity)
    if client_name and not a.get("client_name"):
        a["client_name"] = client_name
    if device_name and not a.get("device_name"):
        a["device_name"] = device_name
    return tc.fmt_card(a, device=device, ctx=ctx, base_url=base_url)


def route_chat(cfg: dict, severity: Optional[str]) -> Optional[str]:
    """Canale per gravità (Impostazioni › Telegram); vuoto = chat predefinita."""
    sev = str(severity or "").lower()
    sev = "low" if sev == "info" else sev
    return str(((cfg or {}).get("telegram_routes") or {}).get(sev) or (cfg or {}).get("telegram_chat_id") or "") or None


async def _resolve_token(db, token: Optional[str]) -> Optional[str]:
    if token:
        return token
    cfg = await db.alert_engine_config.find_one({"_id": "global"}, {"_id": 0, "telegram_bot_token": 1})
    if cfg and cfg.get("telegram_bot_token"):
        return cfg["telegram_bot_token"]
    return os.environ.get("TELEGRAM_BOT_TOKEN") or None


async def _resolve_chat_id(db, chat_id: Optional[str]) -> Optional[str]:
    if chat_id:
        return str(chat_id)
    cfg = await db.alert_engine_config.find_one({"_id": "global"}, {"_id": 0, "telegram_chat_id": 1})
    if cfg and cfg.get("telegram_chat_id"):
        return str(cfg["telegram_chat_id"])
    return os.environ.get("TELEGRAM_CHAT_ID") or None


async def send_telegram_text(
    db,
    text: str,
    chat_id: Optional[str] = None,
    token: Optional[str] = None,
    parse_mode: str = "HTML",
    reply_to: Optional[int] = None,
    reply_markup: Optional[dict] = None,
) -> dict:
    """Invia testo grezzo (eventualmente in risposta a un messaggio). Ritorna {success, ...}."""
    tok = await _resolve_token(db, token)
    cid = await _resolve_chat_id(db, chat_id)
    if not tok:
        return {"success": False, "error": "telegram_token_missing"}
    if not cid:
        return {"success": False, "error": "telegram_chat_id_missing"}
    try:
        async with httpx.AsyncClient(timeout=12.0) as cli:
            payload = {"chat_id": cid, "text": text, "parse_mode": parse_mode,
                       "disable_web_page_preview": True}
            if reply_to:
                payload["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": True}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            r = await cli.post(_API_BASE.format(token=tok, method="sendMessage"), json=payload)
            body = r.json() if r.status_code == 200 else {}
            ok = bool((body or {}).get("ok", False))
            if not ok:
                logger.warning("telegram send failed: %s %s", r.status_code, r.text[:200])
                return {"success": False, "status": r.status_code, "detail": r.text[:200]}
            return {"success": True, "message_id": ((body or {}).get("result") or {}).get("message_id"), "chat_id": cid}
    except Exception as e:  # noqa: BLE001
        logger.warning("telegram send exception: %s", e)
        return {"success": False, "error": str(e)[:160]}


async def delete_telegram_message(db, chat_id: str, message_id: int, token: Optional[str] = None) -> bool:
    """Cancella un messaggio dalla chat (bot: entro 48h). True anche se già assente."""
    tok = await _resolve_token(db, token)
    if not tok or not chat_id or not message_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=12.0) as cli:
            r = await cli.post(_API_BASE.format(token=tok, method="deleteMessage"),
                               json={"chat_id": chat_id, "message_id": int(message_id)})
            if r.status_code == 200:
                return True
            # 400 "message to delete not found" / "can't be deleted" → considera chiuso
            return r.status_code == 400
    except Exception as e:  # noqa: BLE001
        logger.debug("telegram delete exception: %s", e)
        return False


async def bot_call(db, method: str, payload: dict, token: Optional[str] = None) -> dict:
    """Chiamata generica Bot API (editMessageText, answerCallbackQuery, setWebhook...)."""
    tok = await _resolve_token(db, token)
    if not tok:
        return {"ok": False, "description": "telegram_token_missing"}
    try:
        async with httpx.AsyncClient(timeout=12.0) as cli:
            r = await cli.post(_API_BASE.format(token=tok, method=method), json=payload)
            try:
                return r.json()
            except ValueError:
                return {"ok": False, "description": r.text[:200]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "description": str(e)[:160]}


async def edit_telegram_message(db, chat_id: str, message_id: int, text: str,
                                reply_markup: Optional[dict] = None, token: Optional[str] = None) -> bool:
    payload = {"chat_id": chat_id, "message_id": int(message_id), "text": text,
               "parse_mode": "HTML", "disable_web_page_preview": True,
               "reply_markup": reply_markup or {"inline_keyboard": []}}
    res = await bot_call(db, "editMessageText", payload, token)
    return bool(res.get("ok")) or "not modified" in str(res.get("description", ""))


FLOOD_MAX_PER_WINDOW = 5
FLOOD_WINDOW_MIN = 60


async def _flood_allow(db, client_name, device_name, chat_id, token) -> bool:
    """Anti-flood: max N messaggi per dispositivo/ora; oltre, 1 avviso e silenzio."""
    from datetime import datetime, timedelta, timezone
    key = f"{client_name or ''}|{device_name}".lower()
    now = datetime.now(timezone.utc)
    since = (now - timedelta(minutes=FLOOD_WINDOW_MIN)).isoformat()
    try:
        doc = await db.telegram_flood.find_one_and_update(
            {"key": key},
            {"$push": {"ts": {"$each": [now.isoformat()], "$slice": -50}}},
            upsert=True, return_document=True, projection={"_id": 0})
        recent = [t for t in (doc or {}).get("ts", []) if t >= since]
        if len(recent) <= FLOOD_MAX_PER_WINDOW:
            return True
        if (doc or {}).get("muted_notice_at", "") < since:
            await db.telegram_flood.update_one({"key": key}, {"$set": {"muted_notice_at": now.isoformat()}})
            await send_telegram_text(
                db, (f"🔇 <b>Troppi avvisi da {html.escape(str(device_name))}</b>"
                     f"{' (' + html.escape(str(client_name)) + ')' if client_name else ''}\n"
                     f"Oltre {FLOOD_MAX_PER_WINDOW} messaggi in {FLOOD_WINDOW_MIN} min: "
                     f"silenzio i successivi per questo dispositivo. Gli alert restano visibili in console."),
                chat_id=chat_id, token=token)
        return False
    except Exception as e:  # noqa: BLE001
        logger.debug("flood check failed: %s", e)
        return True


async def send_alert_telegram(
    db,
    title: str,
    message: str,
    severity: str = "high",
    chat_id: Optional[str] = None,
    token: Optional[str] = None,
    client_name: Optional[str] = None,
    device_name: Optional[str] = None,
    text: Optional[str] = None,
    reply_to: Optional[int] = None,
    reply_markup: Optional[dict] = None,
    **card,
) -> dict:
    """Invia un alert in formato scheda (o `text` già pronto). Anti-flood invariato."""
    if device_name and not await _flood_allow(db, client_name, device_name, chat_id, token):
        return {"success": False, "error": "flood_suppressed"}
    body = text or _fmt(title, message, severity, client_name, device_name, **card)
    return await send_telegram_text(db, body, chat_id=chat_id, token=token,
                                    reply_to=reply_to, reply_markup=reply_markup)


async def detect_chats(db, token: Optional[str] = None) -> dict:
    """getUpdates → ritorna gli ultimi chat che hanno scritto al bot,
    cosi' l'admin puo' scegliere il chat_id senza conoscerlo a priori.
    L'utente deve prima inviare un messaggio (es. /start) al bot.
    """
    tok = await _resolve_token(db, token)
    if not tok:
        return {"success": False, "error": "telegram_token_missing"}
    try:
        async with httpx.AsyncClient(timeout=12.0) as cli:
            r = await cli.get(_API_BASE.format(token=tok, method="getUpdates"))
            if r.status_code == 409:  # webhook attivo: chat viste dal webhook
                seen = await db.telegram_seen_chats.find({}, {"_id": 0}).sort("seen_at", -1).to_list(50)
                return {"success": True, "chats": [{k: c.get(k) for k in ("chat_id", "title", "type")} for c in seen]}
            if r.status_code != 200:
                return {"success": False, "status": r.status_code, "detail": r.text[:200]}
            data = r.json() or {}
            chats: dict = {}
            for upd in data.get("result", []):
                msg = upd.get("message") or upd.get("channel_post") or {}
                chat = msg.get("chat") or {}
                cid = chat.get("id")
                if cid is None:
                    continue
                title = chat.get("title") or " ".join(
                    filter(None, [chat.get("first_name"), chat.get("last_name")])
                ) or chat.get("username") or str(cid)
                chats[str(cid)] = {"chat_id": str(cid), "title": title, "type": chat.get("type")}
            return {"success": True, "chats": list(chats.values())}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)[:160]}
