import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.12 backup: solo l'ultimo esito per job; job eliminati/disattivati non contano.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_backup_latest_p112.py"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

VMC, TEN = "p112-cust.example", "p112-tenant"
C_VM, C_365 = "test-p112-vm", "test-p112-365"


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def vm(vid, name, reason, at, onsite="success"):
    return {"source": "hornetsecurity-vm", "customer_name": VMC, "host_name": "HV1", "vm_id": vid, "vm_name": name,
            "alert_reason": reason, "onsite_status": onsite, "captured_at": at}


def wl(wid, status, at):
    return {"source": "hornetsecurity", "tenant": TEN, "workload_id": wid, "workload_name": wid, "status": status,
            "captured_at": at}


async def cleanup():
    await db.clients.delete_many({"id": {"$in": [C_VM, C_365]}})
    await db.vmbackup_jobs.delete_many({"customer_name": VMC})
    await db.backup_job_status.delete_many({"tenant": TEN})


async def main():
    from backup_aggregation import build_backup_by_client
    from routes import overview as ov, tv_dashboard as tv
    ok = 0
    await cleanup()
    try:
        await db.clients.insert_many([{"id": C_VM, "name": "TEST P112 VM", "hornetsecurity_vm_customers": [VMC]},
                                      {"id": C_365, "name": "TEST P112 365", "hornetsecurity_tenants": [TEN]}])
        now = iso(seconds=5)
        await db.vmbackup_jobs.insert_many([
            vm("a1", "SRV-A", "failed", iso(days=2), "failed"),   # stessa VM, poll vecchi (vm_id cambia a ogni poll)
            vm("a2", "SRV-A", "failed", iso(hours=1), "failed"),
            vm("a3", "SRV-A", None, now),                         # ultimo esito: OK
            vm("b1", "SRV-B", "failed", now, "failed"),           # ultimo esito: KO
            vm("c1", "SRV-C", "failed", iso(days=2), "failed"),   # VM eliminata: non piu' nel report
        ])
        await db.backup_job_status.insert_many([
            wl("w1", "success", now), wl("w2", "failed", now),
            wl("w3", "failed", iso(days=20)),                     # workload rimosso dal tenant
            wl("w4", "excluded", now), wl("w5", "not_applicable", now),  # disattivati
        ])
        bk = await build_backup_by_client(db)
        v, m = bk.get(C_VM, {}), bk.get(C_365, {})
        assert (v.get("total"), v.get("ok"), v.get("error")) == (2, 1, 1), f"VM: {v}"
        ok += 1
        print("1. VM: ultimo esito per VM, VM eliminata esclusa -> 2 job, 1 OK, 1 KO")
        assert (m.get("total"), m.get("ok"), m.get("error")) == (2, 1, 1), f"365: {m}"
        ok += 1
        print("2. 365: workload rimosso/escluso/non applicabile non contano -> 2 job, 1 OK, 1 KO")

        ov._overview_cache["data"] = None
        o = await ov._compute_clients_overview()
        oc = {c["id"]: c.get("backup") or {} for c in o["clients"]}
        for cid, exp in ((C_VM, v), (C_365, m)):
            got = oc.get(cid, {})
            assert (got.get("total"), got.get("ok"), got.get("error")) == (exp["total"], exp["ok"], exp["error"]), (cid, got, exp)
        ok += 1
        print("3. Panoramica = stesso conteggio")

        tv._tv_cache["data"] = None
        t = await tv._compute_tv_dashboard()
        tb = {c["id"]: c.get("backup") or {} for c in t["clients"]}
        assert tb[C_VM]["failed"] == 1 and tb[C_365]["failed"] == 1, tb
        ok += 1
        print("4. TV: 1 backup KO per cliente (non 3 come prima)")

        from routes.hornetsecurity_vmbackup import get_vm_status
        st = await get_vm_status(C_VM, current_user={"id": "t", "email": "t", "role": "admin"})
        assert (st["totals"]["vms_total"], st["totals"]["failed"]) == (2, 1), st["totals"]
        ok += 1
        print("5. pagina cliente Backup VM: 2 VM, 1 KO (VM eliminata esclusa)")
    finally:
        await cleanup()
    print(f"PASS {ok}/5")


asyncio.run(main())
