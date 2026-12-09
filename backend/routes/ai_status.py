"""P3.0-A2 Stato AI (solo admin): provider/modello, chiavi presenti si'/no, uso e errori 24h, Prova AI.
P3.2: chiavi Anthropic/OpenAI inseribili da ARGUS (cifrate, mai restituite), modelli e limite giornaliero."""
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

import llm_client as lc
from audit import AuditAction
from database import db
from deps import audit_logger, get_current_user

PROVIDERS = ("anthropic", "openai")
_MODEL_RX = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")

router = APIRouter(prefix="/api/admin/ai", tags=["ai-status"])


def _admin(user: dict) -> None:
    if user.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Accesso riservato agli amministratori")


def _key_info(p: str) -> dict:
    doc = lc._settings["doc"]
    src = lc.key_source(p)
    k = lc.api_key(p) or ""
    return {"configured": bool(src), "source": src, "last4": k[-4:] if len(k) >= 8 else None,
            "set_by": doc.get(f"{p}_set_by") if src == "argus" else None,
            "set_at": doc.get(f"{p}_set_at") if src == "argus" else None}


async def _audit(user: dict, details: dict) -> None:
    await audit_logger.log(AuditAction.AI_SETTINGS_CHANGE, user_id=user.get("id"), user_email=user.get("email"),
                           ip_address=user.get("_request_ip"), resource_type="ai_settings", details=details)


class ConfigIn(BaseModel):
    model_fast: str | None = None
    model_deep: str | None = None
    daily_limit: int | None = Field(default=None, ge=0, le=100000)
    monthly_budget_eur: float | None = Field(default=None, ge=0, le=100000)


async def _costs_month() -> dict:
    """Mese corrente: costo per funzione e per modello, risposte da cache, escalation."""
    rows = await db.llm_usage.find({"at": {"$gte": lc._month_start()}},
                                   {"_id": 0, "feature": 1, "model": 1, "cost_eur": 1, "source": 1, "escalated": 1, "ok": 1}).to_list(100000)
    by_f, by_m = {}, {}
    for r in rows:
        c = r.get("cost_eur") or 0
        by_f[r.get("feature") or "?"] = round(by_f.get(r.get("feature") or "?", 0) + c, 4)
        if r.get("source") != "cache":
            by_m[r.get("model") or "?"] = round(by_m.get(r.get("model") or "?", 0) + c, 4)
    cache = sum(1 for r in rows if r.get("source") == "cache")
    llm_ok = sum(1 for r in rows if r.get("source") != "cache" and r.get("ok"))
    esc = sum(1 for r in rows if r.get("escalated") and r.get("ok"))
    answers = cache + llm_ok - esc  # un'escalation non e' una risposta in piu'
    return {"by_feature": by_f, "by_model": by_m, "cache_hits": cache, "escalations": esc,
            "cache_pct": round(cache / answers * 100, 1) if answers else 0.0}


@router.get("/status")
async def get_ai_status(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    await lc.ensure_settings()
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    rows = await db.llm_usage.find({"at": {"$gte": since}, "source": {"$ne": "cache"}}, {"_id": 0, "expire_at": 0}).sort("at", -1).to_list(5000)
    errs = [r for r in rows if not r.get("ok")]
    last_ok = await db.llm_usage.find_one({"ok": True, "source": {"$ne": "cache"}}, {"_id": 0, "at": 1, "feature": 1, "model": 1}, sort=[("at", -1)])
    day0 = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    month_eur, budget = await lc.spent_eur(), lc.monthly_budget_eur()
    return {
        "provider": lc.llm_provider(), "model": lc.llm_model() if lc.llm_configured() else None,
        "configured": lc.llm_configured(),
        "keys": {p: _key_info(p) for p in PROVIDERS},
        "model_fast": lc.llm_model("fast"), "model_deep": lc.llm_model("deep"),
        "forced_provider": __import__("os").environ.get("LLM_PROVIDER") or None,
        "max_tokens": lc._max_tokens(), "timeout_s": lc._timeout(),
        "daily_limit": lc.daily_limit(), "calls_today": await lc.calls_today(),
        "last_success": last_ok,
        "calls_24h": len(rows), "errors_24h": len(errs),
        "tokens_24h": {"input": sum(r.get("input_tokens") or 0 for r in rows),
                       "output": sum(r.get("output_tokens") or 0 for r in rows)},
        "by_feature_24h": dict(Counter(r.get("feature") or "?" for r in rows)),
        "recent_errors": [{k: r.get(k) for k in ("at", "feature", "model", "error")} for r in errs[:5]],
        "cost_today_eur": await lc.spent_eur(day0), "cost_month_eur": month_eur,
        "monthly_budget_eur": budget, "budget_pct": round(month_eur / budget * 100, 1) if budget else None,
        "budget_blocked": bool(budget) and month_eur >= budget, "usd_eur": lc.usd_eur(),
        "month": await _costs_month(),
    }


@router.post("/test")
async def test_ai(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    t0 = time.monotonic()
    try:
        reply = await lc.llm_complete("Sei un test di connessione. Rispondi solo con la parola OK.", "Prova",
                                      session_id="ai-test", kind="admin")
        return {"ok": True, "ms": int((time.monotonic() - t0) * 1000), "model": lc.llm_model_label(),
                "reply": (reply or "").strip()[:100]}
    except lc.LLMNotConfigured:
        return {"ok": False, "ms": 0, "model": None, "error": "AI non disponibile: nessuna chiave configurata"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ms": int((time.monotonic() - t0) * 1000), "model": lc.llm_model_label(),
                "error": f"{type(e).__name__}: {str(e)[:200]}"}


@router.post("/key/{provider}")
async def save_key(provider: str, request: Request, current_user: dict = Depends(get_current_user)):
    """Salva e prova: la chiave si salva cifrata SOLO se la prova riesce. Mai restituita."""
    _admin(current_user)
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Provider non supportato")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    key = str(body.get("key") or "").strip() if isinstance(body, dict) else ""  # validata qui: un 422 di Pydantic rimanderebbe indietro la chiave
    if not (8 <= len(key) <= 400) or any(c.isspace() for c in key):
        raise HTTPException(status_code=400, detail="Formato chiave non valido")
    ok, msg, code = await lc.probe_key(provider, key)
    if not ok:
        await _audit(current_user, {"action": "key_rejected", "provider": provider, "http": code})
        detail = ("Chiave rifiutata dal provider (401): non salvata" if code in (401, 403)
                  else f"Prova non riuscita, chiave non salvata: {msg}")
        raise HTTPException(status_code=400, detail=detail)
    from security import security_manager
    now = datetime.now(timezone.utc).isoformat()
    await db.ai_settings.update_one({"_id": "ai"}, {"$set": {
        f"{provider}_key_enc": security_manager.encrypt_credential(key),
        f"{provider}_set_by": current_user.get("email"), f"{provider}_set_at": now}}, upsert=True)
    await lc.refresh_settings()
    await _audit(current_user, {"action": "key_saved", "provider": provider, "last4": key[-4:]})
    return {"ok": True, "message": f"Chiave salvata e verificata ({msg})", "key": _key_info(provider)}


@router.delete("/key/{provider}")
async def delete_key(provider: str, current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Provider non supportato")
    await db.ai_settings.update_one({"_id": "ai"}, {"$unset": {
        f"{provider}_key_enc": "", f"{provider}_set_by": "", f"{provider}_set_at": ""}})
    await lc.refresh_settings()
    await _audit(current_user, {"action": "key_removed", "provider": provider})
    return {"ok": True, "key": _key_info(provider)}


@router.put("/config")
async def save_config(body: ConfigIn, current_user: dict = Depends(get_current_user)):
    """Modello veloce/profondo e limite giornaliero (vuoto = torna al .env/default)."""
    _admin(current_user)
    data = body.model_dump()
    set_, unset = {}, {}
    for f in ("model_fast", "model_deep"):
        v = (data[f] or "").strip()
        if v and not _MODEL_RX.match(v):
            raise HTTPException(status_code=422, detail=f"Nome modello non valido: {f}")
        (set_.__setitem__(f, v) if v else unset.__setitem__(f, ""))
    for f in ("daily_limit", "monthly_budget_eur"):
        if data[f] is None:
            unset[f] = ""
        else:
            set_[f] = data[f]
    upd = {"$set": {**set_, "config_by": current_user.get("email"), "config_at": datetime.now(timezone.utc).isoformat()}}
    if unset:
        upd["$unset"] = unset
    await db.ai_settings.update_one({"_id": "ai"}, upd, upsert=True)
    await lc.refresh_settings()
    await _audit(current_user, {"action": "config_saved", **set_, "reset": list(unset)})
    return {"ok": True, "model_fast": lc.llm_model("fast"), "model_deep": lc.llm_model("deep"), "daily_limit": lc.daily_limit(),
            "monthly_budget_eur": lc.monthly_budget_eur()}
