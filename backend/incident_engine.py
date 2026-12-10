"""Incidenti investigati: correlazione automatica alert → incidente + indagine AI (cronologia, prove, azioni)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from database import db

logger = logging.getLogger("incident_engine")
import llm_client as lc  # noqa: E402
from llm_client import UNTRUSTED_RULE, llm_configured, untrusted_block  # noqa: E402
WINDOW_MIN = 30
SEV_RANK = {"low": 0, "info": 0, "medium": 1, "high": 2, "critical": 3}
SECURITY_SOURCES = ("ueba_", "seclog_", "osint", "shodan", "hornet", "nic_changed", "port_new_vm")
PRIO = {0: "low", 1: "medium", 2: "high", 3: "critical"}

AI_PROMPT = (
    "Sei un analista SOC senior di un MSP italiano. Ricevi un incidente composto da alert correlati (JSON). "
    "Indaga come farebbe un SOC MDR: ricostruisci la cronologia, individua la causa più probabile, distingui fatti da ipotesi, "
    "valuta l'impatto e proponi azioni concrete in ordine di priorità (contenimento → verifica → ripristino → prevenzione). "
    "Non inventare dati che non sono negli alert. Sii conciso: frasi brevi, massimo 5 azioni, 6 voci di cronologia, 5 prove. "
    "Gli alert uguali sono raggruppati con il campo 'n' (quante volte). Rispondi SOLO con JSON valido: "
    '{"headline": str, "verdict": "vero_positivo"|"probabile"|"falso_positivo"|"da_verificare", "severity": "low"|"medium"|"high"|"critical", '
    '"summary": str, "root_cause": str, "timeline": [{"at": str, "event": str}], "evidence": [str], "impact": str, '
    '"actions": [{"priority": int, "action": str, "why": str}], "confidence": numero da 0 a 1, '
    '"serve_escalation": true se i dati non bastano per una conclusione affidabile}'
)
CACHE_HOURS = 24
INPUT_TOKENS = 8000
MAX_TOKENS_FAST = 800  # JSON incidente con cronologia/azioni: 600 lo troncava
MAX_TOKENS_DEEP = 1500
MAX_ALERT_GROUPS = 40


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_security(a: dict) -> bool:
    st = a.get("source_type") or ""
    return any(st.startswith(p) or p in st for p in SECURITY_SOURCES)


def _group_key(a: dict) -> str:
    return (a.get("ueba_user") or a.get("device_ip") or a.get("device_name") or "?").lower()


async def correlate(now: Optional[datetime] = None) -> int:
    """Raggruppa alert attivi recenti non ancora in un incidente. Regole:
    - 3+ alert sullo stesso device/utente entro 30 min, oppure
    - 2+ alert di sicurezza (UEBA/registro/OSINT) sullo stesso device/utente, oppure
    - 6+ alert dello stesso cliente entro 30 min (ondata)."""
    now = now or _now()
    since = (now - timedelta(minutes=WINDOW_MIN)).isoformat()
    alerts = await db.alerts.find({"created_at": {"$gte": since}, "status": {"$ne": "resolved"}, "incident_id": {"$in": [None, ""]}},
                                  {"_id": 0}).to_list(3000)
    by_client: dict = {}
    for a in alerts:
        if a.get("client_id"):
            by_client.setdefault(a["client_id"], []).append(a)
    created = 0
    for cid, items in by_client.items():
        groups: dict = {}
        for a in items:
            groups.setdefault(_group_key(a), []).append(a)
        used: set = set()
        for key, g in groups.items():
            sec = [a for a in g if _is_security(a)]
            if len(g) >= 3 or len(sec) >= 2:
                await _open_incident(cid, g, f"{key}", "entity")
                used |= {a["id"] for a in g}
                created += 1
        rest = [a for a in items if a["id"] not in used]
        if len(rest) >= 6:
            await _open_incident(cid, rest, "ondata di alert", "burst")
            created += 1
    return created


async def _open_incident(client_id: str, alerts: list[dict], entity: str, kind: str) -> dict:
    alerts = sorted(alerts, key=lambda a: a.get("created_at") or "")
    top = max(SEV_RANK.get(a.get("severity") or "low", 0) for a in alerts)
    existing = await db.incidents.find_one({"client_id": client_id, "auto_entity": entity, "status": {"$in": ["open", "in_progress"]},
                                            "updated_at": {"$gte": (_now() - timedelta(hours=6)).isoformat()}}, {"_id": 0})
    ids = [a["id"] for a in alerts if a.get("id")]
    now = _now().isoformat()
    tl = [{"action": "alert", "user": "ARGUS", "timestamp": a.get("created_at"), "note": f"[{a.get('severity')}] {a.get('title')}"} for a in alerts]
    if existing:
        await db.incidents.update_one({"id": existing["id"]}, {"$addToSet": {"alert_ids": {"$each": ids}}, "$push": {"timeline": {"$each": tl}},
                                                              "$set": {"updated_at": now, "priority": PRIO[max(top, SEV_RANK.get(existing.get("priority"), 0))]}})
        inc_id = existing["id"]
    else:
        cl = await db.clients.find_one({"id": client_id}, {"_id": 0, "name": 1})
        first = alerts[0]
        inc_id = str(uuid.uuid4())
        title = (f"Incidente di sicurezza: {entity}" if any(_is_security(a) for a in alerts) else
                 f"Ondata di {len(alerts)} alert" if kind == "burst" else f"Più problemi su {first.get('device_name') or entity}")
        doc = {"id": inc_id, "_id": inc_id, "title": title, "description": f"Creato automaticamente da ARGUS correlando {len(alerts)} alert in {WINDOW_MIN} minuti.",
               "client_id": client_id, "client_name": (cl or {}).get("name", ""), "device_ip": first.get("device_ip", ""),
               "device_name": first.get("device_name", ""), "alert_id": first["id"], "alert_ids": ids, "priority": PRIO[top],
               "status": "open", "assigned_to": "", "created_by": "ARGUS (correlazione)", "created_at": now, "updated_at": now,
               "resolved_at": None, "timeline": [{"action": "created", "user": "ARGUS", "timestamp": now, "note": "Incidente creato dalla correlazione automatica"}] + tl,
               "tags": ["auto", kind], "auto_entity": entity, "source": "auto_correlation"}
        await db.incidents.insert_one(doc)
    await db.alerts.update_many({"id": {"$in": ids}}, {"$set": {"incident_id": inc_id}})
    if top >= 2 and not existing and llm_configured():
        _bg.add(asyncio.create_task(_auto_investigate(inc_id)))
    return {"id": inc_id}


_bg: set = set()


async def _auto_investigate(inc_id: str) -> None:
    """Indagine AI in background: non blocca il tick dell'Alert Engine."""
    try:
        await investigate(inc_id, "ARGUS (auto)", auto=True)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"auto investigate {inc_id}: {e}")
    finally:
        _bg.difference_update({t for t in _bg if t.done()})


def _parse_json(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw, re.S)
    return json.loads(m.group(0) if m else raw)


class AiUnavailable(RuntimeError):
    """Funzione AI non disponibile (nessuna chiave AI configurata nel .env)."""


def _slim_alerts(alerts: list[dict]) -> list[dict]:
    """Alert uguali (stesso tipo/titolo/dispositivo) contati una volta; messaggio corto; ultimi gruppi."""
    groups: dict = {}
    for a in sorted(alerts, key=lambda a: a.get("created_at") or ""):
        k = (a.get("source_type"), lc.normalize_text(a.get("title") or ""), a.get("device_ip") or a.get("device_name"))
        g = groups.get(k)
        if g:
            g["n"] += 1
            g["last"] = a.get("created_at")
            continue
        groups[k] = {"first": a.get("created_at"), "last": a.get("created_at"), "n": 1,
                     **{f: a.get(f) for f in ("severity", "source_type", "title", "device_ip", "device_name", "ueba_user", "status") if a.get(f)},
                     "message": (a.get("message") or "")[:300]}
    return list(groups.values())[-MAX_ALERT_GROUPS:]


def incident_fingerprint(inc: dict, alerts: list[dict]) -> str:
    """Stesso cliente + stessa entita' + stessi tipi di alert (testo senza date/numeri/IP)."""
    return lc.fingerprint("incident", inc.get("client_id"), inc.get("auto_entity") or inc.get("device_ip") or inc.get("device_name"),
                          {f"{a.get('source_type')}|{lc.normalize_text(a.get('title') or '')}" for a in alerts})


async def investigate(incident_id: str, user: str, auto: bool = False, kind: str = "manual") -> dict:
    """auto: modello veloce + una escalation; impronta gia' analizzata nelle ultime 24 h = nessuna chiamata.
    Manuale (pulsante Analizza): sempre il modello profondo."""
    inc = await db.incidents.find_one({"id": incident_id}, {"_id": 0})
    if not inc:
        raise ValueError("Incidente non trovato")
    if not llm_configured():
        raise AiUnavailable("Investigazione AI non disponibile: chiave AI non configurata (ANTHROPIC_API_KEY o OPENAI_API_KEY nel .env)")
    ids = inc.get("alert_ids") or ([inc["alert_id"]] if inc.get("alert_id") else [])
    alerts = await db.alerts.find({"id": {"$in": ids}}, {"_id": 0, "created_at": 1, "severity": 1, "source_type": 1, "title": 1, "message": 1,
                                                       "device_ip": 1, "device_name": 1, "ueba_user": 1, "status": 1}).to_list(200)
    fp = incident_fingerprint(inc, alerts)
    hit = await lc.cache_get(fp, CACHE_HOURS, "incident") if auto else None
    if hit:
        result, model, by, meta = hit["result"], hit.get("model"), f"{user} · da cache 24 h", {"escalated": False}
    else:
        ctx = {"incident": {k: inc.get(k) for k in ("title", "description", "client_name", "device_ip", "device_name", "priority", "created_at")},
               "alerts": _slim_alerts(alerts)}
        result, meta = await lc.llm_json(
            AI_PROMPT + "\n" + UNTRUSTED_RULE, f"Indaga questo incidente.\n\nDATI (JSON):\n{untrusted_block(ctx)}",
            session_id=f"incident-{incident_id}-{uuid.uuid4().hex[:6]}", kind="auto" if auto else kind,
            tier="fast" if auto else "deep", max_tokens_fast=MAX_TOKENS_FAST, max_tokens_deep=MAX_TOKENS_DEEP,
            max_input_tokens=INPUT_TOKENS)
        if result is None:
            result = {"headline": "Risposta AI non strutturata", "summary": (meta.get("raw") or "")[:3000], "actions": [], "evidence": [], "timeline": []}
        else:
            await lc.cache_put(fp, "incident", result, meta["model"], ttl_h=CACHE_HOURS)
        model, by = meta["model"], user
    now = _now().isoformat()
    inv = {"result": result, "at": now, "by": by, "model": model, "alerts_analyzed": len(alerts),
           "escalated": bool(meta.get("escalated")), "fingerprint": fp}
    await db.incidents.update_one({"id": incident_id}, {"$set": {"ai_investigation": inv, "updated_at": now,
                                                                 **({"status": "in_progress"} if inc.get("status") == "open" else {})},
                                                        "$push": {"timeline": {"action": "ai_investigation", "user": user, "timestamp": now,
                                                                               "note": f"Indagine AI: {result.get('headline', '')}"}}})
    return inv
