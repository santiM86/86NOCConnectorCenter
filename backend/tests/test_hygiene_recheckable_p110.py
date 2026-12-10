import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.10 igiene: non chiudere per eta' alert ricontrollabili ancora veri; backup riaperti senza ricrearli. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_hygiene_recheckable_p110.py"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402
import alert_hygiene as hg  # noqa: E402

CID = f"test-hyg-{uuid.uuid4().hex[:6]}"


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def mk(aid, source_type, created, seen=None, sev="medium", seen_field="last_seen_at"):
    d = {"id": f"{CID}-{aid}", "client_id": CID, "source_type": source_type, "severity": sev,
         "status": "active", "title": aid, "created_at": created}
    if seen:
        d[seen_field] = seen
    return d


async def status(aid):
    return (await db.alerts.find_one({"id": f"{CID}-{aid}"}, {"_id": 0}))


async def main():
    ok = 0
    try:
        await db.alerts.insert_many([
            mk("backup-ko", "backup", ago(days=3), ago(minutes=2), seen_field="last_seen"),
            mk("ups-low", "vendor_ups_battery_low", ago(days=2), ago(minutes=5)),
            mk("cert", "osint_cert_expiry", ago(days=5), ago(hours=6), sev="low"),
            mk("muta", "backup", ago(days=20), ago(days=8), seen_field="last_seen"),
            mk("muta-noseen", "latency_anomaly", ago(days=9)),
            mk("syslog-old", "syslog_pattern", ago(days=2)),
            mk("unknown-old", "qualcosa_di_nuovo", ago(days=2)),
            mk("syslog-new", "syslog_pattern", ago(hours=3)),
            mk("high-old", "syslog_pattern", ago(days=4), sev="high"),
        ])
        await hg.expire_stale_alerts(db)
        for aid in ("backup-ko", "ups-low", "cert"):
            assert (await status(aid))["status"] == "active", f"{aid}: ricontrollabile ancora vero chiuso per eta'"
        ok += 1
        print("1. ricontrollabili riconfermati di recente (backup, UPS, certificato) restano aperti OK")

        for aid in ("muta", "muta-noseen"):
            a = await status(aid)
            assert a["status"] == "resolved" and a["resolution_reason"] == "source_silent", a
        ok += 1
        print("2. ricontrollabile non aggiornato da oltre 7 giorni → chiuso come 'sorgente muta' OK")

        for aid in ("syslog-old", "unknown-old"):
            a = await status(aid)
            assert a["status"] == "resolved" and a["resolution_reason"] == "expired", a
        assert (await status("syslog-new"))["status"] == "active"
        assert (await status("high-old"))["status"] == "active"
        ok += 1
        print("3. eventi singoli e tipi sconosciuti scadono dopo 24h come prima; high mai toccati OK")

        # 4. backup ancora fallito dopo una chiusura: riapre lo STESSO alert, data di creazione invariata
        from alert_filter import upsert_recheck_alert
        aid = f"{CID}-hornet"
        doc = {"id": aid, "client_id": CID, "severity": "medium", "source_type": "backup", "title": "Backup fallito: X"}
        created = ago(days=2)
        await db.alerts.insert_one({**doc, "status": "resolved", "resolved_at": ago(hours=1),
                                    "resolution_reason": "expired", "created_at": created})
        now = datetime.now(timezone.utc).isoformat()
        assert await upsert_recheck_alert(db, dict(doc), now) == "reopened"
        a = await db.alerts.find_one({"id": aid}, {"_id": 0})
        assert a["status"] == "active" and a["created_at"] == created and a["reopened_count"] == 1, a
        assert a["last_seen_at"] == now and a.get("resolved_at") is None and a.get("resolution_reason") is None, a
        assert await db.alerts.count_documents({"id": aid}) == 1
        assert await upsert_recheck_alert(db, dict(doc), now) == "updated"
        await hg.expire_stale_alerts(db)
        assert (await db.alerts.find_one({"id": aid}))["status"] == "active", "backup riaperto richiuso dalla pulizia"
        ok += 1
        print("4. backup ancora fallito → stesso alert riaperto, creazione invariata, pulizia non lo richiude OK")
    finally:
        await db.alerts.delete_many({"client_id": CID})
    print(f"PASS {ok}/4")


asyncio.run(main())
