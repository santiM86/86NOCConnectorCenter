"""BLOCCO 0 backup MongoDB: mongodump --gzip --archive, rotazione 7 giornalieri + 4 settimanali,
copia fuori dal server con rclone, esito su Telegram e in backup_runs (Stato sistema), prova di ripristino.

Configurazione (backend/.env, nessuna credenziale qui: rclone le tiene nel suo rclone.conf):
  BACKUP_DIR             cartella locale dei backup (default /var/backups/argus)
  BACKUP_RCLONE_REMOTE   destinazione rclone, es. b2:argus-backup/prod  (vuoto = solo locale + avviso)
  BACKUP_RCLONE_CONFIG   percorso di rclone.conf (opzionale)
  BACKUP_KEEP_DAILY      default 7
  BACKUP_KEEP_WEEKLY     default 4
  BACKUP_EXCLUDE         collezioni da escludere (virgola); default = EXCLUDE_DEFAULT
"""
import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Ricostruibili o temporanee: cache, lock, contatori, sessioni/token (dopo un ripristino si rifa' il login), code in uscita.
EXCLUDE_DEFAULT = [
    "ai_cache", "ai_alerts", "leader_locks", "task_locks", "rate_limit_counters", "login_attempts",
    "connector_nonces", "webauthn_challenges", "fingerbank_cache", "osint_ip_cache", "wan_geoip_cache",
    "datto_sites_cache", "omada_sites_cache", "zyxel_orgs_cache", "arp_cache", "agent_log_buffer",
    "engine_heartbeats", "telegram_flood", "telegram_outbox", "sessions", "refresh_tokens",
    "console_sessions", "rmt_sessions", "web_proxy_sessions",
]
# Collezioni principali per la prova di ripristino
MAIN_COLLECTIONS = [
    "users", "clients", "customer_users", "managed_agents", "managed_devices", "devices", "vault_credentials",
    "device_credentials", "alerts", "incidents", "alert_engine_config", "settings", "system_settings",
    "maintenance_windows", "audit_logs", "ai_settings", "oncall_config", "escalation_rules",
]
RESTORE_DB = "argus_restore_test"
NAME_RX = re.compile(r"^argus-(\d{8})-(\d{4})\.archive\.gz$")


def cfg() -> dict:
    ex = os.environ.get("BACKUP_EXCLUDE")
    return {
        "mongo_url": os.environ["MONGO_URL"], "db": os.environ["DB_NAME"],
        "dir": Path(os.environ.get("BACKUP_DIR") or "/var/backups/argus"),
        "remote": (os.environ.get("BACKUP_RCLONE_REMOTE") or "").strip().rstrip("/"),
        "rclone_config": os.environ.get("BACKUP_RCLONE_CONFIG") or None,
        "keep_daily": int(os.environ.get("BACKUP_KEEP_DAILY", "7")),
        "keep_weekly": int(os.environ.get("BACKUP_KEEP_WEEKLY", "4")),
        "exclude": [c.strip() for c in ex.split(",") if c.strip()] if ex is not None else list(EXCLUDE_DEFAULT),
    }


def _mask(text: str, c: dict) -> str:
    """Toglie l'URL Mongo (password) dai messaggi."""
    return (text or "").replace(c["mongo_url"], "<MONGO_URL>")


@contextmanager
def _uri_file(c: dict):
    """URI Mongo in un file temporaneo 0600 (--config): la password non compare in `ps`."""
    fd, path = tempfile.mkstemp(prefix="argus-bk-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(f'uri: "{c["mongo_url"]}"\n')
        os.chmod(path, 0o600)
        yield f"--config={path}"
    finally:
        os.unlink(path)


def _run(cmd: list, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _rclone(c: dict, *args) -> list:
    cmd = ["rclone", *args]
    if c["rclone_config"]:
        cmd += ["--config", c["rclone_config"]]
    return cmd


def human(n: int) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} GB"


def dump(c: dict, now: datetime) -> Path:
    daily = c["dir"] / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    out = daily / f"argus-{now:%Y%m%d-%H%M}.archive.gz"
    with _uri_file(c) as conf:
        cmd = ["mongodump", conf, f"--db={c['db']}", f"--archive={out}", "--gzip", "--quiet"]
        cmd += [f"--excludeCollection={x}" for x in c["exclude"]]
        r = _run(cmd, timeout=4 * 3600)
    if r.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError("mongodump fallito: " + _mask((r.stderr or r.stdout).strip()[-400:], c))
    return out


def rotate_local(c: dict, new: Path, now: datetime) -> Optional[Path]:
    """Tiene gli ultimi N giornalieri; la domenica copia anche in weekly/ e tiene gli ultimi M."""
    weekly_file = None
    if now.weekday() == 6:
        wdir = c["dir"] / "weekly"
        wdir.mkdir(parents=True, exist_ok=True)
        weekly_file = wdir / new.name
        shutil.copy2(new, weekly_file)
    for sub, keep in (("daily", c["keep_daily"]), ("weekly", c["keep_weekly"])):
        d = c["dir"] / sub
        files = sorted(p for p in d.glob("argus-*.archive.gz") if NAME_RX.match(p.name)) if d.exists() else []
        for old in files[:-keep] if keep > 0 else []:
            old.unlink()
    return weekly_file


def copy_remote(c: dict, files: dict) -> None:
    """rclone copy dei nuovi file, poi elimina in remoto SOLO i nostri file oltre la rotazione (mai sync)."""
    for sub, f in files.items():
        if not f:
            continue
        r = _run(_rclone(c, "copyto", str(f), f"{c['remote']}/{sub}/{f.name}"), timeout=6 * 3600)
        if r.returncode != 0:
            raise RuntimeError(f"rclone copia {sub} fallita: {(r.stderr or r.stdout).strip()[-300:]}")
    for sub, keep in (("daily", c["keep_daily"]), ("weekly", c["keep_weekly"])):
        r = _run(_rclone(c, "lsf", f"{c['remote']}/{sub}/"), timeout=600)
        if r.returncode != 0:
            continue
        names = sorted(n for n in r.stdout.split() if NAME_RX.match(n))
        for old in names[:-keep] if keep > 0 else []:
            _run(_rclone(c, "deletefile", f"{c['remote']}/{sub}/{old}"), timeout=600)


async def _record(db, doc: dict) -> None:
    try:
        await db.backup_runs.insert_one(dict(doc))
    except Exception:  # noqa: BLE001
        pass


async def _telegram(db, text: str) -> None:
    try:
        from telegram_notifier import send_telegram_text
        await send_telegram_text(db, text)
    except Exception:  # noqa: BLE001
        pass


async def run_backup(db, now: Optional[datetime] = None) -> dict:
    c = cfg()
    now = now or datetime.now(timezone.utc).astimezone()
    t0 = time.monotonic()
    doc = {"kind": "backup", "at": datetime.now(timezone.utc).isoformat(), "ok": False, "excluded": c["exclude"],
           "remote": c["remote"] or None, "remote_ok": None, "warning": None, "error": None}
    try:
        f = dump(c, now)
        weekly = rotate_local(c, f, now)
        doc.update(ok=True, file=f.name, size_bytes=f.stat().st_size, weekly=bool(weekly))
        if not c["remote"]:
            doc["warning"] = "Copia fuori dal server NON configurata (BACKUP_RCLONE_REMOTE vuoto): il backup e' solo locale"
        elif not shutil.which("rclone"):
            doc.update(remote_ok=False, warning="rclone non installato: copia fuori dal server non eseguita")
        else:
            try:
                copy_remote(c, {"daily": f, "weekly": weekly})
                doc["remote_ok"] = True
            except Exception as e:  # noqa: BLE001
                doc.update(remote_ok=False, warning=f"Copia fuori dal server fallita: {e}"[:400])
    except Exception as e:  # noqa: BLE001
        doc["error"] = _mask(str(e), c)[:500]
    doc["duration_s"] = round(time.monotonic() - t0, 1)
    await _record(db, doc)
    if doc["ok"]:
        extra = f"\n⚠️ {doc['warning']}" if doc["warning"] else f"\nCopia esterna: {c['remote']} ✓"
        await _telegram(db, f"{'⚠️' if doc['warning'] else '✅'} <b>Backup ARGUS {'riuscito con avviso' if doc['warning'] else 'riuscito'}</b>\n"
                            f"{doc['file']} · {human(doc['size_bytes'])} · {doc['duration_s']:.0f} s{extra}")
    else:
        await _telegram(db, f"❌ <b>Backup ARGUS FALLITO</b>\n{doc['error']}")
    return doc


def latest_archive(c: dict) -> Optional[Path]:
    files = sorted(p for sub in ("daily", "weekly") for p in (c["dir"] / sub).glob("argus-*.archive.gz")
                   if NAME_RX.match(p.name)) if c["dir"].exists() else []
    return max(files, key=lambda p: p.name) if files else None


async def restore_test(db, client, full: bool = False, archive: Optional[Path] = None) -> dict:
    """Ripristina l'ultimo backup in argus_restore_test, confronta i conteggi con produzione, poi lo cancella."""
    c = cfg()
    assert RESTORE_DB != c["db"], "il DB di prova non puo' essere quello di produzione"
    t0 = time.monotonic()
    doc = {"kind": "restore_test", "at": datetime.now(timezone.utc).isoformat(), "ok": False, "error": None}
    archive = archive or latest_archive(c)
    rdb = client[RESTORE_DB]
    try:
        if not archive:
            raise RuntimeError(f"nessun backup trovato in {c['dir']}")
        doc["file"] = archive.name
        await client.drop_database(RESTORE_DB)
        with _uri_file(c) as conf:
            cmd = ["mongorestore", conf, f"--archive={archive}", "--gzip", "--quiet",
                   f"--nsFrom={c['db']}.*", f"--nsTo={RESTORE_DB}.*"]
            cmd += [f"--nsInclude={c['db']}.*"] if full else [f"--nsInclude={c['db']}.{x}" for x in MAIN_COLLECTIONS]
            r = _run(cmd, timeout=6 * 3600)
        if r.returncode != 0:
            raise RuntimeError("mongorestore fallito: " + _mask((r.stderr or r.stdout).strip()[-400:], c))
        rows, problems = [], []
        for coll in MAIN_COLLECTIONS:
            prod = await db[coll].estimated_document_count()
            rest = await rdb[coll].estimated_document_count()
            rows.append({"coll": coll, "prod": prod, "restored": rest})
            if prod > 0 and rest == 0:
                problems.append(f"{coll} vuota nel backup")
            elif prod > 0 and rest < prod * 0.5 and coll not in ("alerts", "audit_logs", "incidents"):
                problems.append(f"{coll}: {rest} nel backup contro {prod} in produzione")
        doc.update(ok=not problems, rows=rows, problems=problems)
    except Exception as e:  # noqa: BLE001
        doc["error"] = _mask(str(e), c)[:500]
    finally:
        await client.drop_database(RESTORE_DB)
    doc["duration_s"] = round(time.monotonic() - t0, 1)
    await _record(db, doc)
    await _telegram(db, ("✅ <b>Prova di ripristino backup riuscita</b>" if doc["ok"] else "❌ <b>Prova di ripristino backup FALLITA</b>") +
                    f"\n{doc.get('file') or ''} · {doc['duration_s']:.0f} s" +
                    (f"\n{doc['error']}" if doc["error"] else "") + ("\n" + "\n".join(doc.get("problems") or []) if doc.get("problems") else ""))
    return doc


async def status(db) -> dict:
    """Per Stato sistema: ultimi esiti, eta' dell'ultimo backup riuscito, destinazione configurata si'/no."""
    c = cfg()
    runs = await db.backup_runs.find({}, {"_id": 0}).sort("at", -1).to_list(15)
    last_ok = await db.backup_runs.find_one({"kind": "backup", "ok": True}, {"_id": 0}, sort=[("at", -1)])
    last_rt = await db.backup_runs.find_one({"kind": "restore_test"}, {"_id": 0, "rows": 0}, sort=[("at", -1)])
    age_h = None
    if last_ok:
        age_h = round((datetime.now(timezone.utc) - datetime.fromisoformat(last_ok["at"])).total_seconds() / 3600, 1)
    return {"remote_configured": bool(c["remote"]), "remote": c["remote"] or None, "dir": str(c["dir"]),
            "keep_daily": c["keep_daily"], "keep_weekly": c["keep_weekly"], "excluded": c["exclude"],
            "last_ok": last_ok, "last_ok_age_h": age_h, "stale": age_h is None or age_h > 26,
            "last_restore_test": last_rt, "runs": runs}


async def freshness_loop(db) -> None:
    """Leader: se alle 9 l'ultimo backup riuscito ha piu' di 26 ore (timer fermo), avvisa una volta al giorno."""
    from zoneinfo import ZoneInfo
    while True:
        try:
            local = datetime.now(ZoneInfo("Europe/Rome"))
            key = "backup_stale:" + local.date().isoformat()
            if local.hour == 9:
                st = await status(db)
                if st["stale"] and not await db.retention_runs.find_one({"_id": key}):
                    await db.retention_runs.insert_one({"_id": key, "at": datetime.now(timezone.utc)})
                    when = f"{st['last_ok_age_h']:.0f} ore fa" if st["last_ok_age_h"] is not None else "mai"
                    await _telegram(db, f"⚠️ <b>Backup ARGUS non eseguito</b>\nUltimo backup riuscito: {when}. "
                                        "Controllare il timer argus-backup sul server.")
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(900)
