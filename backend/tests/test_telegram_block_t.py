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
        {"id": "m1", "client_id": "c9", "client_name": "Q", "status": "active", "severity": "critical", "title": "x", "source_type": "corr_server_down",
         "created_at": "2026-12-10T05:00:00+00:00", "acknowledged_by": None},
        {"id": "m2", "client_id": "c9", "client_name": "Q", "status": "acknowledged", "severity": "high", "title": "y", "source_type": "backup",
         "created_at": "2026-12-10T04:00:00+00:00", "acknowledged_by": "Marco"},
        {"id": "m3", "client_id": "c9", "client_name": "Q", "status": "active", "severity": "medium", "title": "z"}])
    rows = await ae.morning_digest_rows(db)
    q = next(r for r in rows if r["client_name"] == "Q")
    assert q["total"] >= 2 and q["alerts"][0]["severity"] == "critical"
    txt = tc.fmt_morning(rows, 3, "10/12 08:00")
    assert "✅ Marco" in txt and "risolti stanotte: <b>3</b>" in txt and html_ok(txt)
    print("7. riepilogo mattutino per cliente, ordinato per gravità, con chi ha preso in carico OK")
    return 2


async def morning_noise(db) -> int:
    import alert_engine as ae
    mk = lambda i, st: {"id": f"n{i}", "client_id": "c8", "client_name": "Rumore", "status": "active",  # noqa: E731
                        "severity": "critical", "title": st, "source_type": st, "created_at": f"2026-12-10T0{i}:00:00+00:00"}
    noise = ["kev_exposure", "osint_cert_expiry", "datto_sync_stale", "patch_missing", "license_expiry", "cve_match"]
    real = ["corr_server_down", "backup", "redfish_direct", "osint_c2", "external_monitor", "datto_server_offline"]
    await db.alerts.insert_many([mk(i, st) for i, st in enumerate(noise + real)])
    rows = await ae.morning_digest_rows(db)
    r = next(x for x in rows if x["client_name"] == "Rumore")
    assert r["total"] == len(real), r
    assert all(tc.morning_relevant(st) for st in real) and not any(tc.morning_relevant(st) for st in noise)
    txt = ts.text("morning", BASE, NOW)
    assert txt.rstrip().endswith("Vulnerabilità aperte: 37, dettagli in ARGUS")
    print("8. riepilogo 08:00 senza rumore (KEV/CVE, certificati, patch, licenze, sync Datto); vulnerabilità solo come conteggio OK")
    return 1


async def autodelete_and_notes(db) -> int:
    import alert_engine as ae
    import telegram_batcher as tb_
    from routes import telegram_bot as tb
    deleted = []

    async def fake_del(db_, chat_id, message_id, token=None):
        deleted.append(message_id)
        return True
    tn.delete_telegram_message = fake_del
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    await db.alerts.insert_one({"id": "ad1", "status": "resolved", "resolved_at": old})
    await db.telegram_messages.insert_many([
        {"id": "m-card", "chat_id": "100", "message_id": 1, "kind": "alert", "alert_ids": ["ad1"], "sent_at": old, "deleted": False},
        {"id": "m-rec", "chat_id": "100", "message_id": 2, "kind": "recovery", "alert_ids": ["ad1"], "sent_at": old, "deleted": False},
        {"id": "m-esc", "chat_id": "100", "message_id": 3, "kind": "reply", "alert_ids": ["ad1"], "sent_at": old, "deleted": False}])
    mode = {"v": "replies"}

    async def cfg(_db):
        return {**ae.DEFAULT_CONFIG, "telegram_autodelete_resolved_minutes": 10, "telegram_autodelete_mode": mode["v"]}
    ae.get_config = cfg
    assert ae.DEFAULT_CONFIG["telegram_autodelete_mode"] == "replies"
    await tb_.autodelete_resolved(db)
    assert sorted(deleted) == [2, 3], deleted
    mode["v"] = "all"
    await tb_.autodelete_resolved(db)
    assert sorted(deleted) == [1, 2, 3], deleted
    print("9. cancellazione automatica: di default solo le risposte, la scheda resta; 'anche la scheda' se scelto OK")

    a = {"id": "nt1", "client_id": "c1", "client_name": "Galvan", "severity": "critical", "source_type": "corr_server_down",
         "title": "giù", "device_name": "SRV-NOTE", "device_ip": "10.0.0.77", "status": "active",
         "created_at": datetime.now(timezone.utc).isoformat()}
    await db.alerts.insert_one(dict(a))
    await tt.send_alert(db, {"telegram_chat_id": "777"}, a, "Galvan")
    card = await tt.find_thread(db, "nt1")
    assert any(b["callback_data"] == "note:a:nt1" for b in SENT[-1]["markup"]["inline_keyboard"][0])
    await tb._callback({"id": "cb9", "from": {"id": 555}, "data": "note:a:nt1",
                        "message": {"chat": {"id": 777}, "message_id": card["message_id"]}})
    prompt = SENT[-1]
    assert prompt["reply_to"] == card["message_id"] and prompt["markup"]["force_reply"] is True
    pid = 1000 + len(SENT)
    await tb._reply_note({"text": "Riavviato il servizio DNS, ok", "message_id": 9001, "reply_to_message": {"message_id": pid}},
                         {"id": 777}, {"id": 555})
    doc = await db.alerts.find_one({"id": "nt1"})
    assert doc["notes"][0]["text"] == "Riavviato il servizio DNS, ok" and doc["notes"][0]["by"] == "Marco"
    assert "📝 <b>Marco</b>: Riavviato il servizio DNS, ok" in EDITS[-1]["text"]
    await tb._reply_note({"text": "nota diretta", "message_id": 9002, "reply_to_message": {"message_id": card["message_id"]}},
                         {"id": 777}, {"id": 555})
    n_sent = len(SENT)
    await tb._reply_note({"text": "intruso", "message_id": 9003, "reply_to_message": {"message_id": card["message_id"]}},
                         {"id": 777}, {"id": 4242})
    doc = await db.alerts.find_one({"id": "nt1"})
    assert [n["text"] for n in doc["notes"]] == ["Riavviato il servizio DNS, ok", "nota diretta"]
    assert len(SENT) == n_sent + 1 and "Non sei associato" in SENT[-1]["text"]
    assert await db.audit_logs.count_documents({"details.action": "note"}) == 2
    print("10. 📝 Nota: richiesta in risposta, risposta del tecnico → nota sull'alert + scheda + audit; non associati rifiutati OK")
    return 2


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(TDB)
    db = client[TDB]
    ok = snapshots()
    ok += await lifecycle(db)
    ok += await routing_and_quiet(db)
    ok += await morning_noise(db)
    ok += await autodelete_and_notes(db)
    await client.drop_database(TDB)
    print(f"PASS {ok}/10")


asyncio.run(main())
