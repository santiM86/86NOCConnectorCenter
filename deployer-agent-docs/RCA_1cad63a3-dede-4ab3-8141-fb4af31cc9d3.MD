# RCA — ARGUS / noc-alert-hub-2 : "Errore nel caricamento alert" toast on Galvan client Alert tab

## Summary of what I could and could not verify
Two hard constraints shaped this investigation:

1. **The production deployment is DELETED.** `describe_deployment_state` returns
   `deployment_status = "deleted"`, `suspension_reason = "user_shutdown"`. Because of this:
   - `mongo_query` → `deployment_deleted` ("its database is likely gone"). I **cannot** report
     Galvan's `client_id`, its `/api/alerts/count` active total, or how many rows the list endpoint
     returns — the database no longer exists.
   - `fetch_app_logs` (active run, last 1440 min) → 0 lines. No pods are running, so there are **no
     production backend / nginx / access logs** for today to inspect. I could not find any non-2xx
     responses, `Skip invalid alert` lines, or 30s axios timeouts because the log source is empty.
   - `preview_health_check` → `no_active_url` ("deployment is not active — nothing is serving").
   So the live-production evidence the request asks for is **unavailable** — nothing is running.

2. **The last deployed source does NOT contain the code flow described in the report.** I spawned an
   eph sandbox on the active run (1cad63a3) and read the actual deployed source. The described flow
   (ClientOverviewPage AlertsTab `loadMore` → `/api/alerts?...&limit=100&skip=<n>`, a
   `/api/alerts/count` gate, AlertsPage `limit=500` + skip loadMore) is **newer preview code that was
   never deployed by this pipeline.** In the deployed run:
   - `frontend/src/pages/ClientOverviewPage.js:110` fetches alerts **once** with
     `GET /alerts?client_id=<id>&status=active&sort_by=severity&limit=1000` (30s timeout) and passes
     them as a prop. `AlertsTab` (line 4116) renders from that prop — **no count call, no loadMore,
     no skip, and no "Errore nel caricamento alert" toast in this file.**
   - The toast string exists **only** in `AlertsPage.js:76` (`catch { toast.error("Errore nel
     caricamento alert"); }`), whose `fetchAlerts` uses `limit=500` with **no** skip and **no** count
     call.
   - `grep -rn "alerts/count|/count" frontend/src` → **no matches anywhere** in the deployed frontend.

## Root cause (static code analysis of the described newer code — NOT reproduced against prod)
The reported symptom — list renders 97 alerts but a red "Errore nel caricamento alert" toast still
appears — is consistent with the **`/api/alerts/count` endpoint not existing in the backend**:

- `grep -rn "alerts/count|def .*count"` across `backend/routes/` → **no `/alerts/count` route is
  defined.** `backend/routes/alerts.py` has only: `GET /alerts` (list), `GET /alerts/{alert_id}`,
  `PATCH /alerts/{alert_id}`, `GET /stats/summary`, `GET /stats/trends`, `GET
  /alerts/{alert_id}/notification-log`, `DELETE /alerts/clear-all`.
- Therefore a request to `GET /api/alerts/count?client_id=<id>&status=active` is matched by
  `@router.get("/alerts/{alert_id}")` (alerts.py:~221) with `alert_id="count"`. That handler does
  `find_one({"id": "count"})` → `None` → `raise HTTPException(404, "Alert not found")`.
- The frontend's count fetch receives a **404**, its `catch` fires the toast, while the independent
  `GET /api/alerts` list call succeeds and renders the rows. That exactly reproduces "list loads but
  toast shows".

Secondary bug in the same described flow: `get_alerts` (alerts.py:123) has **no `skip` parameter**
(`grep "skip" routes/alerts.py` → none). FastAPI silently ignores the unknown `skip` query param, so
`loadMore` would re-return the same first page rather than paginating — and could also mislead the
count-vs-loaded comparison that decides whether "Carica altri 100" shows.

Route-ordering trap for the fix: even when `/alerts/count` is added, in FastAPI it must be declared
**before** `/alerts/{alert_id}`, otherwise the literal path is still shadowed by the path-param route
and keeps 404-ing.

## Evidence
- `describe_deployment_state`: status=deleted, suspension_reason=user_shutdown, active_run=1cad63a3.
- `mongo_query list_collections` → error `deployment_deleted`.
- `fetch_app_logs` (1440 min, active run) → total 0, no logs.
- `preview_health_check` → `no_active_url`.
- eph sandbox grep/reads of run 1cad63a3 source (quoted above).

## What I could NOT determine (because prod is gone)
- Galvan `client_id`.
- Active alert count from `/api/alerts/count` for Galvan.
- How many of those the list endpoint returns / how many are dropped as `Skip invalid alert`.
- Any actual non-2xx status, traceback, or timeout on today's `/api/alerts*` calls.

## Suggested fixes
1. **User:** Production is shut down/deleted — redeploy the app so there is a live environment (DB,
   logs, URL) before this can be verified against real data.
2. **Code (E1):** In `backend/routes/alerts.py`, add the missing `GET /alerts/count` endpoint
   (returning `{total: count_documents(query)}` for the same `status/severity/client_id` filters),
   **declared before `GET /alerts/{alert_id}`**, and add a `skip: int = 0` param to `get_alerts`
   applied in both the aggregate (`$skip`) and `find().skip()` paths. Reproduce after redeploy by
   hitting `/api/alerts/count` and confirming it no longer 404s.
