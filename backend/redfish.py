"""
NOC Alert Command Center - Redfish iLO Direct Polling & Failover Service
Polls HPE iLO devices directly from the SOC backend when:
  1) Configured for direct polling (external URL available)
  2) Connector goes offline (automatic failover)
"""
import os
import json
import uuid
import logging
import httpx
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, List, Any
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from alert_filter import insert_alert_if_emit


logger = logging.getLogger("redfish")

# Le chiamate ai SINGOLI dischi/DIMM sono le più soggette a 500/503 "resource busy"
# o timeout su iLO5 sotto carico → timeout e retry dedicati (più generosi) per
# evitare di perdere risorse (es. "5 dischi ma ne arrivano 3", "4 DIMM ma 2").
RESOURCE_TIMEOUT = 30.0
RESOURCE_RETRIES = 3

FAILOVER_THRESHOLD_SECONDS = 120  # 2 minutes without heartbeat = connector offline


def _parse_redfish_drive(dr: dict) -> dict:
    """Normalizza un disco fisico da Redfish (HPE SmartStorage top-level o DMTF/Oem)."""
    cap_gb = dr.get("CapacityGB") or (round(dr.get("CapacityBytes", 0) / (1024**3), 1) if dr.get("CapacityBytes") else None) or (round(dr.get("CapacityMiB", 0) / 1024, 1) if dr.get("CapacityMiB") else None)
    _oem = dr.get("Oem", {}) or {}
    _hpe = _oem.get("Hpe", {}) or _oem.get("Hp", {}) or {}
    hours = dr.get("PowerOnHours")
    if hours is None:
        hours = _hpe.get("PowerOnHours")
    temp = dr.get("CurrentTemperatureCelsius")
    if temp is None:
        temp = _hpe.get("CurrentTemperatureCelsius")
    if temp is None:
        temp = dr.get("Temperature")
    wear = dr.get("SSDEnduranceUtilizationPercentage")
    if wear is None:
        wear = _hpe.get("SSDEnduranceUtilizationPercentage")
    if wear is None:
        life = dr.get("PredictedMediaLifeLeftPercent")
        if life is not None:
            wear = round(100 - life, 1)
    rpm = dr.get("RotationSpeedRPM") or dr.get("RotationalSpeedRpm") or _hpe.get("RotationalSpeedRpm")
    slot = (dr.get("Location")
            or dr.get("PhysicalLocation", {}).get("PartLocation", {}).get("LocationOrdinalValue")
            or _hpe.get("Location") or dr.get("Id"))
    fail = dr.get("FailurePredicted")
    if fail is None and _hpe.get("DriveStatus"):
        fail = _hpe.get("DriveStatus", {}).get("Health") not in (None, "OK")
    return {
        "slot": slot,
        "model": (dr.get("Model") or "").strip() or dr.get("Name"),
        "serial": dr.get("SerialNumber"),
        "capacity_gb": cap_gb,
        "media_type": dr.get("MediaType"),
        "interface_type": dr.get("InterfaceType") or dr.get("Protocol"),
        "health": (dr.get("Status", {}).get("Health") or "ok").lower(),
        "state": dr.get("Status", {}).get("State"),
        "failure_predicted": bool(fail),
        "rotation_rpm": rpm,
        "hours_used": hours,
        "temp_celsius": temp,
        "wear_percent": wear,
    }



class RedfishPoller:
    """
    Direct Redfish poller for HPE iLO devices.
    Supports:
    - Always-on direct polling (when iLO is reachable from backend via NAT/VPN)
    - Automatic failover when the Windows connector goes offline
    - Manual test connection from the SOC dashboard
    """

    def __init__(self, db, notification_service=None):
        self.db = db
        self.notification_service = notification_service
        self.scheduler = AsyncIOScheduler()
        self.security_manager = None

    def set_security_manager(self, sm):
        self.security_manager = sm

    async def start_scheduler(self, interval_minutes: int = 5):
        self.scheduler.add_job(
            self.poll_cycle,
            IntervalTrigger(minutes=interval_minutes),
            id='redfish_poll',
            name='Redfish Polling Job',
            replace_existing=True
        )
        self.scheduler.start()
        logger.info(f"Redfish polling scheduler started (interval: {interval_minutes} minutes)")

    def stop_scheduler(self):
        if self.scheduler.running:
            self.scheduler.shutdown()

    # ==================== MAIN POLL CYCLE ====================

    async def poll_cycle(self):
        """Main polling cycle: find devices to poll and poll them."""
        if not self.security_manager:
            return

        # Get all iLO credentials from the vault that have an external_url
        ilo_creds = await self.db.device_credentials.find(
            {"credential_type": "ilo"},
            {"_id": 0}
        ).to_list(500)

        if not ilo_creds:
            return

        # Determine which devices need direct polling.
        # === Enterprise policy (2026-04-21) ===
        # Regola: se external_url e' configurato, ARGUS POLLA SEMPRE DIRETTO.
        # Il connector resta come canale ridondante per eventuali device senza external_url
        # o per SNMP/Syslog. In questo modo, se il connector cade, i dati iLO continuano
        # ad arrivare direttamente dall'URL pubblico (requisito NOC enterprise non negoziabile).
        # Il flag "direct_poll" ora determina solo se FORZARE direct anche senza external_url
        # (caso: iLO esposto solo via connector LAN). Il flag "connector_only" (nuovo, opzionale)
        # permette di disattivare il direct e usare SOLO il connector per quel device.
        devices_to_poll = []
        for cred in ilo_creds:
            external_url = cred.get("external_url")
            direct_poll_forced = cred.get("direct_poll", False)
            connector_only = cred.get("connector_only", False)
            device_ip = cred.get("device_ip")

            if connector_only:
                # Explicit opt-out: solo connector, mai diretto
                continue
            if external_url:
                # external_url presente -> polla diretto SEMPRE (enterprise default)
                devices_to_poll.append({
                    "cred": cred,
                    "reason": "direct" if direct_poll_forced else "direct_default",
                })
            elif direct_poll_forced:
                # Forzato anche senza external_url -> prova con device_ip (LAN raggiungibile?)
                devices_to_poll.append({
                    "cred": cred,
                    "reason": "direct_forced_lan",
                })
            else:
                # Nessun external_url + non forzato -> connector-only (polling lato connector)
                # Ma se il connector e' offline, facciamo failover a... nulla. L'unica speranza
                # e' che l'admin configuri external_url.
                should_failover = await self._should_failover(device_ip)
                if should_failover:
                    logger.warning(f"Redfish {device_ip}: connector offline ma external_url non configurato, polling impossibile")

        if not devices_to_poll:
            return

        logger.info(f"Redfish direct polling: {len(devices_to_poll)} devices")

        for item in devices_to_poll:
            dev_ip = item["cred"].get("device_ip")
            dev_name = item["cred"].get("device_name") or dev_ip
            try:
                await self._poll_device(item["cred"], item["reason"])
                # Success: reset direct failure counter
                await self.db.ilo_channel_health.update_one(
                    {"device_ip": dev_ip},
                    {"$set": {
                        "device_ip": dev_ip,
                        "device_name": dev_name,
                        "client_id": item["cred"].get("client_id"),
                        "direct_last_success": datetime.now(timezone.utc).isoformat(),
                        "direct_consecutive_failures": 0,
                    }},
                    upsert=True
                )
                # Check if we should auto-resolve a "both channels down" alert
                await self._resolve_both_channels_alert(dev_ip)
            except Exception as e:
                logger.error(f"Redfish poll error for {dev_ip}: {e}")
                await self.db.ilo_channel_health.update_one(
                    {"device_ip": dev_ip},
                    {"$set": {
                        "device_ip": dev_ip,
                        "device_name": dev_name,
                        "client_id": item["cred"].get("client_id"),
                        "direct_last_failure": datetime.now(timezone.utc).isoformat(),
                        "direct_last_error": str(e)[:300],
                    }, "$inc": {"direct_consecutive_failures": 1}},
                    upsert=True
                )
                # Check both-channels-down
                await self._check_both_channels_down(item["cred"])

    async def _check_both_channels_down(self, cred: dict) -> None:
        """Crea alert critical se DIRECT poll fallisce >=3 volte consecutive
        E allo stesso tempo il connector e' offline/stale per lo stesso device.
        Thresholds: 3 failures direct (=3 min con poll 1/min) + connector stale >5 min.
        """
        device_ip = cred.get("device_ip")
        device_name = cred.get("device_name") or device_ip
        client_id = cred.get("client_id")

        health = await self.db.ilo_channel_health.find_one({"device_ip": device_ip}, {"_id": 0})
        if not health:
            return
        direct_failures = int(health.get("direct_consecutive_failures") or 0)
        if direct_failures < 3:
            return

        # Check connector-side health: stale > 5 min OR never polled
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        dps = await self.db.device_poll_status.find_one({"device_ip": device_ip}, {"_id": 0})
        connector_stale = True
        if dps and dps.get("last_update"):
            connector_stale = str(dps["last_update"]) < stale_cutoff

        if not connector_stale:
            return  # Connector is active, we only have a direct-path issue (not critical yet)

        # Dedup: only raise if no active alert in last 6h
        since = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        existing = await self.db.alerts.find_one({
            "device_ip": device_ip,
            "type": "ilo_both_channels_down",
            "status": "active",
            "created_at": {"$gte": since},
        })
        if existing:
            from alert_filter import touch_alert
            await touch_alert(self.db, {"id": existing["id"]})  # iLO ancora irraggiungibile: heartbeat
            return

        alert_doc = {
            "id": str(uuid.uuid4()),
            "client_id": client_id,
            "device_ip": device_ip,
            "device_name": device_name,
            "device_type": "ilo",
            "severity": "critical",
            "type": "ilo_both_channels_down",
            "title": f"iLO TOTAL LOSS: {device_name} — nessun canale risponde",
            "message": (
                f"CRITICAL: iLO {device_ip} ({device_name}) non risponde da entrambi i canali. "
                f"Direct poll WAN fallito {direct_failures} volte consecutive (ultimo errore: {health.get('direct_last_error','n/a')[:150]}). "
                f"Connector LAN stale o offline. Possibili cause: management board iLO in down hardware, "
                f"rack network isolation, alimentazione staccata, firewall che blocca sia WAN che LAN. "
                f"Intervento on-site richiesto."
            ),
            "source_type": "redfish_health_monitor",
            "status": "active",
            "acknowledged_by": None,
            "acknowledged_at": None,
            "resolved_at": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "raw_data": "",
        }
        await insert_alert_if_emit(self.db, alert_doc)
        # Broadcast + push
        try:
            import webpush as _wp
            await _wp.notify_new_alert(self.db, alert_doc)
        except Exception:
            pass
        # Telegram istantaneo: perdita totale iLO = guasto critico, mai in quiet queue.
        try:
            from alert_engine import notify_alert_telegram
            alert_doc["instant"] = True
            await notify_alert_telegram(self.db, alert_doc)
        except Exception:
            pass
        logger.critical(f"iLO BOTH CHANNELS DOWN: {device_name} ({device_ip})")

    async def _resolve_both_channels_alert(self, device_ip: str) -> None:
        """Auto-resolve l'alert 'ilo_both_channels_down' quando il direct poll torna a funzionare."""
        res = await self.db.alerts.update_many(
            {"device_ip": device_ip, "type": "ilo_both_channels_down", "status": "active"},
            {"$set": {
                "status": "resolved",
                "resolved_at": datetime.now(timezone.utc).isoformat(),
                "resolved_by": "auto-recovery",
                "resolution_note": "iLO direct channel back online",
            }}
        )
        if res.modified_count > 0:
            logger.info(f"iLO both-channels alert auto-resolved for {device_ip}")

    async def _should_failover(self, device_ip: str) -> bool:
        """Check if the connector responsible for this device is offline."""        # Find which client owns this device
        device = await self.db.device_poll_status.find_one(
            {"device_ip": device_ip},
            {"_id": 0, "client_id": 1}
        )
        if not device:
            # No poll status = never been polled by connector. Check managed_devices
            managed = await self.db.managed_devices.find_one(
                {"ip": device_ip},
                {"_id": 0, "client_id": 1}
            )
            if not managed:
                return True  # No connector assigned, poll directly
            client_id = managed["client_id"]
        else:
            client_id = device.get("client_id")

        if not client_id:
            return True

        # Check connector heartbeat
        connector = await self.db.connector_status.find_one(
            {"client_id": client_id},
            {"_id": 0, "last_seen": 1}
        )
        if not connector or not connector.get("last_seen"):
            return True  # No connector ever connected

        try:
            last_seen = datetime.fromisoformat(connector["last_seen"].replace("Z", "+00:00"))
            elapsed = (datetime.now(timezone.utc) - last_seen).total_seconds()
            return elapsed > FAILOVER_THRESHOLD_SECONDS
        except Exception:
            return True

    async def _poll_device(self, cred: dict, reason: str):
        """Poll a single iLO device via Redfish REST API."""
        device_ip = cred.get("device_ip", "")
        external_url = cred.get("external_url", "")
        device_name = cred.get("device_name", device_ip)

        # Decrypt credentials
        try:
            username = self.security_manager.decrypt_credential(cred["username_enc"])
            password = self.security_manager.decrypt_credential(cred["password_enc"])
        except Exception as e:
            logger.error(f"Cannot decrypt credentials for {device_ip}: {e}")
            return

        port = cred.get("port") or 443
        base_url = external_url.rstrip("/") if external_url else f"https://{device_ip}:{port}"

        logger.info(f"Polling {device_name} ({device_ip}) via {base_url} [reason={reason}]")

        result = {
            "redfish_ok": False,
            "power_watts": None,
            "bios_version": None,
            "server_model": None,
            "serial_number": None,
            "uuid": None,
            "host_name": None,
            "ilo_firmware": None,
            "ilo_license": None,
            "total_memory_gb": None,
            "memory_dimms": [],
            "network_adapters": [],
            "storage_controllers": [],
            "health_status": None,
            "temperatures": [],
            "fans": [],
            "power_supplies": [],
            "power_state": None,
            "indicator_led": None,
            "post_state": None,
            "processors": [],
            "processor_summary": None,
        }

        try:
            async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
                auth = (username, password)

                # 1. System Info
                sys_data = await self._get(client, f"{base_url}/redfish/v1/Systems/1/", auth)
                if sys_data:
                    result["redfish_ok"] = True
                    result["server_model"] = sys_data.get("Model")
                    result["serial_number"] = sys_data.get("SerialNumber")
                    result["uuid"] = sys_data.get("UUID")
                    result["host_name"] = sys_data.get("HostName")
                    result["bios_version"] = sys_data.get("BiosVersion")
                    if sys_data.get("MemorySummary"):
                        result["total_memory_gb"] = sys_data["MemorySummary"].get("TotalSystemMemoryGiB")
                    health = sys_data.get("Status", {}).get("Health", "Unknown")
                    result["health_status"] = health.lower() if health else "unknown"
                    # Power state (On/Off) + UID indicator LED
                    result["power_state"] = sys_data.get("PowerState")
                    result["indicator_led"] = sys_data.get("IndicatorLED")
                    # POST / boot state: HPE Oem PostState, fallback DMTF BootProgress
                    _oem = sys_data.get("Oem", {}) or {}
                    _hpe_sys = _oem.get("Hpe") or _oem.get("Hp") or {}
                    result["post_state"] = _hpe_sys.get("PostState") or (sys_data.get("BootProgress", {}) or {}).get("LastState")
                    # Processor summary (count/model) — quick overview even senza walk collezione
                    _psum = sys_data.get("ProcessorSummary", {}) or {}
                    result["processor_summary"] = {
                        "count": _psum.get("Count"),
                        "model": (_psum.get("Model") or "").strip() or None,
                        "cores": _psum.get("CoreCount"),
                        "health": (_psum.get("Status", {}) or {}).get("Health"),
                    }

                # 1b. Processors detail (modello / core / GHz per socket)
                try:
                    proc_col = await self._get(client, f"{base_url}/redfish/v1/Systems/1/Processors/", auth)
                    if proc_col and proc_col.get("Members"):
                        for pref in proc_col["Members"][:8]:
                            p = await self._get(client, f"{base_url}{pref['@odata.id']}", auth)
                            if not p:
                                continue
                            if (p.get("ProcessorType") or "CPU") != "CPU":
                                continue
                            result["processors"].append({
                                "socket": p.get("Socket") or p.get("Id"),
                                "model": (p.get("Model") or "").strip(),
                                "cores": p.get("TotalCores"),
                                "threads": p.get("TotalThreads"),
                                "speed_mhz": p.get("MaxSpeedMHz"),
                                "health": (p.get("Status", {}) or {}).get("Health"),
                                "state": (p.get("Status", {}) or {}).get("State"),
                            })
                except Exception as _pe:
                    logger.debug(f"processors fetch failed for {device_ip}: {_pe}")

                # 2. Power (try multiple URIs as HP/HPE changes them across iLO versions)
                power_data = None
                for power_uri in [
                    f"{base_url}/redfish/v1/Chassis/1/Power/",
                    f"{base_url}/redfish/v1/Chassis/1/Power",
                    f"{base_url}/redfish/v1/Chassis/Self/Power/",
                ]:
                    power_data = await self._get(client, power_uri, auth)
                    if power_data:
                        break
                if power_data and power_data.get("PowerControl"):
                    pc_list = power_data.get("PowerControl", [])
                    pc = pc_list[0] if pc_list else {}
                    # HP iLO sometimes uses PowerConsumedWatts, sometimes PowerMetrics.AverageConsumedWatts
                    result["power_watts"] = (
                        pc.get("PowerConsumedWatts")
                        or (pc.get("PowerMetrics") or {}).get("AverageConsumedWatts")
                        or pc.get("PowerRequestedWatts")
                    )
                    # Power supplies
                    for ps in power_data.get("PowerSupplies", []):
                        result["power_supplies"].append({
                            "name": ps.get("Name") or ps.get("Model") or "PSU",
                            "condition": (ps.get("Status", {}).get("Health") or "Unknown").lower(),
                            "state": (ps.get("Status", {}).get("State") or "Unknown"),
                            "watts": ps.get("PowerCapacityWatts") or ps.get("PowerOutputWatts"),
                            "model": ps.get("Model"),
                            "firmware": ps.get("FirmwareVersion"),
                            "serial": ps.get("SerialNumber"),
                        })
                else:
                    logger.warning(f"Redfish {device_ip}: PowerControl not found at any URI")

                # 3. Thermal (multi-URI fallback: Thermal legacy + ThermalSubsystem Redfish 2020.4+)
                # Retry up to 2 volte per device con WAN instabile (sintomo: temp/fan N/D intermittente)
                thermal = None
                for _attempt in range(2):
                    try:
                        thermal = await self._get(client, f"{base_url}/redfish/v1/Chassis/1/Thermal/", auth, timeout=20.0)
                        if thermal and (thermal.get("Temperatures") or thermal.get("Fans")):
                            break
                    except Exception as _te:
                        logger.debug(f"Thermal fetch attempt {_attempt+1} failed for {device_ip}: {_te}")
                    if _attempt == 0:
                        import asyncio as _a
                        await _a.sleep(1.0)
                # ML350 Gen10 + iLO5 3.x moderno: /ThermalSubsystem/ con sotto-endpoint separati
                if not thermal or (not thermal.get("Temperatures") and not thermal.get("Fans")):
                    ts = await self._get(client, f"{base_url}/redfish/v1/Chassis/1/ThermalSubsystem/", auth)
                    if ts:
                        merged = {"Temperatures": [], "Fans": []}
                        # Fans collection
                        fans_col = await self._get(client, f"{base_url}/redfish/v1/Chassis/1/ThermalSubsystem/Fans/", auth)
                        if fans_col and fans_col.get("Members"):
                            for ref in fans_col["Members"][:20]:
                                f = await self._get(client, f"{base_url}{ref['@odata.id']}", auth)
                                if f:
                                    # Normalize ThermalSubsystem.Fans (new schema) to legacy shape
                                    reading_pct = None
                                    if isinstance(f.get("SpeedPercent"), dict):
                                        reading_pct = f["SpeedPercent"].get("Reading")
                                    elif isinstance(f.get("Reading"), (int, float)):
                                        reading_pct = f.get("Reading")
                                    merged["Fans"].append({
                                        "Name": f.get("Name", "Fan"),
                                        "Reading": reading_pct,
                                        "Status": f.get("Status", {}),
                                    })
                        # Temperature sensors: ThermalSubsystem esposto come /Sensors/
                        sensors_col = await self._get(client, f"{base_url}/redfish/v1/Chassis/1/Sensors/", auth)
                        if sensors_col and sensors_col.get("Members"):
                            for ref in sensors_col["Members"][:80]:
                                s = await self._get(client, f"{base_url}{ref['@odata.id']}", auth)
                                if not s:
                                    continue
                                rtype = (s.get("ReadingType") or "").lower()
                                if rtype == "temperature":
                                    _th = s.get("Thresholds") or {}
                                    merged["Temperatures"].append({
                                        "Name": s.get("Name", "Sensor"),
                                        "ReadingCelsius": s.get("Reading"),
                                        "Status": s.get("Status", {}),
                                        "UpperThresholdCritical": (_th.get("UpperCaution") or {}).get("Reading"),
                                        "UpperThresholdFatal": (_th.get("UpperCritical") or {}).get("Reading"),
                                    })
                        thermal = merged
                        logger.info(f"Redfish {device_ip}: ThermalSubsystem fallback found {len(merged['Temperatures'])} temp, {len(merged['Fans'])} fans")
                if thermal:
                    for t in thermal.get("Temperatures", []):
                        # iLO omette sensori "absent" con ReadingCelsius=null. Skippiamo SOLO null/missing.
                        reading = t.get("ReadingCelsius")
                        if reading is None:
                            reading = t.get("CurrentReading")  # fallback iLO4
                        if reading is None:
                            continue
                        # State "Absent" -> skip. Ma "Enabled" con reading 0 e' valido (es. DIMM idle).
                        state = (t.get("Status", {}).get("State") or "Enabled")
                        if state.lower() in ("absent", "disabled"):
                            continue
                        result["temperatures"].append({
                            "locale": t.get("Name", "Sensor"),
                            "value": reading,
                            "condition": (t.get("Status", {}).get("Health") or "OK").lower(),
                            "upper_critical": t.get("UpperThresholdCritical"),
                            "upper_fatal": t.get("UpperThresholdFatal"),
                        })
                    for f in thermal.get("Fans", []):
                        state = (f.get("Status", {}).get("State") or "Enabled")
                        if state.lower() in ("absent", "disabled"):
                            continue
                        speed = f.get("Reading")
                        if speed is None:
                            speed = f.get("CurrentReading")
                        result["fans"].append({
                            "locale": f.get("Name", "Fan"),
                            "speed": speed,
                            "condition": (f.get("Status", {}).get("Health") or "OK").lower(),
                        })
                    logger.info(f"Redfish {device_ip}: Thermal found {len(result['temperatures'])} temp, {len(result['fans'])} fans")
                else:
                    logger.warning(f"Redfish {device_ip}: /Chassis/1/Thermal/ returned None")

                # 4. iLO Manager info (try multiple URIs)
                mgr = None
                for mgr_uri in [
                    f"{base_url}/redfish/v1/Managers/1/",
                    f"{base_url}/redfish/v1/Managers/1",
                    f"{base_url}/redfish/v1/Managers/Self/",
                ]:
                    mgr = await self._get(client, mgr_uri, auth)
                    if mgr:
                        break
                if mgr:
                    result["ilo_firmware"] = (
                        mgr.get("FirmwareVersion")
                        or mgr.get("firmwareVersion")
                        or (mgr.get("Oem", {}).get("Hpe") or mgr.get("Oem", {}).get("Hp") or {}).get("FirmwareVersion")
                    )
                    oem = mgr.get("Oem", {})
                    hpe = oem.get("Hpe") or oem.get("Hp") or {}
                    lic = hpe.get("License", {}) or {}
                    result["ilo_license"] = lic.get("LicenseString") or lic.get("LicenseType") or lic.get("Name")
                else:
                    logger.warning(f"Redfish {device_ip}: Manager info not found")

                # 5. Memory DIMMs — raccogli TUTTI i banchi popolati (CapacityMiB>0),
                #    non solo quelli con State "Enabled" (alcuni iLO riportano stati diversi).
                mem_members = await self._get_members(
                    client, f"{base_url}/redfish/v1/Systems/1/Memory/", auth, base_url,
                    timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                if mem_members:
                    _mem_total = 0.0
                    for ref in mem_members[:128]:
                        dimm = await self._get(client, f"{base_url}{ref['@odata.id']}", auth,
                                               timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                        if not dimm:
                            continue
                        cap_mib = dimm.get("CapacityMiB") or 0
                        state = (dimm.get("Status", {}) or {}).get("State")
                        # popolato = capacita' > 0 (slot vuoti = 0 / Absent)
                        if not cap_mib or cap_mib <= 0 or state == "Absent":
                            continue
                        size_gb = round(cap_mib / 1024, 1)
                        _mem_total += size_gb
                        result["memory_dimms"].append({
                            "name": dimm.get("DeviceLocator") or dimm.get("Name") or "DIMM",
                            "size_gb": size_gb,
                            "speed_mhz": dimm.get("OperatingSpeedMhz") or dimm.get("AllowedSpeedsMHz", [None])[0],
                            "type": dimm.get("MemoryDeviceType") or dimm.get("MemoryType"),
                            "rank": dimm.get("RankCount"),
                            "manufacturer": (dimm.get("Manufacturer") or "").strip() or None,
                            "part_number": (dimm.get("PartNumber") or "").strip() or None,
                            "status": (dimm.get("Status", {}) or {}).get("Health", "OK"),
                        })
                    # fallback: se MemorySummary mancava, usa la somma dei DIMM
                    if not result.get("total_memory_gb") and _mem_total > 0:
                        result["total_memory_gb"] = round(_mem_total)

                # 6. Network Adapters — due fonti:
                #    a) /Systems/1/EthernetInterfaces/ (livello OS, mostra IP/MAC ma spesso non LinkStatus su ML350)
                #    b) /Chassis/1/NetworkAdapters/.../Ports/ (livello hardware, mostra LinkStatus reale)
                # Aggreghiamo entrambi usando MAC come chiave (fallback indice).
                hw_ports_by_mac = {}
                try:
                    chassis_nics = await self._get(client, f"{base_url}/redfish/v1/Chassis/1/NetworkAdapters/", auth)
                    if chassis_nics and chassis_nics.get("Members"):
                        for adr_ref in chassis_nics["Members"][:10]:
                            adp = await self._get(client, f"{base_url}{adr_ref['@odata.id']}", auth)
                            if not adp:
                                continue
                            ports_ref = (adp.get("NetworkPorts") or adp.get("Ports") or {}).get("@odata.id")
                            if not ports_ref:
                                continue
                            ports_col = await self._get(client, f"{base_url}{ports_ref}", auth)
                            if not ports_col or not ports_col.get("Members"):
                                continue
                            for p_ref in ports_col["Members"][:10]:
                                p = await self._get(client, f"{base_url}{p_ref['@odata.id']}", auth)
                                if not p:
                                    continue
                                # LinkStatus viene esposto in modi diversi a seconda dello schema
                                l = (p.get("LinkStatus") or p.get("linkStatus") or
                                     (p.get("Status", {}).get("State") if p.get("Status") else None))
                                # MAC key
                                macs = []
                                for m_field in ("AssociatedNetworkAddresses", "NetAddressMediaMAC", "NetworkAddresses"):
                                    v = p.get(m_field)
                                    if isinstance(v, list):
                                        macs.extend([m.upper() for m in v if isinstance(m, str)])
                                    elif isinstance(v, str):
                                        macs.append(v.upper())
                                for mac_k in macs:
                                    if mac_k:
                                        hw_ports_by_mac[mac_k] = {"link_status": l, "health": (p.get("Status", {}) or {}).get("Health")}
                except Exception as e:
                    logger.debug(f"Redfish {device_ip}: NetworkAdapters fallback skipped: {e}")

                nics = await self._get(client, f"{base_url}/redfish/v1/Systems/1/EthernetInterfaces/", auth)
                if nics and nics.get("Members"):
                    for ref in nics["Members"][:16]:
                        nic = await self._get(client, f"{base_url}{ref['@odata.id']}", auth)
                        if nic:
                            # LinkStatus: "LinkUp"/"LinkDown"/"NoLink"
                            link_status = nic.get("LinkStatus") or nic.get("linkStatus") or (nic.get("Oem", {}).get("Hpe", {}) or {}).get("LinkStatus")
                            state = (nic.get("Status", {}).get("State") or "Unknown")
                            health = (nic.get("Status", {}).get("Health") or "N/A")
                            mac_key = (nic.get("MACAddress") or "").upper()
                            # Fallback su hardware port data se disponibile
                            if (not link_status or link_status.lower() == "unknown") and mac_key in hw_ports_by_mac:
                                hw = hw_ports_by_mac[mac_key]
                                link_status = hw.get("link_status") or link_status
                                if hw.get("health") and health == "N/A":
                                    health = hw["health"]
                            # Se stato NIC e' Enabled + LinkStatus LinkUp -> health = OK
                            if health in ("N/A", "?", None) and state == "Enabled" and str(link_status).lower() in ("linkup", "up"):
                                health = "OK"
                            result["network_adapters"].append({
                                "name": nic.get("Name", "NIC"),
                                "mac": nic.get("MACAddress"),
                                "speed_mbps": nic.get("SpeedMbps"),
                                "status": health,
                                "state": state,
                                "link_status": link_status or "unknown",
                                "ipv4": (nic.get("IPv4Addresses", [{}])[0].get("Address") if nic.get("IPv4Addresses") else None),
                                "vlan": ((nic.get("VLAN", {}) or {}).get("VLANId") if nic.get("VLAN") else None),
                                "fqdn": nic.get("FQDN"),
                            })

                # 7. Storage (SmartStorage + Storage DMTF + physical drives)
                # Try multiple URI patterns — iLO 4/5/6 differ:
                # - iLO 4 Gen9: /Systems/1/SmartStorage/ArrayControllers/
                # - iLO 5 Gen10+: /Systems/1/Storage/ (DMTF) OR /Systems/1/SmartStorage/
                # - iLO 6 Gen11: /Systems/1/Storage/
                storage_uris = [
                    f"{base_url}/redfish/v1/Systems/1/SmartStorage/ArrayControllers/",
                    f"{base_url}/redfish/v1/Systems/1/Storage/",
                    f"{base_url}/redfish/v1/Systems/1/Storage",           # no trailing slash
                    f"{base_url}/redfish/v1/Chassis/1/Storage/",
                    f"{base_url}/redfish/v1/Systems/1/SmartStorage/",     # wrapper index
                ]
                storage_found_any = False
                for st_uri in storage_uris:
                    if storage_found_any and len(result["storage_controllers"]) >= 2:
                        # Already got good data from previous URI, skip redundant ones
                        break
                    storage = await self._get(client, st_uri, auth)
                    if not (storage and storage.get("Members")):
                        continue
                    for ref in storage["Members"][:8]:
                        ctrl = await self._get(client, f"{base_url}{ref['@odata.id']}", auth)
                        if not ctrl:
                            continue
                        # For SmartStorage index ("/SmartStorage/") follow ArrayControllers link
                        if "ArrayControllers" in (ctrl.get("Links") or {}):
                            arr_uri = ctrl["Links"]["ArrayControllers"].get("@odata.id")
                            if arr_uri:
                                arr_coll = await self._get(client, f"{base_url}{arr_uri}", auth)
                                if arr_coll and arr_coll.get("Members"):
                                    for arr_ref in arr_coll["Members"][:8]:
                                        arr_ctrl = await self._get(client, f"{base_url}{arr_ref['@odata.id']}", auth)
                                        if arr_ctrl:
                                            ctrl = arr_ctrl
                                            ref = arr_ref
                                            break
                        ctrl_info = {
                            "name": ctrl.get("Model") or ctrl.get("Name") or "Controller",
                            "firmware": (ctrl.get("FirmwareVersion") or {}).get("Current", {}).get("VersionString") if isinstance(ctrl.get("FirmwareVersion"), dict) else ctrl.get("FirmwareVersion"),
                            "status": (ctrl.get("Status", {}).get("Health") or "OK"),
                            "health": (ctrl.get("Status", {}).get("Health") or "OK").lower(),
                            "logical_drives": [],
                            "drives": [],
                        }
                        # Logical drives (HP SmartStorage + DMTF Volumes)
                        for ld_sub in ["LogicalDrives/", "Volumes/"]:
                            ld_path = ref['@odata.id'].rstrip('/') + '/' + ld_sub
                            ld_members = await self._get_members(
                                client, f"{base_url}{ld_path}", auth, base_url,
                                timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                            if ld_members:
                                for ldref in ld_members:
                                    ld = await self._get(client, f"{base_url}{ldref['@odata.id']}", auth,
                                                         timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                                    if ld:
                                        cap_mib = ld.get("CapacityMiB")
                                        cap_bytes = ld.get("CapacityBytes")
                                        cap_gb = round(cap_mib / 1024, 1) if cap_mib else (round(cap_bytes / (1024**3), 1) if cap_bytes else None)
                                        ctrl_info["logical_drives"].append({
                                            "name": ld.get("LogicalDriveName") or ld.get("Name") or "LUN",
                                            "capacity_gb": cap_gb,
                                            "raid": ld.get("Raid") or ld.get("RAIDType"),
                                            "status": (ld.get("Status", {}).get("Health") or "OK"),
                                        })
                        # Physical drives (HP DiskDrives + DMTF Drives)
                        # Also honor controller-level Drives[] reference array
                        drive_refs = []
                        for dr_sub in ["DiskDrives/", "Drives/"]:
                            dr_path = ref['@odata.id'].rstrip('/') + '/' + dr_sub
                            dr_members = await self._get_members(
                                client, f"{base_url}{dr_path}", auth, base_url,
                                timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                            if dr_members:
                                drive_refs.extend(dr_members)
                        # DMTF: controller may have Drives[] inline
                        for dr_inline in (ctrl.get("Drives") or []):
                            if isinstance(dr_inline, dict) and "@odata.id" in dr_inline:
                                drive_refs.append(dr_inline)
                        # Dedupe by @odata.id
                        seen_ids = set()
                        unique_refs = []
                        for dref in drive_refs:
                            did = dref.get("@odata.id")
                            if did and did not in seen_ids:
                                seen_ids.add(did)
                                unique_refs.append(dref)
                        for drref in unique_refs[:64]:
                            dr = await self._get(client, f"{base_url}{drref['@odata.id']}", auth,
                                                 timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                            if not dr:
                                continue
                            ctrl_info["drives"].append(_parse_redfish_drive(dr))
                        # Only append if we actually got at least 1 drive or logical_drive
                        # (avoid empty controller shells that happen on timeouts mid-request)
                        if ctrl_info["drives"] or ctrl_info["logical_drives"] or ctrl_info["name"] != "Controller":
                            result["storage_controllers"].append(ctrl_info)
                            storage_found_any = True

                # HPE: dischi presenti ma non assegnati ad alcun array (spare/unconfigured)
                # + dischi in modalità HBA (non-RAID). Entrambi gli endpoint vanno letti:
                # prima si fermava dopo il primo → i dischi HBA potevano sparire.
                try:
                    spare = {"name": "Dischi non assegnati / spare / HBA", "firmware": None,
                             "status": "OK", "health": "ok", "logical_drives": [], "drives": []}
                    seen_slots = {d.get("slot") for c in result["storage_controllers"] for d in c.get("drives", [])}
                    for unc_uri in [
                        f"{base_url}/redfish/v1/Systems/1/SmartStorage/UnconfiguredDrives/",
                        f"{base_url}/redfish/v1/Systems/1/SmartStorage/HostBusAdapters/",
                    ]:
                        unc_members = await self._get_members(
                            client, unc_uri, auth, base_url,
                            timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                        for uref in unc_members[:64]:
                            dr = await self._get(client, f"{base_url}{uref['@odata.id']}", auth,
                                                 timeout=RESOURCE_TIMEOUT, retries=RESOURCE_RETRIES)
                            if not dr:
                                continue
                            pd = _parse_redfish_drive(dr)
                            if pd["slot"] not in seen_slots:
                                seen_slots.add(pd["slot"])
                                spare["drives"].append(pd)
                    if spare["drives"]:
                        result["storage_controllers"].append(spare)
                except Exception as _ue:
                    logger.debug(f"unconfigured drives fetch failed {device_ip}: {_ue}")

                # Riepilogo raccolta storage (utile per verificare "dischi mancanti")
                try:
                    _nc = len(result["storage_controllers"])
                    _nd = sum(len(c.get("drives", [])) for c in result["storage_controllers"])
                    _nl = sum(len(c.get("logical_drives", [])) for c in result["storage_controllers"])
                    logger.info(f"iLO storage {device_ip}: {_nc} controller, {_nd} dischi fisici, {_nl} volumi logici")
                except Exception:
                    pass

        except httpx.TimeoutException:
            logger.warning(f"Timeout polling {device_ip}")
        except httpx.ConnectError:
            logger.warning(f"Connection refused for {device_ip}")
        except Exception as e:
            logger.error(f"Unexpected error polling {device_ip}: {e}")

        # Save results to device_poll_status (same as connector does)
        now_iso = datetime.now(timezone.utc).isoformat()
        if result["redfish_ok"]:
            # Stale-fallback pre-persistence: se Thermal sub-endpoint ha fallito (temperatures/fans vuoti)
            # MA il poll principale e' andato a buon fine (power_watts presente), riusa l'ultimo snapshot
            # valido per evitare UI N/D intermittente su WAN instabile.
            if (not result.get("temperatures") or not result.get("fans")) and result.get("power_watts") is not None:
                try:
                    last = await self.db.ilo_telemetry.find_one(
                        {"device_ip": device_ip, "$or": [{"temperatures.0": {"$exists": True}}, {"fans.0": {"$exists": True}}]},
                        {"_id": 0, "temperatures": 1, "fans": 1, "timestamp": 1},
                        sort=[("timestamp", -1)]
                    )
                    if last:
                        last_ts = last.get("timestamp")
                        age_min = 999
                        if isinstance(last_ts, datetime):
                            if last_ts.tzinfo is None:
                                last_ts = last_ts.replace(tzinfo=timezone.utc)
                            age_min = (datetime.now(timezone.utc) - last_ts).total_seconds() / 60.0
                        if age_min < 30:
                            if not result.get("temperatures") and last.get("temperatures"):
                                result["temperatures"] = [
                                    {"locale": t.get("name"), "value": t.get("celsius"), "condition": t.get("health") or "OK", "stale": True,
                                     "upper_critical": t.get("upper_critical"), "upper_fatal": t.get("upper_fatal")}
                                    for t in last["temperatures"] if t.get("celsius") is not None
                                ]
                                logger.info(f"Redfish {device_ip}: Thermal stale-fallback applied ({len(result['temperatures'])} sensors, age {age_min:.1f}min)")
                            if not result.get("fans") and last.get("fans"):
                                result["fans"] = [
                                    {"locale": f.get("name"), "speed": f.get("rpm_percent"), "condition": f.get("health") or "OK", "stale": True}
                                    for f in last["fans"] if f.get("rpm_percent") is not None
                                ]
                                logger.info(f"Redfish {device_ip}: Fans stale-fallback applied ({len(result['fans'])} fans, age {age_min:.1f}min)")
                except Exception as _fbe:
                    logger.debug(f"stale-fallback error for {device_ip}: {_fbe}")

            update_doc = {
                "device_ip": device_ip,
                "device_name": device_name,
                "reachable": True,
                "monitor_type": "redfish_direct",
                "polling_source": reason,
                "device_class": "hpe-ilo",
                "redfish": {
                    "power_watts": result["power_watts"],
                    "bios_version": result["bios_version"],
                    "server_model": result["server_model"],
                    "serial_number": result["serial_number"],
                    "uuid": result["uuid"],
                    "host_name": result.get("host_name"),
                    "ilo_firmware": result["ilo_firmware"],
                    "ilo_license": result["ilo_license"],
                    "total_memory_gb": result["total_memory_gb"],
                    "memory_dimms": result["memory_dimms"],
                    "network_adapters": result["network_adapters"],
                    "storage_controllers": result["storage_controllers"],
                    "power_state": result["power_state"],
                    "indicator_led": result["indicator_led"],
                    "post_state": result["post_state"],
                    "processors": result["processors"],
                    "processor_summary": result["processor_summary"],
                },
                "hardware": {
                    "health_status": result["health_status"],
                    "temperatures": result["temperatures"],
                    "fans": result["fans"],
                    "power_supplies": result["power_supplies"],
                },
                "last_poll": now_iso,
                "updated_at": now_iso,
            }

            # Find client_id for this device (3-layer lookup + smart fallback)
            # 1) Prefer client_id from the vault credential (most reliable for new devices)
            # 2) Fallback to existing device_poll_status client_id
            # 3) Fallback to managed_devices client_id
            # 4) Fallback to discovered_endpoints (LLDP/MAC table from any connector)
            # 5) Last resort: if only one client exists in the system, use that one
            client_id_to_set = cred.get("client_id")
            if not client_id_to_set:
                existing = await self.db.device_poll_status.find_one(
                    {"device_ip": device_ip}, {"_id": 0, "client_id": 1}
                )
                if existing and existing.get("client_id"):
                    client_id_to_set = existing["client_id"]
            if not client_id_to_set:
                md = await self.db.managed_devices.find_one(
                    {"ip": device_ip}, {"_id": 0, "client_id": 1}
                )
                if md and md.get("client_id"):
                    client_id_to_set = md["client_id"]
            if not client_id_to_set:
                # Look in discovered endpoints (LLDP/MAC table from any connector's topology)
                ep = await self.db.discovered_endpoints.find_one(
                    {"ip": device_ip}, {"_id": 0, "client_id": 1}
                )
                if ep and ep.get("client_id"):
                    client_id_to_set = ep["client_id"]
            if not client_id_to_set:
                # Last resort: single-client installation -> auto-assign
                all_clients = await self.db.clients.find({}, {"_id": 0, "id": 1}).to_list(10)
                if len(all_clients) == 1:
                    client_id_to_set = all_clients[0]["id"]
                    logger.info(f"Redfish {device_ip}: auto-assigned to single client {client_id_to_set}")
            if client_id_to_set:
                update_doc["client_id"] = client_id_to_set
                update_doc["device_type"] = "ilo"
                # Auto-heal: also update the Vault credential so next polls don't need fallback logic
                if not cred.get("client_id"):
                    try:
                        await self.db.device_credentials.update_one(
                            {"device_ip": device_ip, "credential_type": "ilo"},
                            {"$set": {"client_id": client_id_to_set}}
                        )
                        logger.info(f"Vault cred for {device_ip} auto-assigned to client {client_id_to_set}")
                    except Exception as e:
                        logger.warning(f"Vault cred auto-heal failed: {e}")
            else:
                logger.warning(f"Redfish {device_ip}: could not determine client_id — alerts will be orphan")

            # === STALE-BUT-GOOD fallback for storage/memory/network ===
            # Redfish endpoints /Storage /Memory /EthernetInterfaces sometimes timeout
            # or return empty payloads intermittently (especially iLO 5 Gen10 under load).
            # Never overwrite last-good data with empty — keep stale with a flag.
            prev = await self.db.device_poll_status.find_one(
                {"device_ip": device_ip},
                {"_id": 0, "redfish": 1, "hardware": 1}
            ) or {}
            prev_rf = (prev.get("redfish") or {})

            def _keep_if_empty(new_list, prev_list, label):
                """Return new_list if not empty; else return prev_list with stale flag."""
                if new_list and len(new_list) > 0:
                    return new_list
                if prev_list and len(prev_list) > 0:
                    # Mark each item as stale
                    stale_list = []
                    for item in prev_list:
                        item_copy = dict(item)
                        item_copy["stale"] = True
                        stale_list.append(item_copy)
                    logger.info(f"Redfish {device_ip}: {label} empty, keeping {len(stale_list)} stale items")
                    return stale_list
                return new_list  # both empty → really no data

            update_doc["redfish"]["storage_controllers"] = _keep_if_empty(
                result["storage_controllers"], prev_rf.get("storage_controllers") or [], "storage"
            )
            update_doc["redfish"]["memory_dimms"] = _keep_if_empty(
                result["memory_dimms"], prev_rf.get("memory_dimms") or [], "memory"
            )
            update_doc["redfish"]["network_adapters"] = _keep_if_empty(
                result["network_adapters"], prev_rf.get("network_adapters") or [], "network"
            )

            # Track when each subsystem was last fully fresh (so UI can show "fresh vs N min ago")
            if result["storage_controllers"]:
                update_doc["redfish"]["storage_last_good_at"] = now_iso
            if result["memory_dimms"]:
                update_doc["redfish"]["memory_last_good_at"] = now_iso
            if result["network_adapters"]:
                update_doc["redfish"]["network_last_good_at"] = now_iso

            await self.db.device_poll_status.update_one(
                {"device_ip": device_ip},
                {"$set": update_doc},
                upsert=True
            )

            # Historical metrics (compact, per backward compat con charts esistenti)
            main_temp = result["temperatures"][0]["value"] if result["temperatures"] else None
            await self.db.device_metrics_history.insert_one({
                "client_id": client_id_to_set,
                "device_ip": device_ip,
                "timestamp": now_iso,
                "power_watts": result["power_watts"],
                "temperature": main_temp,
            })

            # NEW: Full telemetry snapshot per grafici real-time enterprise.
            # Storage completo di temperature[], fans[], power_supplies[], health,
            # per permettere grafici multi-sensore in frontend (sparklines).
            # Nota: stale-fallback gia' applicato a result sopra.
            try:
                now_dt = datetime.now(timezone.utc)
                temp_src = result.get("temperatures") or []
                fan_src = result.get("fans") or []
                any_stale = any(t.get("stale") for t in temp_src) or any(f.get("stale") for f in fan_src)
                telemetry_doc = {
                    "client_id": client_id_to_set,
                    "device_ip": device_ip,
                    "device_name": device_name,
                    "source": "REDFISH_DIRECT" if reason == "direct" else "REDFISH_FAILOVER",
                    "timestamp": now_dt,
                    "power_watts": result.get("power_watts"),
                    "health_status": result.get("health_status"),
                    "temperatures": [
                        {"name": t.get("locale"), "celsius": t.get("value"), "health": t.get("condition"), "stale": bool(t.get("stale")),
                         "upper_critical": t.get("upper_critical"), "upper_fatal": t.get("upper_fatal")}
                        for t in temp_src if t.get("value") is not None
                    ],
                    "fans": [
                        {"name": f.get("locale"), "rpm_percent": f.get("speed"), "health": f.get("condition"), "stale": bool(f.get("stale"))}
                        for f in fan_src if f.get("speed") is not None
                    ],
                    "power_supplies": result.get("power_supplies") or [],
                    "thermal_fetch_failed": any_stale,
                }
                await self.db.ilo_telemetry.insert_one(telemetry_doc)
            except Exception as _e:
                logger.warning(f"ilo_telemetry insert failed for {device_ip}: {_e}")

            # Generate alerts for critical conditions
            await self._check_alerts(device_ip, device_name, result, client_id_to_set)

            # Firmware compliance check (iLO + BIOS vs catalog)
            try:
                from routes.firmware_catalog import check_firmware_compliance
                fc = await check_firmware_compliance(
                    result.get("server_model"),
                    result.get("ilo_firmware"),
                    result.get("bios_version"),
                )
                # Store compliance summary on device_poll_status for frontend badge
                await self.db.device_poll_status.update_one(
                    {"device_ip": device_ip},
                    {"$set": {"firmware_compliance": fc}}
                )
                # Upsert patch_status row for Patch Compliance dashboard integration
                critical_count = sum(1 for c in (fc.get("components") or []) if c.get("status") == "critical_outdated")
                outdated_count = sum(1 for c in (fc.get("components") or []) if c.get("status") in ("outdated", "critical_outdated"))
                all_cves = []
                for c in (fc.get("components") or []):
                    all_cves.extend(c.get("cve_list") or [])
                await self.db.patch_status.update_one(
                    {"device_ip": device_ip},
                    {"$set": {
                        "device_ip": device_ip,
                        "client_id": client_id_to_set,
                        "os_name": result.get("server_model"),
                        "firmware_version": f"iLO {result.get('ilo_firmware')} / BIOS {result.get('bios_version')}",
                        "pending_patches": outdated_count,
                        "critical_patches": critical_count,
                        "cve_count": len(all_cves),
                        "cve_list": all_cves[:50],
                        "last_check_at": now_iso,
                        "source": "redfish_firmware_compliance",
                    }, "$setOnInsert": {"id": str(uuid.uuid4()), "created_at": now_iso}},
                    upsert=True
                )
                # If critical, create a specific alert (dedupe via fingerprint)
                if fc.get("overall_status") == "critical":
                    from datetime import timedelta as _td
                    since = (datetime.now(timezone.utc) - _td(hours=6)).isoformat()
                    existing = await self.db.alerts.find_one({
                        "device_ip": device_ip,
                        "type": "firmware_critical_outdated",
                        "created_at": {"$gte": since},
                    })
                    if not existing:
                        alert_doc = {
                            "id": str(uuid.uuid4()),
                            "client_id": client_id_to_set,
                            "device_ip": device_ip,
                            "device_name": device_name,
                            "device_type": "ilo",
                            "severity": fc.get("severity", "high"),
                            "type": "firmware_critical_outdated",
                            "title": f"Firmware critical outdated — {device_name}",
                            "message": f"Versione iLO/BIOS sotto min_safe_version. CVE aperte: {len(all_cves)}. Aggiornamento raccomandato urgente.",
                            "source_type": "redfish",
                            "status": "active",
                            "acknowledged_by": None,
                            "acknowledged_at": None,
                            "resolved_at": None,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                            "raw_data": "",
                        }
                        _fw_emitted = await insert_alert_if_emit(self.db, alert_doc)
                        if _fw_emitted:
                            try:
                                import webpush as _wp
                                await _wp.notify_new_alert(self.db, alert_doc)
                            except Exception:
                                pass
                            # Firmware critico obsoleto → Telegram (force_telegram
                            # bypassa la soglia). NON instant: rispetta le quiet hours
                            # (non è un guasto live, può attendere il digest notturno).
                            try:
                                from alert_engine import notify_alert_telegram
                                alert_doc["force_telegram"] = True
                                await notify_alert_telegram(self.db, alert_doc)
                            except Exception as _te:
                                logger.debug(f"iLO firmware telegram dispatch failed: {_te}")
            except Exception as _fe:
                logger.warning(f"firmware compliance check failed for {device_ip}: {_fe}")

            logger.info(f"Redfish OK: {device_name} | {result['server_model']} | {result['power_watts']}W | Health: {result['health_status']}")
        else:
            logger.warning(f"Redfish failed for {device_name} ({device_ip})")

    async def _check_alerts(self, device_ip: str, device_name: str, result: dict, client_id: Optional[str] = None):
        """Generate alerts for critical iLO conditions."""
        alerts = []

        # Overall health
        if result["health_status"] and result["health_status"] not in ("ok", "unknown"):
            alerts.append({
                "severity": "critical",
                "title": f"iLO Health {result['health_status'].upper()}",
                "message": f"Server {device_name} ({device_ip}) stato salute: {result['health_status']}",
            })

        # Temperature sensors — titolo STABILE (il valore va nel messaggio, non nel
        # titolo, altrimenti 78°C→79°C aprirebbe un nuovo alert ad ogni grado → flood).
        # Soglie: override device (inlet per i sensori di aria in ingresso, altrimenti
        # generale) > cliente-per-tipo > profilo iLO > default 65/75.
        _tw_gen, _tc_gen, _tw_in, _tc_in = 65.0, 75.0, 65.0, 75.0
        _has_dev_override = False
        try:
            from hardware_alerts import resolve_temp_thresholds as _rtt
            _md = await self.db.managed_devices.find_one(
                {**({"client_id": client_id} if client_id else {}),
                 "$or": [{"ip": device_ip}, {"ip_address": device_ip}]},
                {"_id": 0, "temp_warn_c": 1, "temp_crit_c": 1,
                 "inlet_temp_warn_c": 1, "inlet_temp_crit_c": 1, "device_type": 1}) or {}
            _has_dev_override = isinstance(_md.get("temp_warn_c"), (int, float))
            _dt = _md.get("device_type") or "ilo"
            _dov = {"warn": _md.get("temp_warn_c"), "crit": _md.get("temp_crit_c"),
                    "inlet_warn": _md.get("inlet_temp_warn_c"), "inlet_crit": _md.get("inlet_temp_crit_c")}
            _cbt = {}
            if client_id:
                _at = await self.db.alert_thresholds.find_one(
                    {"client_id": client_id}, {"_id": 0, "temp_by_type": 1}) or {}
                _cbt = _at.get("temp_by_type") or {}
            _tw_gen, _tc_gen = _rtt({}, _dt, _dov, _cbt, kind="general", fallback=(65.0, 75.0))
            _tw_in, _tc_in = _rtt({}, _dt, _dov, _cbt, kind="inlet", fallback=(_tw_gen, _tc_gen))
        except Exception:
            pass
        for t in result["temperatures"]:
            _loc = (t.get("locale") or t.get("name") or "").lower()
            _is_inlet = any(k in _loc for k in ("inlet", "intake", "ambient", "ingress"))
            _tw = _tw_in if _is_inlet else _tw_gen
            _tc = _tc_in if _is_inlet else _tc_gen
            _src = ""
            # Sensori interni (CPU, chipset, controller, PCI…): l'iLO conosce la soglia vera
            # di ogni componente → usala al posto della soglia generica, salvo override manuale.
            _uc, _uf = t.get("upper_critical"), t.get("upper_fatal")
            if not _is_inlet and not _has_dev_override and isinstance(_uc, (int, float)) and _uc > 0:
                _tw = float(_uc)
                _tc = float(_uf) if isinstance(_uf, (int, float)) and _uf > _uc else _tw + 10
                _src = "iLO "
            if _tc is not None and t["value"] > _tc:
                alerts.append({
                    "severity": "critical",
                    "title": "Temperatura critica",
                    "message": f"{t['locale']} su {device_name} ({device_ip}): {t['value']}C (soglia {_src}critica {_tc:.0f}C)",
                })
            elif _tw is not None and t["value"] > _tw:
                alerts.append({
                    "severity": "high",
                    "title": "Temperatura elevata",
                    "message": f"{t['locale']} su {device_name} ({device_ip}): {t['value']}C (soglia {_src}{_tw:.0f}C)",
                })

        # Fans
        for f in result["fans"]:
            if f["condition"] not in ("ok", "n/a"):
                alerts.append({
                    "severity": "high",
                    "title": f"Ventola {f['condition']}",
                    "message": f"{f['locale']} su {device_name} ({device_ip}): {f['condition']}",
                })

        # Power supplies
        for ps in result["power_supplies"]:
            if ps["condition"] not in ("ok", "n/a"):
                alerts.append({
                    "severity": "critical",
                    "title": f"Alimentatore {ps['condition']}",
                    "message": f"{ps['name']} su {device_name} ({device_ip}): {ps['condition']}",
                })

        # Storage controllers + drives
        for ctrl in (result.get("storage_controllers") or []):
            ctrl_health = (ctrl.get("health") or "").lower()
            ctrl_status = (ctrl.get("status") or "").lower()
            if ctrl_health and ctrl_health not in ("ok", "unknown", ""):
                alerts.append({
                    "severity": "critical",
                    "title": f"Controller RAID {ctrl_health.upper()}",
                    "message": f"Controller '{ctrl.get('name','?')}' su {device_name} ({device_ip}): stato {ctrl_health}" +
                               (f" ({ctrl_status})" if ctrl_status else ""),
                })
            for dr in (ctrl.get("drives") or []):
                drive_health = (dr.get("health") or "").lower()
                drive_state = (dr.get("state") or "").lower()
                drive_failed = bool(dr.get("failure_predicted"))
                label = dr.get("model") or dr.get("name") or "disco"
                # Stati che indicano un disco GUASTO/OFFLINE anche quando l'health
                # resta "ok"/null (comune su HPE: array degradato ma health drive OK).
                bad_states = {"failed", "standbyoffline", "unavailableoffline", "offline", "absent"}
                if drive_health and drive_health not in ("ok", "unknown", ""):
                    alerts.append({
                        "severity": "critical", "force": True,
                        "title": f"Disco {drive_health.upper()}: {label}",
                        "message": f"Disco {label} (slot {dr.get('slot','?')}) su {device_name} ({device_ip}): health={drive_health}, state={drive_state or 'n/a'}",
                    })
                elif drive_state in bad_states:
                    alerts.append({
                        "severity": "critical", "force": True,
                        "title": f"Disco GUASTO/OFFLINE: {label}",
                        "message": f"Disco {label} (slot {dr.get('slot','?')}) su {device_name} ({device_ip}): stato={drive_state} (health riportato: {drive_health or 'n/a'}). Verifica RAID/array.",
                    })
                elif drive_failed:
                    alerts.append({
                        "severity": "high", "force": True,
                        "title": f"Disco guasto previsto: {label}",
                        "message": f"Disco {label} (slot {dr.get('slot','?')}) su {device_name} ({device_ip}): SMART prevede guasto imminente",
                    })

        # Memory DIMMs
        for dimm in (result.get("memory_dimms") or []):
            dimm_health = (dimm.get("health") or "").lower()
            if dimm_health and dimm_health not in ("ok", "unknown", "") and dimm.get("capacity_mb", 0) > 0:
                alerts.append({
                    "severity": "critical",
                    "title": f"DIMM Memoria {dimm_health.upper()}",
                    "message": f"DIMM '{dimm.get('name','?')}' ({dimm.get('capacity_mb',0)}MB) su {device_name} ({device_ip}): {dimm_health}",
                })

        # Network adapters (NIC link status)
        for nic in (result.get("network_adapters") or []):
            nic_health = (nic.get("health") or "").lower()
            link_status = (nic.get("link_status") or "").lower()
            nic_name = nic.get("name") or nic.get("id") or "NIC"
            # Alert only on configured/connected NICs that went down
            if link_status == "linkdown" and nic.get("speed_mbps"):
                alerts.append({
                    "severity": "high", "force": False,
                    "title": f"Link LAN DOWN: {nic_name}",
                    "message": f"Interfaccia {nic_name} ({nic.get('mac','?')}) su {device_name} ({device_ip}): link DOWN",
                })
            elif nic_health and nic_health not in ("ok", "unknown", ""):
                alerts.append({
                    "severity": "high", "force": False,
                    "title": f"NIC {nic_health.upper()}: {nic_name}",
                    "message": f"Interfaccia {nic_name} su {device_name} ({device_ip}): health={nic_health}",
                })

        for alert in alerts:
            existing = await self.db.alerts.find_one({
                "device_ip": device_ip,
                "source_type": "redfish_direct",
                "title": alert["title"],
                "status": "active",
            })
            if existing:
                from alert_filter import touch_alert
                await touch_alert(self.db, {"id": existing["id"]})
            if not existing:
                _rf_alert = {
                    "id": str(uuid.uuid4()),
                    "client_id": client_id,
                    "device_ip": device_ip,
                    "device_name": device_name,
                    "device_type": "ilo",
                    "severity": alert["severity"],
                    "source_type": "redfish_direct",
                    "title": alert["title"],
                    "message": alert["message"],
                    "status": "active",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                # Guasti hardware fisici (disco/RAID/PSU/DIMM/temperatura/salute)
                # → force=True: bypassano silenziamento e manutenzione (un disco
                # guasto NON deve mai essere soppresso). NIC link → silenziabile.
                _force = alert.get("force", True)
                _emitted = await insert_alert_if_emit(self.db, _rf_alert, force=_force)
                if not _emitted:
                    continue
                try:
                    import webpush as _wp
                    await _wp.notify_new_alert(self.db, _rf_alert)
                except Exception:
                    pass
                # Telegram: TUTTI i guasti hardware iLO sono importanti → arrivano
                # sempre su Telegram (force_telegram bypassa la soglia "critical") e
                # sono ISTANTANEI (bypassano quiet hours e manutenzione). Il NIC-link
                # (force=False) resta comunque silenziabile a livello di device
                # tramite insert_alert_if_emit sopra.
                try:
                    from alert_engine import notify_alert_telegram
                    _rf_alert["instant"] = True
                    _rf_alert["force_telegram"] = True
                    await notify_alert_telegram(self.db, _rf_alert)
                except Exception as _te:
                    logger.debug(f"iLO telegram dispatch failed: {_te}")
                # CRITICAL: broadcast WebSocket per UI live-refresh (altrimenti gli
                # alert iLO appaiono solo al prossimo refresh manuale della pagina).
                # Gli altri moduli (alerts, ingestion, backup) fanno gia' questo.
                try:
                    from deps import manager as _mgr
                    _broadcast_alert = dict(_rf_alert)
                    _broadcast_alert.pop("_id", None)
                    await _mgr.broadcast({"type": "new_alert", "alert": _broadcast_alert})
                except Exception as _e:
                    logger.debug(f"WS broadcast failed: {_e}")

        # AUTO-RESOLVE + RIENTRO: chiudi gli alert iLO attivi la cui condizione non
        # è più presente in questo poll (es. PSU tornato OK). Invia UN messaggio di
        # rientro su Telegram solo se il problema era stato notificato. Gira solo su
        # poll RIUSCITO (dati freschi), quindi non risolve per errore se l'iLO è giù.
        try:
            current_titles = {a["title"] for a in alerts}
            active = await self.db.alerts.find(
                {"device_ip": device_ip, "source_type": "redfish_direct", "status": "active"},
                {"_id": 0},
            ).to_list(200)
            for act in active:
                if act.get("title") in current_titles:
                    continue  # ancora in corso → non toccare
                await self.db.alerts.update_one(
                    {"id": act["id"]},
                    {"$set": {"status": "resolved", "resolved_at": datetime.now(timezone.utc).isoformat(),
                              "resolution_reason": "recovered", "resolution_note": "Rientrato: condizione non più presente al poll iLO"}},
                )
                if act.get("telegram_notified"):
                    try:
                        from alert_engine import notify_recovery_telegram
                        await notify_recovery_telegram(self.db, act)
                    except Exception as _re:
                        logger.debug(f"iLO recovery telegram failed: {_re}")
        except Exception as _are:
            logger.debug(f"iLO auto-resolve failed {device_ip}: {_are}")

    async def _get(self, client: httpx.AsyncClient, url: str, auth: tuple, timeout: float = None, retries: int = 2) -> Optional[dict]:
        """Safe GET request con RETRY sui fallimenti transitori.

        v2026-06: prima scartava OGNI errore silenziosamente (except: pass → None)
        senza ritentare → su iLO raggiunte via WAN i singoli GET (es. ogni disco è
        una richiesta separata) andavano in timeout/reset e la risorsa spariva →
        dati parziali (es. "5 dischi ma ne mostro 2"). Ora:
          - 200 → ritorna JSON
          - 401/403/404 → None immediato (permanente, non ritenta)
          - ConnectError → None immediato (host giù, fail-fast)
          - timeout / 5xx / altro transitorio → ritenta fino a `retries` volte
        """
        for attempt in range(retries + 1):
            try:
                if timeout is not None:
                    r = await client.get(url, auth=auth, timeout=timeout)
                else:
                    r = await client.get(url, auth=auth)
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (401, 403, 404):
                    return None  # errore permanente → inutile ritentare
                # 5xx / 429 / altro → transitorio, ritenta
            except httpx.ConnectError:
                return None  # host irraggiungibile → fail-fast (no retry lento)
            except Exception:
                pass  # timeout / reset / parse → ritenta
            if attempt < retries:
                await asyncio.sleep(0.4 * (attempt + 1))
        return None

    async def _get_members(self, client: httpx.AsyncClient, url: str, auth: tuple,
                           base_url: str, timeout: float = None, retries: int = 2, max_pages: int = 20) -> list:
        """GET di una collection Redfish seguendo Members@odata.nextLink (paginazione).
        Ritorna la lista COMPLETA dei Members. Senza questo, collection paginate
        (dischi/DIMM su chassis densi) venivano troncate alla prima pagina."""
        members: list = []
        next_url = url
        pages = 0
        seen = set()
        while next_url and pages < max_pages:
            if next_url in seen:
                break
            seen.add(next_url)
            coll = await self._get(client, next_url, auth, timeout=timeout, retries=retries)
            if not coll:
                break
            members.extend(coll.get("Members") or [])
            nl = coll.get("Members@odata.nextLink")
            if not nl:
                break
            next_url = nl if str(nl).startswith("http") else f"{base_url}{nl}"
            pages += 1
        return members

    # ==================== PUBLIC API ====================

    async def test_connection(self, url: str, username: str, password: str) -> dict:
        """Test Redfish connection from the SOC backend.

        v2026-02-13 hardening:
          - STEP 0: TCP probe preliminare per distinguere "porta filtrata dal
            firewall" (timeout silente) da "porta chiusa" (RST) prima ancora
            di provare HTTPS. Risparmia 15s di timeout su falsi positivi.
          - Timeout 15s (era 10) per WAN lente / SSL warmup
          - Tenta /Systems/1/ ma anche fallback /Systems/ (lista Members) per
            iDRAC Dell / Lenovo XCC che usano UUID/ID diversi
          - Distingue HTTP 401 (credenziali) da 403 (privilegio insufficiente)
            da 404 (endpoint non esiste, Redfish potrebbe essere disabilitato)
          - Aggiunge `tip` operativo nel risultato per i casi comuni
          - Restituisce `attempted_url` per debug
        """
        attempted_url = f"{url}/redfish/v1/"
        # STEP 0: TCP probe per diagnosticare presto problemi di rete/firewall
        try:
            from urllib.parse import urlparse
            from routes.external_monitor import check_tcp_port
            parsed = urlparse(url)
            probe_host = parsed.hostname
            probe_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if probe_host:
                tcp = await check_tcp_port(probe_host, probe_port, timeout=6)
                tcp_status = tcp.get("status")
                if tcp_status == "filtered":
                    return {
                        "success": False,
                        "error": f"Porta {probe_port} filtrata dal firewall (timeout)",
                        "tip": (
                            "Il TCP probe è andato in timeout, ma la porta NON è "
                            "chiusa: il firewall sta droppando silenziosamente i "
                            "pacchetti da questa fonte. Tipico con whitelist geo-IP "
                            "o source-IP su Zyxel/FortiGate. Aggiungi l'IP pubblico "
                            "di Argus alla whitelist firewall del cliente."
                        ),
                        "tcp_status": tcp_status,
                        "attempted_url": attempted_url,
                    }
                elif tcp_status == "closed":
                    return {
                        "success": False,
                        "error": f"Porta {probe_port} chiusa (RST esplicito)",
                        "tip": (
                            "Il dispositivo ha esplicitamente rifiutato la connessione: "
                            "verifica che l'URL sia corretto, che HTTPS sia abilitato "
                            "sull'iLO, e che la porta sia quella giusta (443 standard, "
                            "8443 alcuni iLO 5)."
                        ),
                        "tcp_status": tcp_status,
                        "attempted_url": attempted_url,
                    }
                elif tcp_status == "unreachable":
                    return {
                        "success": False,
                        "error": f"Host {probe_host} non raggiungibile",
                        "tip": (
                            "Routing/rete: il backend Argus non ha rotta verso l'IP. "
                            "Se il dispositivo è in LAN privata serve il connector come "
                            "tunnel (modalità connector_only)."
                        ),
                        "tcp_status": tcp_status,
                        "attempted_url": attempted_url,
                    }
        except Exception as _e:
            logger.debug(f"tcp probe pre-flight failed: {_e}")

        # STEP 1: full Redfish probe HTTPS
        try:
            async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
                r = await client.get(attempted_url, auth=(username, password))
                if r.status_code == 200:
                    # Guard: la risposta deve essere JSON Redfish, non HTML
                    ctype = (r.headers.get("content-type") or "").lower()
                    if "json" not in ctype:
                        return {
                            "success": False,
                            "error": f"Risposta non JSON (Content-Type: {ctype or 'sconosciuto'})",
                            "tip": (
                                "La porta è aperta e il server risponde HTTP 200, ma "
                                "il contenuto non è JSON Redfish. Probabilmente l'URL "
                                "punta a un web server normale (pagina HTML), non a "
                                "un BMC. Verifica che l'URL sia quello del management "
                                "controller (iLO/iDRAC/XCC), non del sistema operativo."
                            ),
                            "tcp_status": "open",
                            "attempted_url": attempted_url,
                        }
                    try:
                        data = r.json()
                    except Exception as je:
                        return {
                            "success": False,
                            "error": f"JSON malformato: {je}",
                            "tip": "Il server risponde 200 ma il payload non è JSON valido. Probabilmente un proxy intermedio sta riscrivendo la risposta.",
                            "attempted_url": attempted_url,
                        }
                    sys_info = {}
                    # Tenta /Systems/1/ → fallback su /Systems/ per
                    # iDRAC/XCC che usano UUID o ID custom
                    for sys_path in ("/Systems/1/", "/Systems/1S/", "/Systems/"):
                        try:
                            sys_r = await client.get(
                                f"{url}/redfish/v1{sys_path}",
                                auth=(username, password),
                            )
                            if sys_r.status_code == 200:
                                sys_data = sys_r.json()
                                if "Members" in sys_data and sys_data["Members"]:
                                    # collection → segui il primo member
                                    first = sys_data["Members"][0].get("@odata.id")
                                    if first:
                                        sys_r2 = await client.get(
                                            f"{url}{first}",
                                            auth=(username, password),
                                        )
                                        if sys_r2.status_code == 200:
                                            sys_info = sys_r2.json()
                                            break
                                else:
                                    sys_info = sys_data
                                    break
                        except Exception:
                            continue
                    return {
                        "success": True,
                        "redfish_version": data.get("RedfishVersion"),
                        "product": data.get("Product", sys_info.get("Manufacturer", "Unknown")),
                        "model": sys_info.get("Model"),
                        "serial": sys_info.get("SerialNumber"),
                        "health": sys_info.get("Status", {}).get("Health"),
                        "attempted_url": attempted_url,
                    }
                elif r.status_code == 401:
                    return {
                        "success": False,
                        "error": "Credenziali non valide (HTTP 401)",
                        "tip": "Verifica username/password. Su HPE iLO l'utente di default è 'Administrator' (case sensitive).",
                        "attempted_url": attempted_url,
                    }
                elif r.status_code == 403:
                    return {
                        "success": False,
                        "error": "Permessi insufficienti (HTTP 403)",
                        "tip": "L'utente esiste ma non ha privilegi Redfish. Su iLO assegna il ruolo 'Administrator' o abilita 'iLO Settings' → 'User Administration' → 'Redfish'.",
                        "attempted_url": attempted_url,
                    }
                elif r.status_code == 404:
                    return {
                        "success": False,
                        "error": "Endpoint Redfish non trovato (HTTP 404)",
                        "tip": "Il dispositivo risponde HTTPS ma /redfish/v1/ non esiste. Possibile: iLO 3 legacy, Redfish disabilitato (iLO → Security → Encryption → 'Enable Redfish'), oppure URL errato (controlla porta).",
                        "attempted_url": attempted_url,
                    }
                else:
                    return {
                        "success": False,
                        "error": f"HTTP {r.status_code}",
                        "tip": "Server raggiunto ma risposta inattesa. Verifica che l'URL punti al BMC e che non ci sia un reverse-proxy nel mezzo.",
                        "attempted_url": attempted_url,
                    }
        except httpx.TimeoutException:
            return {
                "success": False,
                "error": "Timeout connessione (15s)",
                "tip": "Il dispositivo non risponde entro 15s. Possibile firewall che droppa il probe (verifica che Argus IP sia in whitelist) oppure iLO in stato di standby/SSL warmup. Prova a riavviare l'iLO.",
                "attempted_url": attempted_url,
            }
        except httpx.ConnectError as e:
            err_str = str(e).lower()
            if "ssl" in err_str or "certificate" in err_str:
                tip = "Errore SSL: il certificato del BMC è probabilmente self-signed o scaduto. Argus accetta self-signed (verify=False), quindi l'errore può indicare cifratura troppo vecchia (iLO 3 con TLS 1.0). Aggiorna il firmware iLO."
            elif "refused" in err_str:
                tip = "TCP RST esplicito: la porta non è in ascolto. Verifica che l'URL sia corretto e che HTTPS sia abilitato sull'iLO (di default sì)."
            else:
                tip = "Routing/rete: il backend Argus non raggiunge l'IP. Se l'iLO è in LAN privata serve il connector come tunnel."
            return {"success": False, "error": f"Connessione rifiutata: {e}", "tip": tip, "attempted_url": attempted_url}
        except Exception as e:
            return {"success": False, "error": str(e), "attempted_url": attempted_url}

    async def get_failover_status(self, client_id: Optional[str] = None) -> list:
        """Get failover status for all iLO devices (or for a single client when
        `client_id` is set — used by the Credenziali tab inside ClientOverviewPage).

        Enterprise policy (2026-04-21): external_url presente = polling diretto SEMPRE.
        Connector = canale ridondante passivo.
        """
        query: dict = {"credential_type": "ilo"}
        if client_id:
            query["client_id"] = client_id
        ilo_creds = await self.db.device_credentials.find(
            query,
            {"_id": 0, "device_ip": 1, "device_name": 1, "external_url": 1, "direct_poll": 1, "connector_only": 1, "id": 1, "client_id": 1}
        ).to_list(500)

        result = []
        for cred in ilo_creds:
            device_ip = cred.get("device_ip")
            connector_offline = await self._should_failover(device_ip)
            external_url = cred.get("external_url")
            direct_poll = cred.get("direct_poll", False)
            connector_only = cred.get("connector_only", False)

            # New 3-state polling mode:
            # - direct: external_url configurato + non connector_only = diretto enterprise
            # - connector: nessun external_url + connector attivo = solo via connector
            # - failover: forced direct o connector offline + external_url presente
            # - offline: tutto down
            if connector_only and external_url:
                polling_mode = "connector"
            elif external_url and not connector_only:
                polling_mode = "direct"  # enterprise default: diretto sempre
            elif direct_poll and not external_url:
                polling_mode = "failover"  # forced, ma rischia di non funzionare (LAN unreachable)
            elif connector_offline and not external_url:
                polling_mode = "offline"
            else:
                polling_mode = "connector"

            # Esito reale dell'ultimo poll diretto (da ilo_channel_health): serve a
            # capire perché non arrivano dati anche se "Test OK" (es. poll schedulato
            # fallisce: URL/porta, timeout, auth). Senza questo il pannello mostrava
            # solo un verde fuorviante.
            ch = await self.db.ilo_channel_health.find_one(
                {"device_ip": device_ip},
                {"_id": 0, "direct_last_success": 1, "direct_last_failure": 1, "direct_last_error": 1, "direct_consecutive_failures": 1},
            ) or {}
            ps = await self.db.device_poll_status.find_one(
                {"device_ip": device_ip}, {"_id": 0, "redfish": 1, "last_poll": 1}
            ) or {}
            rf = ps.get("redfish") or {}
            has_data = bool(rf.get("server_model") or rf.get("bios_version"))

            result.append({
                "device_ip": device_ip,
                "device_name": cred.get("device_name"),
                "external_url": external_url,
                "direct_poll": direct_poll,
                "connector_only": connector_only,
                "connector_offline": connector_offline,
                "polling_mode": polling_mode,
                "has_redfish_data": has_data,
                "direct_last_success": ch.get("direct_last_success"),
                "direct_last_failure": ch.get("direct_last_failure"),
                "direct_last_error": ch.get("direct_last_error"),
                "direct_consecutive_failures": ch.get("direct_consecutive_failures") or 0,
                "last_poll": ps.get("last_poll"),
            })

        return result


    # ==================== POWER CONTROL ====================

    async def power_action(self, url: str, username: str, password: str, action: str) -> dict:
        """
        Execute a power action on a server via iLO Redfish.
        Actions: On, ForceOff, GracefulShutdown, ForceRestart, PushPowerButton
        """
        valid_actions = ["On", "ForceOff", "GracefulShutdown", "ForceRestart", "PushPowerButton"]
        if action not in valid_actions:
            return {"success": False, "error": f"Azione non valida. Valide: {valid_actions}"}

        try:
            async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
                # First get current power state
                sys_r = await client.get(
                    f"{url}/redfish/v1/Systems/1/",
                    auth=(username, password)
                )
                power_state = "Unknown"
                if sys_r.status_code == 200:
                    power_state = sys_r.json().get("PowerState", "Unknown")

                # Execute the reset action
                r = await client.post(
                    f"{url}/redfish/v1/Systems/1/Actions/ComputerSystem.Reset/",
                    auth=(username, password),
                    json={"ResetType": action},
                    headers={"Content-Type": "application/json"}
                )

                if r.status_code in (200, 204):
                    return {
                        "success": True,
                        "action": action,
                        "previous_state": power_state,
                        "message": f"Comando '{action}' inviato con successo",
                    }
                elif r.status_code == 400:
                    # iLO returns 400 if the action is not applicable (e.g., PowerOn when already On)
                    error_body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                    msg = error_body.get("error", {}).get("@Message.ExtendedInfo", [{}])
                    detail = msg[0].get("MessageId", "") if msg else str(error_body)
                    return {
                        "success": False,
                        "error": f"Azione non applicabile (stato attuale: {power_state}): {detail}",
                        "power_state": power_state,
                    }
                elif r.status_code == 401:
                    return {"success": False, "error": "Credenziali non valide"}
                else:
                    return {"success": False, "error": f"HTTP {r.status_code}"}

        except httpx.TimeoutException:
            return {"success": False, "error": "Timeout connessione iLO"}
        except httpx.ConnectError:
            return {"success": False, "error": "Connessione rifiutata - iLO non raggiungibile"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def get_power_state(self, url: str, username: str, password: str) -> dict:
        """Get the current power state of a server via iLO Redfish."""
        try:
            async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
                r = await client.get(
                    f"{url}/redfish/v1/Systems/1/",
                    auth=(username, password)
                )
                if r.status_code == 200:
                    data = r.json()
                    return {
                        "success": True,
                        "power_state": data.get("PowerState", "Unknown"),
                        "health": data.get("Status", {}).get("Health", "Unknown"),
                        "model": data.get("Model"),
                        "indicator_led": data.get("IndicatorLED"),
                    }
                elif r.status_code == 401:
                    return {"success": False, "error": "Credenziali non valide"}
                else:
                    return {"success": False, "error": f"HTTP {r.status_code}"}
        except httpx.TimeoutException:
            return {"success": False, "error": "Timeout"}
        except httpx.ConnectError:
            return {"success": False, "error": "Connessione rifiutata"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def set_indicator_led(self, url: str, username: str, password: str, state: str) -> dict:
        """Accende/spegne il UID LED (IndicatorLED) del server via iLO Redfish.
        Stati Redfish validi: Lit (acceso), Off (spento), Blinking (lampeggiante).
        """
        valid = ["Lit", "Off", "Blinking"]
        if state not in valid:
            return {"success": False, "error": f"Stato non valido. Validi: {valid}"}
        try:
            async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
                r = await client.patch(
                    f"{url}/redfish/v1/Systems/1/",
                    auth=(username, password),
                    json={"IndicatorLED": state},
                    headers={"Content-Type": "application/json"},
                )
                if r.status_code in (200, 204):
                    return {"success": True, "indicator_led": state}
                elif r.status_code == 401:
                    return {"success": False, "error": "Credenziali non valide"}
                else:
                    return {"success": False, "error": f"HTTP {r.status_code}"}
        except httpx.TimeoutException:
            return {"success": False, "error": "Timeout connessione iLO"}
        except httpx.ConnectError:
            return {"success": False, "error": "Connessione rifiutata - iLO non raggiungibile"}
        except Exception as e:
            return {"success": False, "error": str(e)}
