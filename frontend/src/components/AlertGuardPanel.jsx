import { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { ShieldCheck, Play, Heartbeat } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/alert-guard`;
const fmt = (v) => (v ? new Date(v).toLocaleString("it-IT") : "mai");

const LoopRow = ({ loop, stale }) => (
  <div className="flex items-center justify-between text-[12px]" data-testid={`guard-loop-${loop.name}`}>
    <span className="text-[var(--text-secondary)]">{loop.label}</span>
    {!loop.at && !stale ? (
      <span className="text-[var(--text-muted)]">n/d (nessun Agent attivo)</span>
    ) : (
      <span className={stale ? "text-red-400 font-semibold" : "text-emerald-400"}>
        {stale ? "FERMO" : "OK"} · {fmt(loop.at)}
      </span>
    )}
  </div>
);

const RunRow = ({ r }) => (
  <div className="flex items-center justify-between text-[11px] border-t border-[var(--bg-border)] pt-1" data-testid={`guard-run-${r.id}`}>
    <span className="text-[var(--text-muted)]">{fmt(r.started_at)} · {r.trigger}</span>
    <span className={r.ok ? "text-emerald-400" : "text-red-400"}>
      {r.ok ? "Telegram arrivato" : `FALLITA: ${r.failed_step} — ${r.error || ""}${r.email ? (r.email.success ? " · email inviata" : ` · email NON inviata (${r.email.error || "errore"})`) : ""}`}
    </span>
  </div>
);

const SilentErrors = ({ rows }) => (
  <div className="space-y-1" data-testid="guard-silent-errors">
    <div className="text-[11px] text-[var(--text-muted)]">Errori nascosti nella catena alert (ultime 24h)</div>
    {rows.length === 0 ? (
      <div className="text-[11px] text-emerald-400" data-testid="guard-silent-errors-none">Nessun errore nascosto.</div>
    ) : rows.map((r) => (
      <div key={r.site} className="flex items-start justify-between gap-3 text-[11px] border-t border-[var(--bg-border)] pt-1" data-testid={`guard-silent-${r.site}`}>
        <span className="text-[var(--text-secondary)] font-mono">{r.site}</span>
        <span className="text-amber-400 text-right" title={r.last_error}>
          {r.count_24h}× · {fmt(r.last_at)}<br /><span className="text-[var(--text-muted)]">{(r.last_error || "").slice(0, 90)}</span>
        </span>
      </div>
    ))}
  </div>
);

export const AlertGuardPanel = () => {
  const [st, setSt] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => {
    axios.get(`${API}/status`).then(({ data }) => setSt(data)).catch(() => setSt(null));
  }, []);
  useEffect(() => { load(); }, [load]);
  const run = async () => {
    setBusy(true);
    try {
      const { data } = await axios.post(`${API}/chain-test`);
      data.ok ? toast.success("Prova allarme riuscita: messaggio Telegram inviato") : toast.error(`Prova allarme fallita al passo ${data.failed_step}`);
      load();
    } catch (e) {
      toast.error(e.response?.data?.detail?.toString?.() || "Errore prova allarme");
    } finally { setBusy(false); }
  };
  const hb = st?.heartbeat;
  return (
    <div className="rounded-xl border border-[var(--bg-border)] bg-[var(--bg-panel)] p-4 space-y-3" data-testid="alert-guard-panel">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
          <ShieldCheck size={16} className="text-emerald-400" /> Garanzia consegna alert
        </div>
        <Button size="sm" variant="outline" onClick={run} disabled={busy} className="h-8 gap-1 border-emerald-500/30 text-emerald-300" data-testid="guard-chain-test-btn">
          <Play size={12} weight="fill" /> {busy ? "Prova in corso…" : "Prova allarme ora"}
        </Button>
      </div>
      <p className="text-[11px] text-[var(--text-muted)]">
        La prova allarme manda un alert di test lungo tutta la catena fino a Telegram (anche ogni lunedì alle 9:00). Se un loop non batte da {hb?.stale_minutes || 10} min arriva "ARGUS: motore alert fermo".
      </p>
      <div className="space-y-1" data-testid="guard-heartbeats">
        <div className="flex items-center gap-1 text-[11px] text-[var(--text-muted)]"><Heartbeat size={12} /> Battiti dei loop</div>
        {(hb?.loops || []).map((l) => <LoopRow key={l.name} loop={l} stale={hb.stale.includes(l.name)} />)}
        <div className={`text-[11px] ${hb?.email_configured ? "text-emerald-400" : "text-red-400 font-semibold"}`} data-testid="guard-email-status">
          Email di emergenza: {hb?.email_configured ? "configurata" : "email non configurata (SENDGRID_API_KEY / SENDER_EMAIL)"}
        </div>
        <div className="text-[11px] text-[var(--text-muted)]" data-testid="guard-external-ping">
          Ping esterno: {hb?.external_ping ? "attivo" : "non configurato (HEALTHCHECK_PING_URL)"}
        </div>
      </div>
      <SilentErrors rows={hb?.silent_errors || []} />
      <div className="space-y-1" data-testid="guard-chain-history">
        <div className="text-[11px] text-[var(--text-muted)]">Ultime prove allarme</div>
        {(st?.chain_tests || []).length === 0 && <div className="text-[11px] text-[var(--text-muted)]">Nessuna prova eseguita.</div>}
        {(st?.chain_tests || []).map((r) => <RunRow key={r.id} r={r} />)}
      </div>
    </div>
  );
};
