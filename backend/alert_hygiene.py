"""Igiene allarmi + riepilogo giornaliero Telegram.

1) expire_stale_alerts: auto-risolve gli allarmi MEDIUM/LOW vecchi che non
   rientrano da soli (es. eventi one-shot mai richiusi), così TV e console
   mostrano solo problemi reali attuali. NON tocca critical/high. Chiusura
   silenziosa (nessun messaggio di rientro: è pulizia, non un recovery reale).
   Se la condizione persiste davvero, il poller ricrea l'alert al ciclo dopo.

2) send_daily_summary: una volta al giorno (21:00 Europe/Rome) invia su Telegram
   un riepilogo compatto (aperti oggi / rientrati oggi / durata media), così si
   ha il polso della giornata senza scorrere i singoli messaggi.
"""
import logging
import re
from datetime import datetime, timezone, timedelta

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Rome")
except Exception:  # pragma: no cover
    _TZ = timezone.utc

logger = logging.getLogger("alert_hygiene")

DEFAULT_MEDIUM_MAX_AGE_HOURS = 24


async def _medium_max_age_hours(db) -> int:
    try:
        s = await db.settings.find_one({"key": "alert_hygiene_medium_hours"})
        v = int((s or {}).get("value"))
        return v if v >= 1 else DEFAULT_MEDIUM_MAX_AGE_HOURS
    except Exception:
        return DEFAULT_MEDIUM_MAX_AGE_HOURS


# P1.10 — sorgenti RICONTROLLABILI: rivalutano la condizione e chiudono l'alert da sole al rientro,
# aggiornando last_seen_at/last_seen a ogni valutazione. Mai chiuse per eta'; solo se la sorgente
# tace da SILENT_SOURCE_DAYS (sorgente disattivata/cliente rimosso).
_RECHECKABLE_RE = re.compile(
    r"^(backup|threshold_.*|vendor_.*|redfish_direct|redfish_health_monitor|predictive_.*|corr_.*"
    r"|datto_server_offline|datto_sync_stale|hyperv_vm_down|connector_offline|zyxel_offline|monitoring_stale"
    r"|external_monitor|external_monitor_line|latency_anomaly|pre_down_warning|kev_exposure|osint_cert_expiry"
    r"|osint_exposed_service|metric_rule|new_devices_detected|connector_watchdog|agent_watchdog|isp_outage_watch)$")
SILENT_SOURCE_DAYS = 7


def is_recheckable(source_type: str) -> bool:
    return bool(_RECHECKABLE_RE.match(source_type or ""))


async def expire_stale_alerts(db) -> int:
    """Auto-risolve gli alert medium/low: eventi singoli (e tipi sconosciuti) oltre la soglia,
    ricontrollabili solo se la sorgente non li aggiorna da SILENT_SOURCE_DAYS. Ritorna il numero risolti."""
    try:
        hours = await _medium_max_age_hours(db)
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(hours=hours)).isoformat()
        silent_cutoff = (now - timedelta(days=SILENT_SOURCE_DAYS)).isoformat()
        now_iso = now.isoformat()
        expired = silent = 0
        async for a in db.alerts.find(
                {"status": "active", "severity": {"$in": ["medium", "low"]}, "created_at": {"$lt": cutoff}},
                {"_id": 0, "id": 1, "source_type": 1, "created_at": 1, "last_seen_at": 1, "last_seen": 1}):
            if is_recheckable(a.get("source_type")):
                heartbeat = max(str(a.get(k) or "") for k in ("last_seen_at", "last_seen", "created_at"))
                if heartbeat >= silent_cutoff:
                    continue
                upd = {"resolution_note": f"Auto-chiuso: la sorgente non lo aggiorna da oltre {SILENT_SOURCE_DAYS} giorni",
                       "resolution_reason": "source_silent"}
                silent += 1
                logger.warning("Alert hygiene: sorgente muta da %d gg, chiudo %s (%s)",
                               SILENT_SOURCE_DAYS, a["id"], a.get("source_type"))
            else:
                upd = {"resolution_note": f"Auto-scaduto (igiene allarmi: oltre {hours}h senza rientro)",
                       "resolution_reason": "expired"}
                expired += 1
            await db.alerts.update_one({"id": a["id"], "status": "active"}, {"$set": {
                **upd, "status": "resolved", "resolved_at": now_iso, "auto_expired": True}})
        if expired or silent:
            logger.info(f"Alert hygiene: auto-risolti {expired} eventi medium/low oltre {hours}h, {silent} con sorgente muta")
        return expired + silent
    except Exception as e:
        logger.error(f"Alert hygiene error: {e}", exc_info=True)
        return 0


async def resolve_recovered_device_alerts(db) -> int:
    """Chiude gli alert 'device giù' (corr_*, vital_device_offline, datto_server_offline)
    il cui device risulta ORA online secondo il resolver di liveness unificato.
    Evita che un alert rimanga attivo su TV/Panoramica dopo il rientro."""
    try:
        from liveness_resolver import build_evidence_maps, compute_status, \
            build_clients_without_online_agent, build_blackout_clients, build_positive_evidence
        q = {"status": "active", "device_ip": {"$nin": [None, ""]}, "$or": [
            {"source_type": {"$regex": "^corr_"}},
            {"source_type": {"$in": ["vital_device_offline", "datto_server_offline"]}},
        ]}
        cands = await db.alerts.find(q, {"_id": 0, "id": 1, "client_id": 1, "device_ip": 1, "title": 1}).to_list(5000)
        if not cands:
            return 0
        ip_ev, mac_ev = await build_evidence_maps(db, window_minutes=15)
        off_clients = await build_clients_without_online_agent(db)
        blackout = await build_blackout_clients(db, off_clients)
        pos_ev = await build_positive_evidence(db)
        now_iso = datetime.now(timezone.utc).isoformat()
        n = 0
        for a in cands:
            cid, ip = a.get("client_id"), a.get("device_ip")
            pd = await db.device_poll_status.find_one({"client_id": cid, "device_ip": ip}, {"_id": 0})
            md = await db.managed_devices.find_one({"client_id": cid, "ip": ip}, {"_id": 0})
            if not pd and not md:
                continue
            status, _ = compute_status(pd, md, ip_ev, mac_ev, off_clients, blackout)
            status = pos_ev.apply(status, md or {}, ip)
            if status != "online":
                continue
            await db.alerts.update_one({"id": a["id"]}, {"$set": {
                "status": "resolved", "resolved_at": now_iso,
                "resolution_note": "Rientrato: device di nuovo online (igiene allarmi)", "resolution_reason": "recovered",
            }})
            await db.vital_offline_state.delete_one({"client_id": cid, "ip": ip})
            n += 1
        if n:
            logger.info("Alert hygiene: risolti %d alert di device tornati online", n)
        # Zyxel Nebula: "Zyxel OFFLINE" con device di nuovo ONLINE sul cloud
        zq = {"status": "active", "source_type": "zyxel_offline"}
        async for a in db.alerts.find(zq, {"_id": 0, "id": 1, "client_id": 1, "raw_data": 1}):
            raw = a.get("raw_data") or ""
            dev_id = raw.split("nebula:", 1)[1].split(" ", 1)[0] if "nebula:" in raw else ""
            if not dev_id:
                continue
            zd = await db.zyxel_devices.find_one({"client_id": a.get("client_id"), "dev_id": dev_id},
                                                 {"_id": 0, "online_status": 1})
            if zd and zd.get("online_status") == "ONLINE":
                await db.alerts.update_one({"id": a["id"]}, {"$set": {
                    "status": "resolved", "resolved_at": now_iso,
                    "resolution_note": "Rientrato: device ONLINE su Nebula (igiene allarmi)", "resolution_reason": "recovered"}})
                await db.zyxel_devices.update_one({"client_id": a.get("client_id"), "dev_id": dev_id},
                                                  {"$set": {"alert_state.offline": False}})
                n += 1
        return n
    except Exception as e:  # noqa: BLE001
        logger.error(f"Alert hygiene (recovered) error: {e}", exc_info=True)
        return 0


STALE_UNCONFIRMED_MIN = 30
# Sorgenti valutate periodicamente: se non riconfermano l'alert (last_seen_at) entro
# STALE_UNCONFIRMED_MIN la condizione non è più verificabile/presente → chiudi.
_PERIODIC_SOURCE_RE = r"^(threshold_|vendor_|redfish_direct|corr_|datto_server_offline|zyxel_offline|predictive_)"
_PERIODIC_DEDUP_RE = r":(cpu|mem|temp|fan_fault|psu_fault|disk_temp|inlet_temp)$"


async def resolve_unconfirmed_alerts(db) -> int:
    """Chiude gli alert attivi di sorgenti periodiche non riconfermati da >= 30 min
    (heartbeat last_seen_at, fallback created_at). Così TV/Panoramica mostrano solo
    condizioni verificate di recente."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=STALE_UNCONFIRMED_MIN)).isoformat()
        q = {"status": "active",
             "$or": [{"source_type": {"$regex": _PERIODIC_SOURCE_RE}},
                     {"dedup_key": {"$regex": _PERIODIC_DEDUP_RE}}]}
        n = 0
        async for a in db.alerts.find(q, {"_id": 0, "id": 1, "last_seen_at": 1, "created_at": 1, "title": 1}):
            seen = a.get("last_seen_at") or a.get("created_at") or ""
            if not seen or seen > cutoff:
                continue
            await db.alerts.update_one({"id": a["id"]}, {"$set": {
                "status": "resolved", "resolved_at": datetime.now(timezone.utc).isoformat(),
                "resolution_note": f"Auto-chiuso: condizione non riconfermata da oltre {STALE_UNCONFIRMED_MIN} min",
                "resolution_reason": "unconfirmed",
            }})
            n += 1
        if n:
            logger.info("Alert hygiene: chiusi %d alert non riconfermati (>%d min)", n, STALE_UNCONFIRMED_MIN)
        return n
    except Exception as e:  # noqa: BLE001
        logger.error(f"Alert hygiene (unconfirmed) error: {e}", exc_info=True)
        return 0


def _day_bounds_utc():
    """Inizio/fine della giornata CORRENTE in ora italiana, come iso UTC."""
    now_local = datetime.now(_TZ)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_local.astimezone(timezone.utc)
    return start_utc.isoformat(), now_local


def _parse(v):
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _fmt_minutes(mins: float) -> str:
    mins = int(mins)
    if mins < 1:
        return "meno di 1 min"
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    return f"{h} h {m} min" if m else f"{h} h"


async def send_daily_summary(db) -> bool:
    """Invia su Telegram il riepilogo della giornata (se Telegram è abilitato)."""
    try:
        cfg = await db.alert_engine_config.find_one({"_id": "global"}) or {}
        channels = cfg.get("channels") or ["push"]
        if "telegram" not in channels or not cfg.get("telegram_enabled"):
            logger.info("Daily summary: Telegram disabilitato, salto")
            return False

        start_iso, now_local = _day_bounds_utc()

        opened = await db.alerts.count_documents({"created_at": {"$gte": start_iso}})
        resolved_today = await db.alerts.find(
            {"status": "resolved", "resolved_at": {"$gte": start_iso}},
            {"_id": 0, "created_at": 1, "resolved_at": 1},
        ).to_list(20000)
        n_resolved = len(resolved_today)

        durations = []
        for a in resolved_today:
            c = _parse(a.get("created_at"))
            r = _parse(a.get("resolved_at"))
            if c and r and r >= c:
                durations.append((r - c).total_seconds() / 60.0)
        avg_str = _fmt_minutes(sum(durations) / len(durations)) if durations else "—"

        active_crit = await db.alerts.count_documents({"status": "active", "severity": "critical"})
        active_high = await db.alerts.count_documents({"status": "active", "severity": "high"})

        data_str = now_local.strftime("%d/%m/%Y")
        text = (
            f"📊 <b>Riepilogo giornaliero NOC</b> — {data_str}\n"
            f"────────────────\n"
            f"🔴 Problemi aperti oggi: <b>{opened}</b>\n"
            f"🟢 Rientrati oggi: <b>{n_resolved}</b>\n"
            f"⏱ Durata media disservizio: <b>{avg_str}</b>\n"
            f"────────────────\n"
            f"Attualmente attivi: <b>{active_crit}</b> critici · <b>{active_high}</b> high"
        )

        from telegram_notifier import send_telegram_text
        res = await send_telegram_text(
            db, text,
            chat_id=cfg.get("telegram_chat_id") or None,
            token=cfg.get("telegram_bot_token") or None,
        )
        ok = bool(res.get("success"))
        logger.info(f"Daily summary inviato: {ok} (aperti={opened}, rientrati={n_resolved})")
        return ok
    except Exception as e:
        logger.error(f"Daily summary error: {e}", exc_info=True)
        return False
