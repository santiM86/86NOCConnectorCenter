"""P3.2 chiave AI da ARGUS: cifrata, mai restituita ne' nei log, solo admin, chiave rifiutata non salvata.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_ai_key_p32.py"""
import asyncio
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi import HTTPException  # noqa: E402

import llm_client as lc  # noqa: E402
from database import db  # noqa: E402
from routes import ai_status as ai  # noqa: E402

GOOD = "sk-ant-api03-GOODKEY-p32test-9f3A"
BAD = "sk-ant-api03-BADKEY-p32test-7x1Z"
ENV = "sk-ant-env-p32test-ENVK"
ADMIN = {"id": "p32-admin", "email": "p32@test.it", "role": "admin"}
TECH = {"id": "p32-tech", "email": "tech@test.it", "role": "technician"}

seen_logs: list = []


class Cap(logging.Handler):
    def emit(self, r):
        seen_logs.append(r.getMessage())


class Err(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.status_code = code


class Req:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


used_keys: list = []


async def fake_call(provider, model, system, user, key=None, max_tokens=None):
    k = key or lc.api_key(provider)
    used_keys.append(k)
    if k == BAD:
        raise Err(401, f"authentication_error: invalid x-api-key {k}")
    return "OK", 5, 1


async def main():
    logging.getLogger().addHandler(Cap())
    logging.getLogger().setLevel(logging.DEBUG)
    saved = await db.ai_settings.find_one({"_id": "ai"})
    await db.ai_settings.delete_one({"_id": "ai"})
    for k in ("OPENAI_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "LLM_MODEL_FAST", "LLM_MODEL_DEEP"):
        os.environ.pop(k, None)
    os.environ["ANTHROPIC_API_KEY"] = ENV
    lc._call = fake_call
    await lc.refresh_settings()
    outs = []
    ok = 0

    # 1. non admin -> 403 su tutto
    for coro in (ai.get_ai_status(TECH), ai.save_key("anthropic", Req({"key": GOOD}), TECH),
                 ai.delete_key("anthropic", TECH), ai.save_config(ai.ConfigIn(daily_limit=5), TECH)):
        try:
            await coro
            raise AssertionError("non admin deve ricevere 403")
        except HTTPException as e:
            assert e.status_code == 403
    ok += 1
    print("1. utente non admin -> 403 OK")

    # 2. chiave rifiutata (401): non salvata, errore senza chiave
    try:
        await ai.save_key("anthropic", Req({"key": BAD}), ADMIN)
        raise AssertionError("chiave rifiutata non deve essere salvata")
    except HTTPException as e:
        assert e.status_code == 400 and "rifiutata" in e.detail, e.detail
        outs.append(e.detail)
    doc = await db.ai_settings.find_one({"_id": "ai"}) or {}
    assert "anthropic_key_enc" not in doc and lc.key_source("anthropic") == "env"
    ok += 1
    print("2. chiave rifiutata -> non salvata OK")

    # 3. chiave buona: salvata cifrata, la pagina mostra solo ultimi 4 + chi/quando
    r = await ai.save_key("anthropic", Req({"key": GOOD}), ADMIN)
    outs.append(r)
    doc = await db.ai_settings.find_one({"_id": "ai"})
    assert doc["anthropic_key_enc"] != GOOD and GOOD not in json.dumps(doc, default=str)
    st = await ai.get_ai_status(ADMIN)
    outs.append(st)
    ki = st["keys"]["anthropic"]
    assert ki["source"] == "argus" and ki["last4"] == GOOD[-4:] and ki["set_by"] == ADMIN["email"] and ki["set_at"], ki
    ok += 1
    print("3. salvata cifrata, stato mostra solo ultimi 4 caratteri OK")

    # 4. senza riavvio: le chiamate usano la chiave ARGUS prima del .env
    used_keys.clear()
    await lc.llm_complete("s", "u", session_id="p32-test")
    assert used_keys == [GOOD], used_keys
    ok += 1
    print("4. llm_client usa subito la chiave ARGUS (prima del .env) OK")

    # 5. rimuovi -> torna al .env
    outs.append(await ai.delete_key("anthropic", ADMIN))
    used_keys.clear()
    await lc.llm_complete("s", "u", session_id="p32-test")
    assert used_keys == [ENV] and lc.key_source("anthropic") == "env"
    ok += 1
    print("5. rimossa -> torna alla chiave del .env OK")

    # 6. modelli e limite giornaliero da configurazione
    outs.append(await ai.save_config(ai.ConfigIn(model_fast="claude-haiku-5-5", model_deep="claude-opus-x", daily_limit=42), ADMIN))
    assert lc.llm_model("fast") == "claude-haiku-5-5" and lc.llm_model("deep") == "claude-opus-x" and lc.daily_limit() == 42
    try:
        await ai.save_config(ai.ConfigIn(model_fast="bad model; drop"), ADMIN)
        raise AssertionError("modello non valido")
    except HTTPException as e:
        assert e.status_code == 422
    outs.append(await ai.save_config(ai.ConfigIn(), ADMIN))
    assert lc.llm_model("deep") == "claude-sonnet-5-5" and lc.llm_model("fast") == "claude-haiku-5-5"
    ok += 1
    print("6. modelli veloce/profondo e limite giornaliero configurabili OK")

    # 7. la chiave non compare in risposte, log, audit, llm_usage; audit registra le modifiche
    audits = await db.audit_logs.find({"action": "ai_settings_change", "user_email": ADMIN["email"]}, {"_id": 0}).to_list(50)
    acts = {a["details"]["action"] for a in audits}
    assert {"key_rejected", "key_saved", "key_removed", "config_saved"} <= acts, acts
    usage = await db.llm_usage.find({"feature": {"$in": ["ai-key-test", "p32"]}}, {"_id": 0}).to_list(50)
    blob = json.dumps([outs, audits, usage, seen_logs], default=str)
    for k in (GOOD, BAD):
        assert k not in blob, "chiave trovata in risposta/log/audit"
    ok += 1
    print("7. chiave mai in risposte, log, audit; modifiche registrate in audit OK")

    await db.audit_logs.delete_many({"user_email": ADMIN["email"]})
    await db.llm_usage.delete_many({"feature": {"$in": ["ai-key-test", "p32"]}})
    await db.ai_settings.delete_one({"_id": "ai"})
    if saved:
        await db.ai_settings.insert_one(saved)
    print(f"PASS {ok}/7")


asyncio.run(main())
