import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P0.4 email: niente invii finti. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_email_real_p04.py"""
import asyncio
import os
import sys
import uuid

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402
from notifications import NotificationService, NotificationPriority  # noqa: E402

POSTS = []


class Resp:
    def __init__(self, code):
        self.status_code, self.text = code, "x"


def client_factory(code):
    class C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            POSTS.append(json["personalizations"][0]["to"][0]["email"])
            return Resp(code)
    return C


async def main():
    import notifications
    ok = 0
    saved = {k: os.environ.get(k) for k in ("SENDGRID_API_KEY", "SENDER_EMAIL")}
    try:
        os.environ.pop("SENDGRID_API_KEY", None)
        r = await NotificationService(db)._send_email("T", "M", ["a@x.it"], NotificationPriority.CRITICAL)
        assert r["success"] is False and r["error"] == "email_not_configured", r
        ok += 1
        print("1. senza SENDGRID_API_KEY → invio FALLITO (non piu' 'inviato' finto) OK")

        os.environ["SENDGRID_API_KEY"], os.environ["SENDER_EMAIL"] = "k", "noc@86bit.it"
        svc = NotificationService(db)
        r = await svc._send_email("T", "M", [], NotificationPriority.CRITICAL)
        assert r["success"] is False and r["error"] == "no_recipients", r
        notifications.httpx.AsyncClient = client_factory(401)
        r = await svc._send_email("T", "M", ["a@x.it"], NotificationPriority.CRITICAL)
        assert r["success"] is False and r["failed"] == ["a@x.it"], r
        notifications.httpx.AsyncClient = client_factory(202)
        r = await svc._send_email("T", "M", ["a@x.it", "b@x.it"], NotificationPriority.CRITICAL)
        assert r["success"] is True and r["sent"] == ["a@x.it", "b@x.it"], r
        ok += 1
        print("2. nessun destinatario / SendGrid rifiuta → fallito; SendGrid 202 → inviato OK")

        os.environ.pop("SENDER_EMAIL", None)
        r = await NotificationService(db)._send_email("T", "M", ["a@x.it"], NotificationPriority.CRITICAL)
        assert r["success"] is False and r["error"] == "email_not_configured", r
        ok += 1
        print("3. mittente SENDER_EMAIL mancante → fallito OK")

        uid = f"test-p04-{uuid.uuid4().hex[:6]}"
        await db.users.insert_one({"id": uid, "email": f"{uid}@x.it", "role": "admin", "is_active": True})
        await db.users.insert_one({"id": uid + "-off", "email": f"{uid}-off@x.it", "role": "admin", "is_active": False})
        rec = await NotificationService(db).admin_recipients()
        assert f"{uid}@x.it" in rec and f"{uid}-off@x.it" not in rec, rec
        await db.users.delete_many({"id": {"$regex": f"^{uid}"}})
        ok += 1
        print("4. destinatari = admin attivi OK")

        import connector_watchdog
        src = open(connector_watchdog.__file__).read()
        assert src.count("recipients=await self.notification_service.admin_recipients()") == 2
        ok += 1
        print("5. watchdog connettori e Agent passano i destinatari OK")

        import engine_heartbeat
        os.environ["SENDGRID_API_KEY"], os.environ["SENDER_EMAIL"] = "", ""
        st = await engine_heartbeat.status(db)
        assert st["email_configured"] is False
        ok += 1
        print("6. stato Alert Guard espone email non configurata OK")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print(f"PASS {ok}/6")


asyncio.run(main())
