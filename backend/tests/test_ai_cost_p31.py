"""P3.1-1 AI a costo minimo: livelli Haiku/Sonnet con una escalation, costo in llm_usage, budget mensile
(Telegram 80%, blocco al 100% tranne admin), cache impronta incidenti 24 h, avviso chiave rifiutata/credito (max 1 ogni 6 h).
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_ai_cost_p31.py"""
import asyncio
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import llm_client as lc  # noqa: E402
import telegram_notifier  # noqa: E402
from database import db  # noqa: E402

FAST, DEEP = "claude-haiku-5-5", "claude-sonnet-5-5"
CID = "p31-test-client"
sent: list = []
calls: list = []
replies: list = []


async def fake_send(_db, text, *a, **k):
    sent.append(text)
    return {"success": True}


class Err(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.status_code = code


async def fake_call(provider, model, system, user, key=None, max_tokens=None):
    calls.append({"model": model, "max_tokens": max_tokens, "user_len": len(user)})
    r = replies.pop(0)
    if isinstance(r, Exception):
        raise r
    return r, 8000, 600, 2000, 0


async def drain():
    while lc._tasks:
        await asyncio.gather(*list(lc._tasks), return_exceptions=True)


def J(**k):
    return json.dumps({"headline": "h", "summary": "s", "actions": [], **k})


async def cleanup():
    await db.llm_usage.delete_many({"feature": {"$regex": "^(p31|incident)"}})
    await db.ai_cache.delete_many({"feature": "incident"})
    await db.incidents.delete_many({"client_id": CID})
    await db.alerts.delete_many({"client_id": CID})
    await db.ai_alerts.delete_many({})


async def main():
    os.environ["ANTHROPIC_API_KEY"] = "sk-ant-p31-test-key-0000"
    for k in ("OPENAI_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "LLM_MODEL_FAST", "LLM_MODEL_DEEP", "LLM_DAILY_LIMIT"):
        os.environ.pop(k, None)
    lc._settings.update(doc={}, keys={}, at=float("inf"))  # niente rilettura da DB durante il test
    lc._call = fake_call
    telegram_notifier.send_telegram_text = fake_send
    await cleanup()
    ok = 0

    # 1. Haiku sicuro -> nessuna escalation; costo salvato in llm_usage
    calls.clear(); replies[:] = [J(confidence=0.9)]
    d, meta = await lc.llm_json("sys", "u", session_id="p31-a-1")
    assert [c["model"] for c in calls] == [FAST] and not meta["escalated"] and calls[0]["max_tokens"] == 600
    u = await db.llm_usage.find_one({"feature": "p31-a"}, sort=[("at", -1)])
    assert abs(u["cost_eur"] - lc.cost_eur(FAST, 8000, 600, 2000)) < 1e-9 and u["cost_eur"] > 0 and u["tier"] == "fast"
    ok += 1
    print(f"1. Haiku sicuro: 1 chiamata, costo {u['cost_eur']:.5f} EUR salvato OK")

    # 2. confidence bassa -> UNA escalation a Sonnet (anche se Sonnet e' incerto, non si ripete)
    calls.clear(); replies[:] = [J(confidence=0.3), J(confidence=0.4)]
    d, meta = await lc.llm_json("sys", "u", session_id="p31-b-1")
    assert [c["model"] for c in calls] == [FAST, DEEP] and meta["escalated"] and meta["reason"] == "confidence_bassa"
    assert calls[1]["max_tokens"] == 1500
    ok += 1
    print("2. confidence bassa -> una sola escalation a Sonnet OK")

    # 3. JSON non valido -> escalation
    calls.clear(); replies[:] = ["non e' json", J(confidence=0.8)]
    d, meta = await lc.llm_json("sys", "u", session_id="p31-c-1")
    assert [c["model"] for c in calls] == [FAST, DEEP] and meta["reason"] == "json_non_valido" and d["confidence"] == 0.8
    ok += 1
    print("3. JSON non valido -> escalation OK")

    # 4. input snello: mai oltre il tetto
    calls.clear(); replies[:] = [J(confidence=0.9)]
    await lc.llm_json("sys", "x" * 200_000, session_id="p31-d-1", max_input_tokens=8000)
    assert calls[0]["user_len"] <= 8000 * lc.CHARS_PER_TOKEN
    ok += 1
    print("4. input tagliato sotto il tetto di 8.000 token OK")

    # 5. incidente: auto Haiku, stessa impronta entro 24 h = nessuna chiamata; manuale = Sonnet
    import incident_engine as ie
    now = "2026-12-09T20:00:00+00:00"
    for i in range(2):
        aid = [f"p31-al-{i}-{n}" for n in range(3)]
        await db.alerts.insert_many([{"id": a, "client_id": CID, "device_ip": "10.1.1.1", "severity": "high", "source_type": "snmp_down",
                                      "title": f"Interfaccia Gi0/{n} giu' alle 1{i}:0{n}", "message": "m", "created_at": now} for n, a in enumerate(aid)])
        await db.incidents.insert_one({"id": f"p31-inc-{i}", "client_id": CID, "auto_entity": "10.1.1.1", "alert_ids": aid,
                                       "priority": "high", "status": "open", "title": "t", "timeline": []})
    calls.clear(); replies[:] = [J(confidence=0.9, verdict="probabile")]
    inv1 = await ie.investigate("p31-inc-0", "ARGUS (auto)", auto=True)
    inv2 = await ie.investigate("p31-inc-1", "ARGUS (auto)", auto=True)
    assert [c["model"] for c in calls] == [FAST] and inv1["model"] == FAST and "cache" in inv2["by"], (calls, inv2["by"])
    calls.clear(); replies[:] = [J(confidence=0.9)]
    inv3 = await ie.investigate("p31-inc-1", "admin@x.it", kind="admin")
    assert [c["model"] for c in calls] == [DEEP] and inv3["model"] == DEEP
    ok += 1
    print("5. incidente: auto Haiku, seconda impronta uguale da cache, manuale Sonnet OK")

    # 6. budget: 80% -> Telegram una volta; 100% -> ferme auto/manuali, passa admin; avviso una volta
    await drain(); sent.clear()
    from datetime import datetime, timezone
    spent = await lc.spent_eur()
    await db.llm_usage.insert_one({"feature": "p31-seed", "at": datetime.now(timezone.utc).isoformat(), "ok": True,
                                   "cost_eur": 0.85 - spent, "source": "cache"})
    lc._settings["doc"]["monthly_budget_eur"] = 1.0  # siamo all'85%
    replies[:] = [J(confidence=0.9)]
    await lc.llm_complete("s", "u", session_id="p31-e-1", kind="auto")
    await drain()
    replies[:] = [J(confidence=0.9)]
    await lc.llm_complete("s", "u", session_id="p31-e-2", kind="auto")
    await drain()
    assert len([t for t in sent if "80%" in t]) == 1, sent
    lc._settings["doc"]["monthly_budget_eur"] = (await lc.spent_eur()) * 0.99
    for kind in ("auto", "manual"):
        try:
            await lc.llm_complete("s", "u", session_id="p31-f-1", kind=kind)
            raise AssertionError(f"{kind}: budget ignorato")
        except lc.LLMBudgetExceeded:
            pass
    replies[:] = [J(confidence=0.9), J(confidence=0.9)]
    await lc.llm_complete("s", "u", session_id="p31-f-2", kind="admin")
    await drain()
    await lc.llm_complete("s", "u", session_id="p31-f-3", kind="admin")
    await drain()
    assert len([t for t in sent if "esaurito" in t]) == 1, sent
    lc._settings["doc"].pop("monthly_budget_eur")
    ok += 1
    print("6. budget: avviso 80% una volta, al 100% ferme auto/manuali, admin passa, avviso una volta OK")

    # 7. chiave rifiutata / credito esaurito: Telegram al massimo una volta ogni 6 h
    sent.clear()
    replies[:] = [Err(401, "invalid x-api-key"), Err(400, "Your credit balance is too low")]
    for _ in range(2):
        try:
            await lc.llm_complete("s", "u", session_id="p31-g-1", kind="auto")
        except Err:
            pass
        await drain()
    assert len(sent) == 1 and "rifiutata" in sent[0], sent
    assert lc._account_problem(Err(400, "Your credit balance is too low")) == "credito AI esaurito"
    ok += 1
    print("7. chiave rifiutata/credito esaurito: un solo avviso Telegram in 6 h OK")

    # 8. Stato AI: costo mese, per funzione/modello, cache %, escalation
    from routes import ai_status
    st = await ai_status.get_ai_status({"role": "admin"})
    m = st["month"]
    assert st["cost_month_eur"] > 0 and m["by_model"].get(FAST, 0) > 0 and m["by_model"].get(DEEP, 0) > 0
    assert m["cache_hits"] >= 1 and m["escalations"] >= 2 and m["cache_pct"] > 0 and st["monthly_budget_eur"] == 30
    ok += 1
    print(f"8. Stato AI: mese {st['cost_month_eur']:.4f} EUR, cache {m['cache_pct']}%, escalation {m['escalations']} OK")

    await cleanup()
    print(f"PASS {ok}/8")


asyncio.run(main())
