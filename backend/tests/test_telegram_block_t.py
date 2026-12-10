"""BLOCCO T: alert Telegram da NOC. Snapshot del testo per famiglia (lunghezza, HTML, escape),
filo (risolto/escalation in risposta, modifica con lo stato), pulsanti con utenti associati/non associati,
raggruppamento per cliente entro 2 min, silenzia 1h, ore silenziose solo per le gravità scelte, riepilogo.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_telegram_block_t.py
Aggiorna gli snapshot (dopo averli riletti): UPDATE_SNAPSHOTS=1 python tests/test_telegram_block_t.py"""
import asyncio
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import telegram_cards as tc  # noqa: E402
import telegram_notifier as tn  # noqa: E402
import telegram_samples as ts  # noqa: E402
import telegram_threads as tt  # noqa: E402

TDB = "argus_block_t_test"
NOW = datetime(2026, 12, 10, 8, 17, tzinfo=timezone.utc)
SNAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshots", "telegram")
BASE = "https://argus.example.it"
SENT, EDITS, CALLS = [], [], []
_TG_TAGS = {"b", "i", "s", "a", "code", "pre", "u"}


class _Check(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.bad = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in _TG_TAGS:
            self.bad.append(tag)
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.bad.append("/" + tag)


def html_ok(text: str) -> bool:
    p = _Check()
    p.feed(text)
    p.close()
    return not p.bad and not p.stack


async def fake_send(db_, text, chat_id=None, token=None, parse_mode="HTML", reply_to=None, reply_markup=None):
    SENT.append({"text": text, "chat_id": chat_id, "reply_to": reply_to, "markup": reply_markup})
    return {"success": True, "message_id": 1000 + len(SENT), "chat_id": chat_id or "100"}


async def fake_edit(db_, chat_id, message_id, text, reply_markup=None, token=None):
    EDITS.append({"chat_id": chat_id, "message_id": message_id, "text": text, "markup": reply_markup})
    return True


async def fake_call(db_, method, payload, token=None):
    CALLS.append((method, payload))
    return {"ok": True}


def snapshots() -> int:
    tc._clock = lambda: NOW
    os.makedirs(SNAP, exist_ok=True)
    update = os.environ.get("UPDATE_SNAPSHOTS") == "1"
    for kind in ts.LABELS:
        text = ts.text(kind, BASE, NOW)
        assert len(text) < 4096, (kind, len(text))
        assert html_ok(text), f"HTML non valido in {kind}"
        assert not re.search(r"\b[a-z]+_[a-z_]+\b", re.sub(r'href="[^"]*"', "", text)), f"nome interno in {kind}"
        assert "{" not in text and "Traceback" not in text, kind
        path = os.path.join(SNAP, f"{kind}.txt")
        if update or not os.path.exists(path):
            open(path, "w").write(text + "\n")
        assert open(path).read() == text + "\n", f"snapshot diverso: {kind}"
    sec = ts.text("security", BASE, NOW)
    assert "&lt;script&gt;" in sec and "<script>" not in sec, "escape"
    group = ts.text("group", BASE, NOW)
    rows = [ln for ln in group.splitlines() if ln.startswith("• ")]
    assert rows[0].startswith("• Firewall") and "7 dispositivi giù" in group.splitlines()[0]
    big = tc.fmt_group("X" * 300, [{**i, "title": "y" * 500} for i in ts.group_items(NOW)] * 5, BASE, "c", "g")
    assert len(big) < 4096 and html_ok(big)
    print(f"1. snapshot {len(ts.LABELS)} famiglie: < 4096, HTML valido, escape, niente nomi interni OK")
    return 1


async def lifecycle(db) -> int:
    from routes import telegram_bot as tb
    from deps import audit_logger
    tb.db = db
    audit_logger.db = db
    tn.send_telegram_text, tn.edit_telegram_message, tn.bot_call = fake_send, fake_edit, fake_call
    tc._clock = lambda: datetime.now(timezone.utc)
    now = datetime.now(timezone.utc)
    cfg = {"telegram_chat_id": "100", "telegram_routes": {"low": "200"}, "telegram_bot_token": "x"}
    await db.telegram_bot_config.insert_one({"_id": "global", "public_url": BASE,
                                             "user_map": [{"tg_id": "555", "user_id": "u1"}]})
    await db.users.insert_one({"id": "u1", "name": "Marco", "email": "m@x.it", "role": "admin"})
    await db.managed_devices.insert_one({"client_id": "c1", "ip": "10.0.0.5", "device_type": "server"})
    a1 = {"id": "a1000000-0000-0000-0000-000000000001", "client_id": "c1", "client_name": "Galvan", "severity": "critical",
          "source_type": "corr_server_down", "title": "CRITICO: SRV-DC01 — SERVER DOWN", "device_name": "SRV-DC01",
          "device_ip": "10.0.0.5", "status": "active", "created_at": (now - timedelta(minutes=6)).isoformat()}
    a2 = {**a1, "id": "a2000000-0000-0000-0000-000000000002", "device_name": "FW-SEDE", "device_ip": "10.0.0.1",
          "device_type": "firewall", "source_type": "corr_site_isolated"}
    await db.alerts.insert_many([dict(a1), dict(a2)])

    res = await tt.send_alert(db, cfg, a1, "Galvan")
    first = SENT[-1]
    assert res["success"] and "Domain controller SRV-DC01 non risponde" in first["text"] and first["chat_id"] == "100"
    kb = first["markup"]["inline_keyboard"]
    assert kb[0][0]["callback_data"] == f"ack:a:{a1['id']}" and kb[1][0]["url"].endswith(f"/alerts/{a1['id']}")
    n_sent = len(SENT)
    res2 = await tt.send_alert(db, cfg, a2, "Galvan")
    assert res2.get("merged") and len(SENT) == n_sent, "entro 2 min: stesso messaggio, nessun invio nuovo"
    assert "2 dispositivi giù" in EDITS[-1]["text"] and EDITS[-1]["text"].index("FW-SEDE") < EDITS[-1]["text"].index("SRV-DC01")
    print("2. scheda con pulsanti; secondo alert dello stesso cliente entro 2 min unito al gruppo (firewall prima) OK")

    await tb._callback({"id": "cb1", "from": {"id": 999, "first_name": "Ignoto"}, "data": f"ack:a:{a1['id']}"})
    assert CALLS[-1][0] == "answerCallbackQuery" and CALLS[-1][1]["show_alert"] is True
    assert (await db.alerts.find_one({"id": a1["id"]}))["status"] == "active"
    assert (await tt.bot_config(db))["unmapped_seen"][0]["tg_id"] == "999"
    m = await tt.find_thread(db, a1["id"])
    await tb._callback({"id": "cb2", "from": {"id": 555}, "data": f"ack:g:{m['id']}"})
    acked = await db.alerts.find({"acknowledged_by": "Marco"}).to_list(10)
    assert len(acked) == 2 and "Preso in carico da <b>Marco</b>" in EDITS[-1]["text"]
    audits = await db.audit_logs.find({"details.via": "telegram"}).to_list(10)
    assert len(audits) == 2 and {x["success"] for x in audits} == {True, False}
    print("3. pulsante 'Prendo io': non associato rifiutato; associato prende in carico il gruppo; audit OK")

    await tt.on_escalation(db, a1, 15)
    assert SENT[-1]["reply_to"] == m["message_id"]
    assert "ESCALATION livello 2" in SENT[-1]["text"] and "15 min" in SENT[-1]["text"]
    a1r = {**a1, "status": "resolved", "resolved_at": now.isoformat()}
    await tt.on_recovery(db, cfg, a1r)
    assert SENT[-1]["reply_to"] == m["message_id"] and SENT[-1]["text"].startswith("🟢 RISOLTO · <b>Galvan</b> · SRV-DC01 – giù per 6 min")
    assert "<s>" in EDITS[-1]["text"] and "Risolto alle" in EDITS[-1]["text"]
    print("4. escalation e risolto come risposta al messaggio originale; originale modificato con lo stato OK")

    await tb._callback({"id": "cb3", "from": {"id": 555}, "data": f"mute:a:{a2['id']}"})
    a3 = {**a2, "id": "a3000000-0000-0000-0000-000000000003", "title": "di nuovo giù"}
    n_sent = len(SENT)
    assert (await tt.send_alert(db, cfg, a3, "Galvan"))["error"] == "muted" and len(SENT) == n_sent
    other = {**a1, "id": "a4000000-0000-0000-0000-000000000004", "client_id": "c2", "device_ip": "10.9.9.9"}
    assert (await tt.send_alert(db, cfg, other, "Altro"))["success"]
    print("5. 'Silenzia 1h' solo per quel dispositivo; gli altri arrivano OK")
    return 4


async def routing_and_quiet(db) -> int:
    import alert_engine as ae
    import maintenance_gate

    async def _no(*a, **k):
        return False
    maintenance_gate.is_in_maintenance = _no
    base = {**ae.DEFAULT_CONFIG, "telegram_chat_id": "100", "telegram_min_severity": "medium", "telegram_batch_enabled": False,
            "telegram_quiet_enabled": True, "telegram_quiet_start": "00:00", "telegram_quiet_end": "23:59",
            "telegram_routes": {"critical": "300"}}

    async def cfg(_db):
        return dict(base)
    ae.get_config = cfg
    mk = lambda i, sev: {"id": f"q{i}", "client_id": "c9", "client_name": "Q", "severity": sev, "source_type": "kev_exposure",
                         "title": "CVE sfruttata", "created_at": datetime.now(timezone.utc).isoformat()}  # noqa: E731
    assert await ae.notify_alert_telegram(db, mk(1, "medium")) == "queued"
    n = len(SENT)
    assert await ae.notify_alert_telegram(db, mk(2, "critical")) is True and len(SENT) == n + 1
    assert SENT[-1]["chat_id"] == "300", "critico sul canale dei critici"
    print("6. ore silenziose solo per MEDIO/INFO; critico subito sul suo canale OK")
    await db.alerts.insert_many([
        {"id": "m1", "client_id": "c9", "client_name": "Q", "status": "active", "severity": "critical", "title": "x",
         "created_at": "2026-12-10T05:00:00+00:00", "acknowledged_by": None},
        {"id": "m2", "client_id": "c9", "client_name": "Q", "status": "acknowledged", "severity": "high", "title": "y",
         "created_at": "2026-12-10T04:00:00+00:00", "acknowledged_by": "Marco"},
        {"id": "m3", "client_id": "c9", "client_name": "Q", "status": "active", "severity": "medium", "title": "z"}])
    rows = await ae.morning_digest_rows(db)
    q = next(r for r in rows if r["client_name"] == "Q")
    assert q["total"] >= 2 and q["alerts"][0]["severity"] == "critical"
    txt = tc.fmt_morning(rows, 3, "10/12 08:00")
    assert "✅ Marco" in txt and "risolti stanotte: <b>3</b>" in txt and html_ok(txt)
    print("7. riepilogo mattutino per cliente, ordinato per gravità, con chi ha preso in carico OK")
    return 2


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(TDB)
    db = client[TDB]
    ok = snapshots()
    ok += await lifecycle(db)
    ok += await routing_and_quiet(db)
    await client.drop_database(TDB)
    print(f"PASS {ok}/7")


asyncio.run(main())
