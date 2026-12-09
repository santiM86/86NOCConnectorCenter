"""P3.0-A2 Stato AI (solo admin): provider/modello, chiavi presenti si'/no, uso e errori 24h, Prova AI."""
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException

import llm_client as lc
from database import db
from deps import get_current_user

router = APIRouter(prefix="/api/admin/ai", tags=["ai-status"])


def _admin(user: dict) -> None:
    if user.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Accesso riservato agli amministratori")


@router.get("/status")
async def get_ai_status(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    rows = await db.llm_usage.find({"at": {"$gte": since}}, {"_id": 0, "expire_at": 0}).sort("at", -1).to_list(5000)
    errs = [r for r in rows if not r.get("ok")]
    last_ok = await db.llm_usage.find_one({"ok": True}, {"_id": 0, "at": 1, "feature": 1, "model": 1}, sort=[("at", -1)])
    return {
        "provider": lc.llm_provider(), "model": lc.llm_model() if lc.llm_configured() else None,
        "configured": lc.llm_configured(),
        "keys": {"anthropic": bool(os.environ.get("ANTHROPIC_API_KEY")), "openai": bool(os.environ.get("OPENAI_API_KEY"))},
        "forced_provider": os.environ.get("LLM_PROVIDER") or None,
        "max_tokens": lc._max_tokens(), "timeout_s": lc._timeout(),
        "daily_limit": lc.daily_limit(), "calls_today": await lc.calls_today(),
        "last_success": last_ok,
        "calls_24h": len(rows), "errors_24h": len(errs),
        "tokens_24h": {"input": sum(r.get("input_tokens") or 0 for r in rows),
                       "output": sum(r.get("output_tokens") or 0 for r in rows)},
        "by_feature_24h": dict(Counter(r.get("feature") or "?" for r in rows)),
        "recent_errors": [{k: r.get(k) for k in ("at", "feature", "model", "error")} for r in errs[:5]],
    }


@router.post("/test")
async def test_ai(current_user: dict = Depends(get_current_user)):
    _admin(current_user)
    t0 = time.monotonic()
    try:
        reply = await lc.llm_complete("Sei un test di connessione. Rispondi solo con la parola OK.", "Prova",
                                      session_id="ai-test")
        return {"ok": True, "ms": int((time.monotonic() - t0) * 1000), "model": lc.llm_model_label(),
                "reply": (reply or "").strip()[:100]}
    except lc.LLMNotConfigured:
        return {"ok": False, "ms": 0, "model": None, "error": "AI non disponibile: nessuna chiave configurata"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ms": int((time.monotonic() - t0) * 1000), "model": lc.llm_model_label(),
                "error": f"{type(e).__name__}: {str(e)[:200]}"}
