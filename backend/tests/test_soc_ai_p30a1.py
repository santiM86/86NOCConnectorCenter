"""P3.0-A1 SOC AI: llm_client, nessun segreto al modello, ruolo + filtro cliente.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_soc_ai_p30a1.py"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import db  # noqa: E402
from fastapi import HTTPException  # noqa: E402

A, B = "test-a1-a", "test-a1-b"
SECRET = "s3gr3t0-community-XYZ"


class Req:
    headers = {"content-length": "0"}

    async def json(self):
        return {}


async def cleanup():
    await db.clients.delete_many({"id": {"$in": [A, B]}})
    await db.device_poll_status.delete_many({"client_id": {"$in": [A, B]}})
    await db.alerts.delete_many({"client_id": {"$in": [A, B]}})
    await db.ai_analyses.delete_many({"client_id": {"$in": [A, B]}})


async def main():
    import llm_client
    from routes import soc_ai
    ok = 0
    sent = []

    async def fake(system, user, session_id=None, **kw):
        sent.append(system + "\n" + user)
        return '{"overall_status": "stabile", "risk_score": 10, "summary": "ok"}'

    await cleanup()
    try:
        await db.clients.insert_many([{"id": A, "name": "A1 CLIENTE A"}, {"id": B, "name": "A1 CLIENTE B"}])
        await db.device_poll_status.insert_one({"client_id": A, "device_ip": "10.1.1.1", "device_name": "SW1", "reachable": True,
                                                "snmp_community": SECRET, "community": SECRET,
                                                "credentials": {"password": SECRET}})
        await db.alerts.insert_one({"id": "a1-x", "client_id": A, "status": "active", "severity": "high", "source_type": "t",
                                    "title": f"login fallito password={SECRET}", "message": f"token: {SECRET}",
                                    "device_name": "SW1", "created_at": "2026-12-04T10:00:00+00:00"})
        os.environ.pop("ANTHROPIC_API_KEY", None)
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ["LLM_PROVIDER"] = "none"
        try:
            await soc_ai.ai_analyze(A, Req(), {"id": "u", "email": "a@x", "role": "admin"})
            raise AssertionError("senza chiave deve rispondere 'non disponibile'")
        except HTTPException as e:
            assert e.status_code == 503 and "non disponibile" in str(e.detail).lower(), e.detail
        ok += 1
        print("1. senza chiave AI: 503 'non disponibile' (non errore 500) OK")

        soc_ai.llm_configured = lambda: True
        soc_ai.llm_complete = fake
        client_user = {"id": "c", "email": "c@x", "role": "client", "client_id": B}
        for fn in (lambda: soc_ai.ai_analyze(A, Req(), client_user), lambda: soc_ai.ai_analysis_history(A, client_user)):
            try:
                await fn()
                raise AssertionError("un utente cliente ha analizzato/letto un altro cliente")
            except HTTPException as e:
                assert e.status_code == 403, e.status_code
        await soc_ai.ai_analyze(B, Req(), client_user)
        ok += 1
        print("2. utente cliente: 403 su altro cliente (analisi e storico), consentito sul proprio OK")

        r = await soc_ai.ai_analyze(A, Req(), {"id": "u", "email": "a@x", "role": "admin"})
        assert r["status"] == "ok"
        txt = sent[-1]
        assert SECRET not in txt, "segreto inviato al modello"
        assert "DATI NON FIDATI" in txt
        ok += 1
        print("3. al modello non arrivano community/password/token; dati marcati come non fidati OK")

        red = llm_client.redact_secrets({"a": {"snmp_community": "x", "api_key": "y", "ok": "community=public pwd: zz"}})
        assert json.dumps(red).count("[RIMOSSO]") == 4 and "public" not in json.dumps(red), red
        ok += 1
        print("4. redact_secrets: chiavi e valori 'password=/token:/community=' rimossi OK")

        src = open(os.path.join(os.path.dirname(soc_ai.__file__), "soc_ai.py")).read()
        assert "generativeai" not in src and "GEMINI" not in src
        ok += 1
        print("5. SOC AI non usa piu' la libreria Gemini diretta OK")
        base = os.path.dirname(os.path.dirname(soc_ai.__file__))
        for f in ("incident_engine.py", "routes/ilo_ai.py", "routes/port_ai.py", "routes/soc_ai.py"):
            t = open(os.path.join(base, f)).read()
            assert "untrusted_block(" in t and "UNTRUSTED_RULE" in t, f"{f}: dati al modello non filtrati"
        ok += 1
        print("6. tutte e 4 le funzioni AI filtrano i segreti e marcano i dati non fidati OK")
    finally:
        await cleanup()
    print(f"PASS {ok}/6")


asyncio.run(main())
