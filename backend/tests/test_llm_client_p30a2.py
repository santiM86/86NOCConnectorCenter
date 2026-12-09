"""P3.0-A2 llm_client robusto: niente Emergent, retry 429/5xx, registro uso, limite giornaliero, Stato AI.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_llm_client_p30a2.py"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402


class Err(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.status_code = code


async def main():
    import llm_client as lc
    ok = 0
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_PROVIDER", "LLM_MODEL"):
        os.environ.pop(k, None)
    os.environ["EMERGENT_LLM_KEY"] = "x"
    assert lc.llm_provider() is None, "la chiave Emergent non deve piu' attivare l'AI"
    assert "emergentintegrations" not in open(lc.__file__).read()
    ok += 1
    print("1. chiave Emergent ignorata, nessun emergentintegrations OK")

    os.environ["OPENAI_API_KEY"] = "sk-test"
    assert lc.llm_model() == "gpt-5.5", lc.llm_model()
    ok += 1
    print("2. default OpenAI gpt-5.5 (LLM_MODEL lo sovrascrive) OK")

    await db.llm_usage.delete_many({"feature": "p30a2-test"})
    lc.RETRY_DELAYS = (0, 0)
    calls = []

    async def flaky(provider, model, system, user):
        calls.append(1)
        if len(calls) == 1:
            raise Err(429)
        return "OK", 12, 3

    lc._call = flaky
    out = await lc.llm_complete("s", "u", session_id="p30a2-test-1")
    assert out == "OK" and len(calls) == 2
    ok += 1
    print("3. 429 -> nuovo tentativo -> OK")

    async def bad(provider, model, system, user):
        calls.append(1)
        raise Err(400)

    calls.clear()
    lc._call = bad
    try:
        await lc.llm_complete("s", "u", session_id="p30a2-test-2")
        raise AssertionError("400 deve fallire")
    except Err:
        pass
    assert len(calls) == 1, "400 non va ritentato"
    ok += 1
    print("4. 400 -> nessun nuovo tentativo OK")

    u = await db.llm_usage.find({"feature": "p30a2-test"}, {"_id": 0}).to_list(10)
    assert any(x["ok"] and x["input_tokens"] == 12 and x["output_tokens"] == 3 for x in u), u
    assert any(not x["ok"] and "400" in (x.get("error") or "") for x in u), u
    ok += 1
    print("5. registro uso: chiamate, token ed errori salvati OK")

    os.environ["LLM_DAILY_LIMIT"] = "1"
    calls.clear()
    lc._call = flaky
    try:
        await lc.llm_complete("s", "u", session_id="p30a2-test-3")
        raise AssertionError("limite giornaliero ignorato")
    except lc.LLMLimitReached:
        pass
    assert not calls
    os.environ.pop("LLM_DAILY_LIMIT")
    ok += 1
    print("6. limite giornaliero raggiunto: nessuna chiamata al modello OK")

    from routes import ai_status
    st = await ai_status.get_ai_status({"role": "admin"})
    assert st["provider"] == "openai" and not st["keys"]["anthropic"]["configured"] and st["keys"]["openai"]["source"] == "env"
    assert "sk-test" not in str(st) and st["calls_24h"] >= 2 and st["errors_24h"] >= 1
    ok += 1
    print("7. Stato AI: provider, chiavi si'/no (mai il valore), chiamate ed errori 24h OK")
    await db.llm_usage.delete_many({"feature": "p30a2-test"})
    print(f"PASS {ok}/7")


asyncio.run(main())
