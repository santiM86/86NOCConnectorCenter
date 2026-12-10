"""Note dei tecnici dal dettaglio alert (POST /api/alerts/{id}/notes): stessa raccolta delle note Telegram,
audit, permessi, limiti; se l'alert ha una scheda Telegram la nota compare anche lì.
Esegui: cd backend && python tests/test_alert_notes_ui.py"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi import HTTPException  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import telegram_notifier as tn  # noqa: E402

TDB = "argus_alert_notes_test"
USER = {"id": "u1", "name": "Marco", "email": "m@x.it", "role": "operator"}
EDITS = []


async def fake_edit(db_, chat_id, message_id, text, reply_markup=None, token=None):
    EDITS.append(text)
    return True


async def expect(code, coro):
    try:
        await coro
    except HTTPException as e:
        assert e.status_code == code, (e.status_code, e.detail)
        return
    raise AssertionError(f"atteso {code}")


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(TDB)
    db = client[TDB]
    from routes import alerts as ra
    from deps import audit_logger
    ra.db = db
    audit_logger.db = db
    tn.edit_telegram_message = fake_edit
    await db.alerts.insert_many([{"id": "al1", "title": "x", "status": "active", "notes": [
        {"id": "t1", "text": "da Telegram", "by": "Luca", "at": "2026-12-10T08:00:00+00:00", "via": "telegram"}]},
        {"id": "al2", "title": "y", "status": "active"}])
    await db.telegram_messages.insert_one({"id": "m1", "chat_id": "100", "message_id": 5, "kind": "alert", "alert_ids": ["al2"],
                                           "items": [{"id": "al2", "state": "active"}], "base_text": "scheda",
                                           "status_lines": [], "sent_at": "2026-12-10T08:00:00+00:00", "deleted": False})
    out = await ra.add_alert_note("al1", {"text": "Sostituito il cavo"}, current_user=USER)
    assert [n["text"] for n in out["notes"]] == ["da Telegram", "Sostituito il cavo"] and out["notes"][1]["via"] == "argus"
    assert out["notes"][1]["by"] == "Marco"
    assert await db.audit_logs.count_documents({"resource_id": "al1", "details.action": "note", "details.via": "argus"}) == 1
    print("1. nota da ARGUS nella stessa raccolta delle note Telegram, con autore e audit OK")
    await ra.add_alert_note("al2", {"text": "Chiamato il referente"}, current_user=USER)
    assert "📝 <b>Marco</b>: Chiamato il referente" in EDITS[-1]
    print("2. alert con scheda Telegram: la nota compare anche sulla scheda OK")
    await expect(400, ra.add_alert_note("al1", {"text": "  "}, current_user=USER))
    await expect(400, ra.add_alert_note("al1", {"text": "x" * 2001}, current_user=USER))
    await expect(404, ra.add_alert_note("nope", {"text": "ok"}, current_user=USER))
    await expect(403, ra.add_alert_note("al1", {"text": "ok"}, current_user={**USER, "role": "viewer"}))
    print("3. nota vuota/troppo lunga 400, alert inesistente 404, utente in sola lettura 403 OK")
    await client.drop_database(TDB)
    print("PASS 3/3")


asyncio.run(main())
