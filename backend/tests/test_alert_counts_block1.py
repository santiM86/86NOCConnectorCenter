"""BLOCCO 1d: stesso numero di alert attivi in Panoramica, pagina cliente, TV e Telegram (stesso dataset).
Casi: id duplicato, id mancante, acknowledged/resolved, severita' maiuscola/sconosciuta, dispositivo non vitale.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_alert_counts_block1.py"""
import asyncio
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import alert_counts  # noqa: E402
from database import db  # noqa: E402

CID = "b1d-test-client"
NOW = datetime.now(timezone.utc).isoformat()
sent: list = []


def al(i, **k):
    return {"id": i, "client_id": CID, "status": "active", "severity": "low", "source_type": "t", "title": "t",
            "message": "m", "created_at": NOW, **k}


async def fake_send(_db, text, *a, **k):
    sent.append(text)
    return {"success": True}


def tg_numbers(text):
    m = re.search(r"Attualmente attivi: <b>(\d+)</b> critici · <b>(\d+)</b> high", text)
    return int(m.group(1)), int(m.group(2))


async def daily_numbers():
    import alert_hygiene
    import telegram_notifier
    telegram_notifier.send_telegram_text = fake_send
    sent.clear()
    await alert_hygiene.send_daily_summary(db)
    return tg_numbers(sent[-1])


async def main():
    await db.alerts.delete_many({"client_id": CID})
    await db.clients.delete_many({"id": CID})
    await db.managed_devices.delete_many({"client_id": CID})
    cfg_saved = await db.alert_engine_config.find_one({"_id": "global"}) or {}
    await db.alert_engine_config.update_one({"_id": "global"}, {"$set": {"channels": ["telegram"], "telegram_enabled": True}}, upsert=True)
    crit0, high0 = await daily_numbers()

    await db.clients.insert_one({"id": CID, "name": "B1D Test"})
    await db.managed_devices.insert_one({"client_id": CID, "ip": "10.77.0.1", "name": "srv-vitale", "is_vital": True})
    await db.alerts.insert_many([
        al("b1d-1", severity="critical", device_name="srv-vitale"),
        al("b1d-1", severity="critical", device_name="srv-vitale"),          # stesso id: conta 1
        {k: v for k, v in al("x", severity="medium").items() if k != "id"},   # senza id: conta 1
        al("b1d-3", severity="High"),                                          # maiuscola -> high
        al("b1d-4", severity="info"),                                          # sconosciuta -> low
        al("b1d-5", severity="medium", device_name="pc-non-vitale"),           # non vitale: conta
        al("b1d-6", severity="critical", status="acknowledged"),               # preso in carico: NON conta
        al("b1d-7", severity="critical", status="resolved"),                   # risolto: NON conta
    ])
    exp = {"critical": 1, "high": 1, "medium": 2, "low": 1, "total": 5}
    ok = 0

    # 1. funzione unica
    got = await alert_counts.counts_for_client(db, CID)
    assert got == exp, got
    ok += 1
    print("1. funzione unica: id duplicato 1 volta, senza id contato, ack/risolti esclusi, severita' normalizzate OK")

    # 2. pagina cliente (/api/alerts/count, intestazione e scheda Alert)
    from routes import alerts as ra
    page = await ra.count_alerts(client_id=CID, status="active", current_user={"role": "admin"})
    assert page["total"] == 5 and page["by_severity"]["critical"] == 1, page
    ok += 1

    # 3. Panoramica
    from routes import overview
    ov = await overview._compute_clients_overview()
    card = next(c for c in ov["clients"] if c["id"] == CID)
    assert card["alerts"]["total"] == 5 and card["alerts"]["critical"] == 1, card["alerts"]
    ok += 1

    # 4. TV
    from routes import tv_dashboard
    tv = await tv_dashboard._compute_tv_dashboard()
    tvc = next(c for c in tv["clients"] if c["id"] == CID)
    assert tvc["alert_count"] == 5 and tvc["critical_alerts"] == 1 and tvc["high_alerts"] == 1, tvc
    ok += 1

    # 5. Telegram (riepilogo giornaliero: totali globali, +1 critico +1 high)
    crit1, high1 = await daily_numbers()
    assert (crit1 - crit0, high1 - high0) == (1, 1), (crit0, high0, crit1, high1)
    ok += 1
    print(f"2-5. pagina cliente {page['total']} = Panoramica {card['alerts']['total']} = TV {tvc['alert_count']}; "
          f"Telegram +{crit1 - crit0} critici +{high1 - high0} high OK")

    await db.alerts.delete_many({"client_id": CID})
    await db.clients.delete_many({"id": CID})
    await db.managed_devices.delete_many({"client_id": CID})
    await db.alert_engine_config.replace_one({"_id": "global"}, cfg_saved, upsert=True) if cfg_saved else \
        await db.alert_engine_config.delete_one({"_id": "global"})
    print(f"PASS {ok}/5")


asyncio.run(main())
