import { useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { MagnifyingGlass, Broom } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

const BASE = process.env.REACT_APP_BACKEND_URL;
const API = `${BASE}/api/admin/system`;
const errMsg = (e) => e?.response?.data?.detail || "richiesta non riuscita";
const COLLS = ["audit_logs", "wan_probe_history", "agent_logs", "sys_metrics_history", "alerts"];

const Out = ({ data, tid }) => data ? <pre className="text-[10px] bg-black/30 rounded p-2 overflow-auto max-h-64 text-[var(--text-secondary)]" data-testid={tid}>{JSON.stringify(data, null, 2)}</pre> : null;

const CountsCheck = () => {
  const [clients, setClients] = useState([]); const [cid, setCid] = useState(""); const [res, setRes] = useState(null);
  useEffect(() => { axios.get(`${BASE}/api/clients`).then((r) => setClients(r.data || [])).catch(() => {}); }, []);
  const run = async () => { try { setRes((await axios.post(`${API}/verify/counts`, { client_id: cid })).data); } catch (e) { toast.error(errMsg(e)); } };
  return (
    <div className="space-y-1">
      <div className="flex gap-2 items-center">
        <select value={cid} onChange={(e) => setCid(e.target.value)} className="h-8 flex-1 rounded bg-transparent border border-[var(--bg-border)] px-2" data-testid="verify-counts-client">
          <option value="" className="bg-black">Scegli cliente…</option>
          {clients.map((c) => <option key={c.id} value={c.id} className="bg-black">{c.name}</option>)}
        </select>
        <Button size="sm" variant="outline" className="h-8" disabled={!cid} onClick={run} data-testid="verify-counts-btn">Esegui verifica conteggi</Button>
      </div>
      {res && <div data-testid="verify-counts-summary">Documenti attivi {res.documents} · alert distinti {res.distinct} · conteggio unico {res.unified?.total} · id duplicati {res.duplicate_ids} (+{res.duplicate_extra_docs} doc) · senza id {res.without_id} · presi in carico {res.acknowledged}</div>}
      <Out data={res?.duplicates?.length ? res.duplicates : null} tid="verify-counts-out" />
    </div>
  );
};

const SimpleCheck = ({ label, path, tid }) => {
  const [res, setRes] = useState(null); const [busy, setBusy] = useState(false);
  const run = async () => { setBusy(true); try { setRes((await axios.post(`${API}${path}`)).data); } catch (e) { toast.error(errMsg(e)); } setBusy(false); };
  return <div className="space-y-1"><Button size="sm" variant="outline" className="h-8" onClick={run} disabled={busy} data-testid={`${tid}-btn`}>{busy ? "Verifica in corso…" : label}</Button><Out data={res} tid={`${tid}-out`} /></div>;
};

const RetentionApply = ({ isSuper }) => {
  const [sel, setSel] = useState(COLLS); const [conf, setConf] = useState(""); const [st, setSt] = useState(null);
  const load = () => axios.get(`${API}/retention/apply`).then((r) => setSt(r.data)).catch(() => {});
  useEffect(() => { load(); const t = setInterval(load, 15000); return () => clearInterval(t); }, []);
  const apply = async () => {
    try { await axios.post(`${API}/retention/apply`, { confirm: conf, collections: sel }); toast.success("Conservazione avviata in background"); setConf(""); load(); }
    catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <div className="space-y-1 pt-2 border-t border-[var(--bg-border)]" data-testid="retention-apply">
      <div className="font-medium flex items-center gap-1"><Broom size={12} /> Applica conservazione dati</div>
      <div className="text-[var(--text-muted)]">Corregge i TTL e cancella a lotti i dati oltre le durate decise (massimo 2 milioni per collezione a ogni esecuzione: se ne restano, si riapplica). Gli alert attivi non vengono mai toccati. Meglio la sera.</div>
      {isSuper ? (<>
        <div className="flex flex-wrap gap-3">{COLLS.map((c) => (
          <label key={c} className="flex items-center gap-1"><input type="checkbox" checked={sel.includes(c)} data-testid={`retention-coll-${c}`}
            onChange={(e) => setSel(e.target.checked ? [...sel, c] : sel.filter((x) => x !== c))} />{c === "alerts" ? "alert risolti > 12 mesi" : c}</label>))}</div>
        <div className="flex gap-2"><Input value={conf} onChange={(e) => setConf(e.target.value)} placeholder='Scrivi APPLICA per confermare' className="h-8 text-xs" data-testid="retention-confirm" />
          <Button size="sm" className="h-8" disabled={conf !== "APPLICA" || !sel.length || st?.status === "running"} onClick={apply} data-testid="retention-apply-btn">Applica</Button></div>
      </>) : <div className="text-[var(--text-muted)]" data-testid="retention-superadmin-only">Applicabile solo dal superadmin.</div>}
      {st?.status && <div data-testid="retention-apply-status">Ultima esecuzione: {st.status === "running" ? "in corso" : st.status === "done" ? "completata" : "interrotta"} · {st.by} · {(st.rows || []).map((r) => `${r.collection} −${r.deleted}${r.remaining ? ` (restano ${r.remaining})` : ""}`).join(" · ")}</div>}
    </div>
  );
};

const ConfirmAction = ({ isSuper, title, text, path, tid, status }) => {
  const [conf, setConf] = useState(""); const [res, setRes] = useState(null);
  const go = async () => { try { setRes((await axios.post(`${API}${path}`, { confirm: conf })).data); setConf(""); toast.success("Fatto"); } catch (e) { toast.error(errMsg(e)); } };
  return (
    <div className="space-y-1 pt-2 border-t border-[var(--bg-border)]" data-testid={tid}>
      <div className="font-medium">{title}</div>
      <div className="text-[var(--text-muted)]">{text}</div>
      {status}
      {isSuper ? <div className="flex gap-2"><Input value={conf} onChange={(e) => setConf(e.target.value)} placeholder="Scrivi APPLICA per confermare" className="h-8 text-xs" data-testid={`${tid}-confirm`} />
        <Button size="sm" className="h-8" disabled={conf !== "APPLICA"} onClick={go} data-testid={`${tid}-btn`}>Applica</Button></div>
        : <div className="text-[var(--text-muted)]">Applicabile solo dal superadmin.</div>}
      <Out data={res} tid={`${tid}-out`} />
    </div>
  );
};

const PingStatus = () => {
  const [st, setSt] = useState(null);
  useEffect(() => { axios.get(`${API}/ping-retention`).then((r) => setSt(r.data)).catch(() => {}); }, []);
  return st ? <div data-testid="ping-retention-status">Storico ping oggi: {st.ttl_days || "—"} giorni · riepilogo giornaliero disponibile: {st.daily_days} giorni (servono {st.target_days})</div> : null;
};

export const SystemChecksBox = ({ isSuper }) => (
  <div className="noc-panel p-4 text-xs space-y-3" data-testid="system-checks">
    <div className="font-semibold text-[var(--text-primary)] flex items-center gap-1"><MagnifyingGlass size={13} /> Verifiche (sola lettura)</div>
    <CountsCheck />
    <SimpleCheck label="Esegui verifica duplicati alerts.id" path="/verify/alert-ids" tid="verify-alert-ids" />
    <SimpleCheck label="Esegui verifica conservazione dati (stima)" path="/verify/retention" tid="verify-retention" />
    <RetentionApply isSuper={isSuper} />
    <ConfirmAction isSuper={isSuper} tid="alert-ids-apply" path="/alert-ids/apply" title="Correggi id alert duplicati"
      text="Per ogni id ripetuto tiene un solo alert (prima l'attivo, poi il più recente); gli altri ricevono un id nuovo e, se attivi, vengono chiusi come duplicati. Nessun alert viene cancellato. Poi crea l'indice univoco su alerts.id. Prima lancia la verifica duplicati qui sopra." />
    <ConfirmAction isSuper={isSuper} tid="ping-retention-apply" path="/ping-retention/apply" title="Storico ping a 14 giorni"
      status={<PingStatus />}
      text="Porta lo storico ping grezzo da 30 a 14 giorni (il riepilogo giornaliero resta 12 mesi). Si attiva solo con almeno 14 giorni di riepilogo; MongoDB cancella i dati vecchi gradualmente in background." />
  </div>
);
