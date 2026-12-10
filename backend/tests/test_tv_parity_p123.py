import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.22/23 dati TV: vitali senza dati visibili e stessi numeri della Panoramica.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_tv_parity_p123.py"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CID = f"test-tvpar-{uuid.uuid4().hex[:5]}"


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


async def main():
    from routes import overview as ov, tv_dashboard as tv
    ok = 0
    try:
        await db.clients.insert_one({"id": CID, "name": "TEST PARITA TV"})
        for i, (reach, ts) in enumerate([(True, iso(seconds=20)), (False, iso(seconds=20)), (False, iso(hours=3))]):
            ip = f"10.71.0.{i + 1}"
            await db.managed_devices.insert_one({"id": f"{CID}-{i}", "client_id": CID, "ip": ip, "name": f"VIT{i}",
                                                 "device_type": "server", "is_vital": True})
            await db.device_poll_status.insert_one({"client_id": CID, "device_ip": ip, "reachable": reach,
                                                    "last_ping_at": ts, "last_poll": ts, "monitor_type": "ping"})
        # dato legacy db.devices "active" per il vitale senza dati: NON deve renderlo online (P1.24)
        await db.devices.insert_one({"id": f"{CID}-legacy", "client_id": CID, "ip_address": "10.71.0.3",
                                     "name": "VIT2", "status": "active"})
        o = await ov._compute_clients_overview()
        tv._tv_cache["data"] = None
        ov._overview_cache["data"] = None
        t = await tv._compute_tv_dashboard()
        tvc = {c["id"]: c for c in t["clients"]}
        diffs = []
        for c in o["clients"]:
            d = c.get("devices") or {}
            x = tvc.get(c.get("id")) or {}
            exp = (d.get("vital_total", 0), d.get("vital_online", 0), d.get("vital_offline", 0))
            got = (x.get("vital_total"), x.get("vital_online"), x.get("vital_down_count"))
            if exp != got:
                diffs.append((c.get("name"), exp, got))
        assert not diffs, f"TV e Panoramica non coincidono: {diffs[:5]}"
        ok += 1
        print("1. vitali totali/online/giu' identici tra TV e Panoramica per ogni cliente OK")

        x = tvc[CID]
        assert (x["vital_total"], x["vital_online"]) == (3, 1), (x["vital_total"], x["vital_online"])
        nod = sum(1 for v in next(c for c in o["clients"] if c["id"] == CID)["detail"]["vital_list"]
                  if v.get("status") not in ("online", "offline", "off"))
        assert len(x.get("vital_nodata") or []) == nod, x.get("vital_nodata")
        g = t["global_stats"]
        assert g["vital_nodata"] == sum(len(c.get("vital_nodata") or []) for c in t["clients"])
        assert g["vital_down"] == sum(c["vital_down_count"] for c in t["clients"])
        g_off = sum(1 for c in o["clients"] for v in (c.get("detail") or {}).get("vital_list") or [] if v.get("status") == "off")
        assert g["vital_total"] - g["vital_online"] == g["vital_down"] + g["vital_nodata"] + g_off
        for v in x.get("vital_nodata") or []:
            assert v.get("name") and "since" in v
        ok += 1
        print("2. vitali non online e non giu' = SENZA DATI, con tempo dall'ultimo dato; totali globali coerenti OK")

        # pagina cliente "Salute Vitali": stesso calcolo
        ov._overview_cache["data"] = None
        cv = await ov.get_client_vitals(CID, {"role": "admin"})
        assert (cv["total"], cv["online"], cv["offline"], cv["nodata"]) == (3, 1, x["vital_down_count"], len(x["vital_nodata"])), cv
        ok += 1
        print("2b. pagina cliente Salute Vitali = Panoramica = TV; dato legacy db.devices ignorato OK")

        assert set(g) >= {"sites_offline", "clients_backup_ko"}
        assert g["clients_backup_ko"] == sum(1 for c in t["clients"] if (c.get("backup") or {}).get("failed"))
        assert g["sites_offline"] == sum(1 for c in t["clients"] if any(w.get("status") == "offline" for w in c.get("wan_targets") or []))
        ok += 1
        print("3. contatori SEDI OFFLINE e CLIENTI CON BACKUP KO (clienti, non job) OK")
    finally:
        await db.clients.delete_many({"id": CID})
        await db.devices.delete_many({"client_id": CID})
        await db.managed_devices.delete_many({"client_id": CID})
        await db.device_poll_status.delete_many({"client_id": CID})
    print(f"PASS {ok}/4")


asyncio.run(main())
