"""Prova allarme (P0.2b): un alert di test attraversa la catena reale e deve arrivare su Telegram.

Dispositivo finto (is_test) → correlazione (verdict_server su segnali 'server giu'') → filtro
(insert_alert_if_emit) → notify_alert_telegram. Poi chiude e cancella alert e dispositivo.
Se un passo fallisce: alert di sistema critico + email agli admin. Esiti in db.alert_chain_tests.
"""
import logging
import uuid
from datetime import datetime, timezone

logger = logging.getLogger("alert_chain_test")

TEST_CLIENT_ID = "argus-chain-test"
TEST_IP = "198.18.255.254"  # rete di benchmark RFC 2544: mai un device reale


async def _fail_notify(db, run: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    msg = f"La prova allarme e' fallita al passo '{run['failed_step']}': {run.get('error') or ''}. " \
          f"Gli alert veri potrebbero NON arrivare su Telegram."
    await db.alerts.insert_one({
        "id": str(uuid.uuid4()), "client_id": None, "device_ip": "", "device_name": "ARGUS",
        "device_type": "system", "severity": "critical", "source_type": "alert_chain_test_failed",
        "title": "ARGUS: prova allarme FALLITA", "message": msg, "status": "active",
        "acknowledged_by": None, "acknowledged_at": None, "resolved_at": None, "created_at": now})
    try:
        from deps import notification_service
        from notifications import NotificationChannel, NotificationPriority
        admins = await notification_service.admin_recipients()
        res = await notification_service.send_notification(
            channels=[NotificationChannel.EMAIL], title="ARGUS: prova allarme FALLITA", message=msg,
            priority=NotificationPriority.CRITICAL, recipients=admins)
        em = (res or {}).get("email") or {}
        run["email"] = {"recipients": len(admins), "success": bool(em.get("success")), "error": em.get("error")}
    except Exception as e:  # noqa: BLE001
        run["email"] = {"error": str(e)[:200]}


async def run_chain_test(db, trigger: str = "manual") -> dict:
    import correlation_engine as ce
    from alert_engine import _mk_alert, notify_alert_telegram
    from alert_filter import insert_alert_if_emit
    started = datetime.now(timezone.utc)
    tag = uuid.uuid4().hex[:8]
    run = {"id": tag, "trigger": trigger, "started_at": started.isoformat(), "steps": [], "ok": False}
    md = {"id": f"chain-test-{tag}", "client_id": TEST_CLIENT_ID, "ip": TEST_IP, "ip_address": TEST_IP,
          "name": "ARGUS-PROVA-ALLARME", "device_type": "server", "is_vital": True, "is_test": True,
          "created_at": started.isoformat()}
    alert = None
    step = "dispositivo_test"
    try:
        await db.managed_devices.insert_one(dict(md))
        run["steps"].append(step)

        step = "correlazione"
        s = {"ping": False, "l2_alive": False, "datto": "offline", "datto_reliable": True, "datto_matched": True,
             "wan_up": True, "internet_up": True, "connector_online": True}
        v = ce.verdict_server(s, None)
        if v["up"] or not v["alertable"]:
            raise RuntimeError(f"verdetto inatteso: {v.get('root_cause')} up={v['up']} alertable={v['alertable']}")
        run["verdict"] = v["root_cause"]
        run["steps"].append(step)

        step = "filtro"
        alert = _mk_alert(TEST_CLIENT_ID, "ARGUS — prova allarme", md["name"], TEST_IP, "server", "critical",
                          f"corr_{v['root_cause']}",
                          f"PROVA ALLARME: {md['name']} — {v['root_cause'].replace('_', ' ').upper()}",
                          "Test automatico della catena di notifica ARGUS: nessuna azione richiesta.")
        alert["is_test"] = True
        if not await insert_alert_if_emit(db, alert):
            raise RuntimeError("alert scartato dal filtro (silenziato/manutenzione)")
        run["steps"].append(step)

        step = "telegram"
        # la prova deve misurare la catena, non l'anti-flood: azzera il contatore del dispositivo di prova
        await db.telegram_flood.update_many({"key": {"$regex": r"\|argus-prova-allarme$"}}, {"$set": {"ts": []}})
        sent = await notify_alert_telegram(db, alert)
        if sent is not True:
            raise RuntimeError(f"Telegram non inviato (esito: {sent})")
        run["steps"].append(step)
        run["ok"] = True
    except Exception as e:  # noqa: BLE001
        run["failed_step"], run["error"] = step, str(e)[:300]
        logger.error("[chain-test] fallita al passo %s: %s", step, e)
    finally:
        if alert:
            await db.alerts.update_one({"id": alert["id"]}, {"$set": {
                "status": "resolved", "resolved_at": datetime.now(timezone.utc).isoformat()}})
            await db.alerts.delete_one({"id": alert["id"], "is_test": True})
        await db.managed_devices.delete_one({"id": md["id"], "is_test": True})
    if not run["ok"]:
        await _fail_notify(db, run)
    run["finished_at"] = datetime.now(timezone.utc).isoformat()
    await db.alert_chain_tests.insert_one(dict(run))
    return run


async def history(db, limit: int = 10) -> list:
    return await db.alert_chain_tests.find({}, {"_id": 0}).sort("started_at", -1).to_list(limit)
