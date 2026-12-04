"""Aggregazione stato backup per-cliente (fonte unica di verita').

Fonde le TRE fonti di backup usate in ARGUS in un unico conteggio per cliente:
  1. Legacy `backup_status` (doc per-cliente con `status` oppure `summary`).
  2. Hornetsecurity 365 Total Backup — `backup_job_status` (source="hornetsecurity")
     mappato via `clients.hornetsecurity_tenants`.
  3. Hornetsecurity VM Backup / Altaro — `vmbackup_jobs` (source="hornetsecurity-vm")
     mappato via `clients.hornetsecurity_vm_customers`.

Questa logica rispecchia ESATTAMENTE quella di `routes/overview.py` (dashboard
desktop) cosi' che TV wallboard e Mobile PWA mostrino gli stessi numeri del
desktop (fix discrepanza "Non monitorato" sul mobile per clienti con solo VM
Backup mappato).
"""
from __future__ import annotations


from datetime import datetime, timedelta

# P1.12: un job conta solo se presente nell'ultimo poll del suo tenant/customer (margine per poll lunghi)
POLL_WINDOW = timedelta(minutes=30)
_INACTIVE_365 = {"excluded", "not_applicable"}


def _cutoff(max_iso: str) -> str:
    try:
        return (datetime.fromisoformat(str(max_iso)) - POLL_WINDOW).isoformat()
    except (TypeError, ValueError):
        return ""


async def current_m365_workloads(db) -> list:
    """Ultimo stato per workload 365, solo quelli ancora nel report e non esclusi/non applicabili."""
    docs = await db.backup_job_status.find(
        {"source": "hornetsecurity"},
        {"_id": 0, "tenant": 1, "workload_id": 1, "sub_group": 1, "status": 1, "captured_at": 1},
    ).to_list(None)
    tmax: dict = {}
    for d in docs:
        t, at = d.get("tenant"), str(d.get("captured_at") or "")
        if at > tmax.get(t, ""):
            tmax[t] = at
    cut = {t: _cutoff(m) for t, m in tmax.items()}
    return [d for d in docs if str(d.get("captured_at") or "") >= cut.get(d.get("tenant"), "")
            and d.get("status") not in _INACTIVE_365]


async def current_vm_jobs(db, customers) -> list:
    """Ultimo esito per VM (customer, host, nome): il vm_id del report cambia a ogni poll.
    Le VM non piu' presenti nell'ultimo poll del customer (eliminate/disattivate) non contano."""
    out = []
    for cn in sorted(customers):
        last = await db.vmbackup_jobs.find_one(
            {"source": "hornetsecurity-vm", "customer_name": cn}, {"_id": 0, "captured_at": 1},
            sort=[("captured_at", -1)])
        if not last:
            continue
        latest: dict = {}
        async for w in db.vmbackup_jobs.find(
                {"source": "hornetsecurity-vm", "customer_name": cn,
                 "captured_at": {"$gte": _cutoff(last.get("captured_at"))}},
                {"_id": 0, "customer_name": 1, "host_name": 1, "vm_name": 1, "alert_reason": 1, "onsite_status": 1,
                 "captured_at": 1}):
            k = (w.get("host_name") or "", w.get("vm_name") or "")
            if str(w.get("captured_at") or "") >= str((latest.get(k) or {}).get("captured_at") or ""):
                latest[k] = w
        out.extend(latest.values())
    return out


async def ensure_indexes(db) -> None:
    await db.vmbackup_jobs.create_index([("source", 1), ("customer_name", 1), ("captured_at", -1)])


def _empty() -> dict:
    return {"total": 0, "ok": 0, "warning": 0, "error": 0, "missing": 0, "stale": 0}


async def build_backup_by_client(db) -> dict[str, dict]:
    """Ritorna {client_id: {total, ok, warning, error, missing, stale}}.
    Solo i clienti con almeno una fonte backup compaiono nel dict."""
    result: dict[str, dict] = {}
    vm_result: dict[str, dict] = {}

    # --- 1. Legacy backup_status -------------------------------------------
    # Stessa logica di routes/overview.py: un doc = un item, classificato per
    # campo `status` (NON `summary`) → garantisce parita' desktop/mobile/TV.
    backup_data = await db.backup_status.find(
        {}, {"_id": 0, "client_id": 1, "status": 1}
    ).to_list(5000)
    for b in backup_data:
        cid = b.get("client_id")
        if not cid:
            continue
        agg = result.setdefault(cid, _empty())
        st = b.get("status", "unknown")
        agg["total"] += 1
        if st in ("ok", "success", "completed"):
            agg["ok"] += 1
        elif st == "warning":
            agg["warning"] += 1
        else:
            agg["error"] += 1

    # --- 2. Hornetsecurity 365 Total Backup --------------------------------
    clients_hs_raw = await db.clients.find(
        {"hornetsecurity_tenants": {"$exists": True, "$ne": []}},
        {"_id": 0, "id": 1, "hornetsecurity_tenants": 1},
    ).to_list(500)
    if clients_hs_raw:
        m365_workloads = await current_m365_workloads(db)
        for c in clients_hs_raw:
            cid = c.get("id")
            raw = c.get("hornetsecurity_tenants") or []
            if isinstance(raw, str):
                raw = [raw]
            filters = []
            for it in raw:
                if isinstance(it, str) and it.strip():
                    filters.append((it.strip(), None))
                elif isinstance(it, dict) and (it.get("tenant") or "").strip():
                    sg = it.get("sub_groups")
                    if isinstance(sg, list) and sg:
                        filters.append((it["tenant"].strip(), {str(x).lower() for x in sg if x}))
                    else:
                        filters.append((it["tenant"].strip(), None))
            if not filters:
                continue
            agg = result.setdefault(cid, _empty())
            for w in m365_workloads:
                t = w.get("tenant")
                sg = w.get("sub_group")
                for (ft, fsg) in filters:
                    if ft != t:
                        continue
                    if fsg is not None and sg not in fsg:
                        continue
                    agg["total"] += 1
                    st = w.get("status")
                    if st == "success":
                        agg["ok"] += 1
                    elif st == "failed":
                        agg["error"] += 1
                    break

    # --- 3. Hornetsecurity VM Backup (Altaro) ------------------------------
    clients_vm_raw = await db.clients.find(
        {"hornetsecurity_vm_customers": {"$exists": True, "$ne": []}},
        {"_id": 0, "id": 1, "hornetsecurity_vm_customers": 1},
    ).to_list(500)
    if clients_vm_raw:
        customers = set()
        for c in clients_vm_raw:
            raw_vm = c.get("hornetsecurity_vm_customers") or []
            for it in ([raw_vm] if isinstance(raw_vm, str) else raw_vm):
                name = it if isinstance(it, str) else (it or {}).get("customer") if isinstance(it, dict) else None
                if name and name.strip():
                    customers.add(name.strip())
        vm_workloads = await current_vm_jobs(db, customers)
        for c in clients_vm_raw:
            cid = c.get("id")
            raw_vm = c.get("hornetsecurity_vm_customers") or []
            if isinstance(raw_vm, str):
                raw_vm = [raw_vm]
            vm_filters = []
            for it in raw_vm:
                if isinstance(it, str) and it.strip():
                    vm_filters.append((it.strip(), None))
                elif isinstance(it, dict) and (it.get("customer") or "").strip():
                    hs = it.get("hosts")
                    if isinstance(hs, list) and hs:
                        vm_filters.append((it["customer"].strip(), {str(h) for h in hs if h}))
                    else:
                        vm_filters.append((it["customer"].strip(), None))
            if not vm_filters:
                continue
            agg = vm_result.setdefault(cid, _empty())
            for w in vm_workloads:
                cn = w.get("customer_name")
                hn = w.get("host_name") or ""
                match = False
                for (fc, fh) in vm_filters:
                    if fc != cn:
                        continue
                    if fh is not None and hn not in fh:
                        continue
                    match = True
                    break
                if not match:
                    continue
                agg["total"] += 1
                r = w.get("alert_reason")
                if r == "failed":
                    agg["error"] += 1
                elif r == "warning":
                    agg["warning"] += 1
                elif r == "stale":
                    agg["stale"] += 1
                elif w.get("onsite_status") == "success":
                    agg["ok"] += 1

    # Priorità VM Backup (Altaro): se il cliente ha backup VM, quelli hanno la
    # precedenza sulla card (365/legacy usati solo come fallback).
    for cid, vm in vm_result.items():
        if vm.get("total", 0) > 0:
            result[cid] = vm
        else:
            result.setdefault(cid, _empty())

    # Tag fonte backup: "vm" (Altaro) ha priorita', altrimenti "365"/legacy.
    # Coerente con routes/overview.py (dashboard desktop) → parita' TV/Mobile.
    for cid, agg in result.items():
        if agg.get("total", 0) <= 0:
            continue
        vm = vm_result.get(cid)
        agg["source"] = "vm" if (vm and vm.get("total", 0) > 0) else "365"

    return result
