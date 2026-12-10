import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.27 alert backup VM con chiave stabile (cliente, host, nome VM) + storage ultimo record/storico giornaliero.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_vmbackup_alerts_p127.py"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402

CUST, CID = "p127-cust.example", "test-p127"


def iso(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def report(vms):
    """vms: [(vm_id, name, result)] result in Success/Failed."""
    return {"hornetSecurityReport": [{"customerName": CUST, "installationStatusReports": [{"name": "I1", "hostStatusReports": [
        {"name": "HV1", "hostTypeName": "HyperV", "virtualMachinesStatus": [
            {"_id": vid, "name": name, "lastOnsiteBackupResultName": res, "lastOnsiteBackupTime": iso(hours=1),
             "lastOffsiteCopyResultName": "Success"} for vid, name, res in vms]}]}]}]}


async def active(name=None):
    q = {"client_id": CID, "source_type": "backup", "status": {"$in": ["active", "acknowledged"]}}
    if name:
        q["device_name"] = f"{name} (HV1)"
    return await db.alerts.count_documents(q)


async def cleanup():
    await db.clients.delete_many({"id": CID})
    await db.alerts.delete_many({"client_id": CID})
    await db.vmbackup_jobs.delete_many({"customer_name": CUST})
    await db.vmbackup_history.delete_many({"customer_name": CUST})
    await db.backup_status.delete_many({"client_id": CID})


async def main():
    from routes import hornetsecurity_vmbackup as hv
    ok = 0
    await cleanup()
    try:
        await db.clients.insert_one({"id": CID, "name": "TEST P127", "hornetsecurity_vm_customers": [CUST]})
        # alert vecchio formato (legato al vm_id) ancora attivo
        await db.alerts.insert_one({"id": f"vmbackup-{CID}-{CUST}-oldid", "client_id": CID, "source_type": "backup",
                                    "status": "active", "severity": "high", "title": "Backup VM fallito: SRV-A",
                                    "device_name": "SRV-A (HV1)", "created_at": iso(days=3),
                                    "raw_data": '{"customer_name": "%s", "vm_id": "oldid", "vm_name": "SRV-A", "host_name": "HV1"}' % CUST})
        await hv._persist_vmbackup_poll(report([("a1", "SRV-A", "Failed"), ("b1", "SRV-B", "Failed")]))
        await hv._persist_vmbackup_poll(report([("a2", "SRV-A", "Failed"), ("b2", "SRV-B", "Failed")]))
        assert await active("SRV-A") == 1, f"SRV-A alert attivi: {await active('SRV-A')}"
        ok += 1
        print("1. stessa VM, vm_id diverso a ogni lettura: 1 solo alert attivo (il vecchio formato chiuso) OK")

        await hv._persist_vmbackup_poll(report([("a3", "SRV-A", "Success"), ("b3", "SRV-B", "Failed")]))
        assert await active("SRV-A") == 0 and await active("SRV-B") == 1
        ok += 1
        print("2. ultimo esito OK: alert SRV-A chiuso, SRV-B resta attivo")

        await hv._persist_vmbackup_poll(report([("a4", "SRV-A", "Success")]))
        assert await active("SRV-B") == 0, "VM eliminata dal backup: il suo alert deve chiudersi"
        ok += 1
        print("3. VM non piu' nel report: alert chiuso OK")

        await hv._persist_vmbackup_poll(report([("a5", "SRV-A", "Failed")]))
        a = await db.alerts.find({"client_id": CID, "device_name": "SRV-A (HV1)", "status": "active"}, {"_id": 0}).to_list(5)
        assert len(a) == 1 and a[0].get("reopened_count") == 1, a
        ok += 1
        print("4. torna KO: riapre lo STESSO alert (reopened_count=1) OK")

        # vm_id gia' visto (il report a volte lo riusa) su una VM con piu' record vecchi: nessun errore di chiave
        await db.vmbackup_jobs.insert_one({"source": "hornetsecurity-vm", "customer_name": CUST, "host_name": "HV1",
                                           "vm_id": "old-a", "vm_name": "SRV-A", "captured_at": iso(days=9)})
        await hv._persist_vmbackup_poll(report([("old-a", "SRV-A", "Failed")]))
        await db.vmbackup_jobs.delete_many({"customer_name": CUST, "vm_name": "SRV-A", "vm_id": {"$ne": "old-a"}})
        await hv._persist_vmbackup_poll(report([("a6", "SRV-A", "Failed")]))
        n = await db.vmbackup_jobs.count_documents({"customer_name": CUST})
        assert n == 2, f"vmbackup_jobs: {n} documenti per 2 VM"
        h = await db.vmbackup_history.find({"customer_name": CUST}, {"_id": 0}).to_list(10)
        assert len(h) == 2 and all(x.get("expire_at") for x in h), h
        ok += 1
        print("5. vmbackup_jobs: 1 record per VM + storico giornaliero con scadenza 30 gg OK")

        # storico KO vecchio di SRV-B non deve rigenerare alert con sync
        await db.alerts.update_many({"client_id": CID}, {"$set": {"status": "resolved"}})
        await db.vmbackup_jobs.insert_one({"source": "hornetsecurity-vm", "customer_name": CUST, "host_name": "HV1",
                                           "vm_id": "zz", "vm_name": "SRV-Z", "alert_severity": "high",
                                           "alert_reason": "failed", "captured_at": iso(days=5)})
        await hv._sync_vm_alerts_for_client(CID, [CUST])
        assert await active("SRV-Z") == 0, "sync ha riemesso un alert da un record storico"
        assert await active("SRV-A") == 1, "sync deve riemettere l'alert dell'ultimo esito KO"
        ok += 1
        print("6. sincronizza alert VM: solo ultimo esito, niente storico OK")

        from backup_aggregation import build_backup_by_client
        await db.backup_status.insert_one({"client_id": CID, "summary": {"x": 1}})
        await db.clients.update_one({"id": CID}, {"$set": {"hornetsecurity_vm_customers": []}})
        bk = (await build_backup_by_client(db)).get(CID) or {}
        assert bk.get("error", 0) == 0, f"backup legacy senza stato contato come KO: {bk}"
        ok += 1
        print("7. backup vecchio senza stato non conta come KO OK")
    finally:
        await cleanup()
    print(f"PASS {ok}/7")


asyncio.run(main())
