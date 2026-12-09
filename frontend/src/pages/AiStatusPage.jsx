import { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { useNavigate } from "react-router-dom";
import { Brain, ArrowLeft, Play, ArrowClockwise } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { AiKeyBox, AiConfigBox, AiCostBox } from "@/components/AiKeySettings";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/ai`;
const fmt = (v) => (v ? new Date(v).toLocaleString("it-IT") : "mai");

const Row = ({ label, children, tid }) => (
  <div className="flex items-start justify-between gap-4 py-2 border-t border-[var(--bg-border)] text-xs">
    <span className="text-[var(--text-muted)]">{label}</span>
    <span className="text-[var(--text-primary)] text-right" data-testid={tid}>{children}</span>
  </div>
);

const Yes = ({ on }) => <span className={on ? "text-emerald-400" : "text-red-400"}>{on ? "sì" : "no"}</span>;

const TestResult = ({ r }) => (
  <div className={`mt-3 rounded-md border p-3 text-xs ${r.ok ? "border-emerald-500/30 text-emerald-300" : "border-red-500/30 text-red-300"}`} data-testid="ai-test-result">
    {r.ok ? `OK in ${r.ms} ms · ${r.model} · risposta: "${r.reply}"` : `Fallita: ${r.error}`}
  </div>
);

export default function AiStatusPage() {
  const navigate = useNavigate();
  const [st, setSt] = useState(null);
  const [testing, setTesting] = useState(false);
  const [res, setRes] = useState(null);
  const load = useCallback(() => axios.get(`${API}/status`).then((r) => setSt(r.data)).catch(() => setSt({ error: true })), []);
  useEffect(() => { load(); }, [load]);
  const test = async () => {
    setTesting(true); setRes(null);
    try { setRes((await axios.post(`${API}/test`)).data); } catch { setRes({ ok: false, error: "richiesta non riuscita" }); }
    setTesting(false); load();
  };
  if (!st) return <div className="p-6 text-xs text-[var(--text-muted)]">Caricamento…</div>;
  if (st.error) return <div className="p-6 text-xs text-red-400" data-testid="ai-status-error">Impossibile leggere lo stato AI.</div>;
  return (
    <div className="p-6 max-w-3xl space-y-4" data-testid="ai-status-page">
      <button onClick={() => navigate("/settings")} className="flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text-primary)]" data-testid="ai-status-back">
        <ArrowLeft size={12} /> Impostazioni
      </button>
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-bold text-[var(--text-primary)] flex items-center gap-2"><Brain size={22} /> Stato AI</h1>
        <Button size="sm" variant="outline" onClick={load} className="h-7 gap-1" data-testid="ai-status-refresh"><ArrowClockwise size={12} /> Aggiorna</Button>
      </div>
      <div className="noc-panel p-4">
        <Row label="Stato" tid="ai-status-configured">{st.configured ? <span className="text-emerald-400">attiva</span> : <span className="text-red-400">non disponibile (nessuna chiave)</span>}</Row>
        <Row label="Provider e modello" tid="ai-status-model">{st.configured ? `${st.provider} / ${st.model}` : "—"}</Row>
        <Row label="Modello veloce · profondo" tid="ai-status-tiers">{st.model_fast} · {st.model_deep}</Row>
        <Row label="Chiave Anthropic presente" tid="ai-status-key-anthropic"><Yes on={st.keys?.anthropic?.configured} /></Row>
        <Row label="Chiave OpenAI presente" tid="ai-status-key-openai"><Yes on={st.keys?.openai?.configured} /></Row>
        <Row label="Ultima chiamata riuscita" tid="ai-status-last-ok">{st.last_success ? `${fmt(st.last_success.at)} · ${st.last_success.feature}` : "mai"}</Row>
        <Row label="Chiamate ultime 24h" tid="ai-status-calls">{st.calls_24h}</Row>
        <Row label="Errori ultime 24h" tid="ai-status-errors"><span className={st.errors_24h ? "text-red-400" : ""}>{st.errors_24h}</span></Row>
        <Row label="Token ultime 24h (input / output)" tid="ai-status-tokens">{st.tokens_24h?.input} / {st.tokens_24h?.output}</Row>
        <Row label="Chiamate oggi / limite giornaliero" tid="ai-status-limit">{st.calls_today} / {st.daily_limit || "nessun limite"}</Row>
        <Row label="Massimo token risposta · timeout" tid="ai-status-limits">{st.max_tokens} · {st.timeout_s} s</Row>
        <Row label="Chiamate 24h per funzione" tid="ai-status-by-feature">
          {Object.entries(st.by_feature_24h || {}).map(([k, v]) => `${k}: ${v}`).join(" · ") || "—"}
        </Row>
      </div>
      <AiCostBox st={st} />
      <AiKeyBox p="anthropic" label="Anthropic" info={st.keys?.anthropic} onChange={load} />
      <AiKeyBox p="openai" label="OpenAI" info={st.keys?.openai} onChange={load} />
      <AiConfigBox key={`${st.model_fast}|${st.model_deep}|${st.daily_limit}|${st.monthly_budget_eur}`} st={st} onChange={load} />
      {st.recent_errors?.length > 0 && (
        <div className="noc-panel p-4 text-xs space-y-1" data-testid="ai-status-recent-errors">
          <div className="text-[var(--text-muted)] mb-1">Ultimi errori</div>
          {st.recent_errors.map((e, i) => <div key={i} className="text-red-300">{fmt(e.at)} · {e.feature} · {e.error}</div>)}
        </div>
      )}
      <div className="noc-panel p-4">
        <Button size="sm" onClick={test} disabled={testing} className="gap-1" data-testid="ai-test-btn">
          <Play size={12} /> {testing ? "Prova in corso…" : "Prova AI"}
        </Button>
        <span className="ml-3 text-[11px] text-[var(--text-muted)]">Fa una chiamata breve al modello e mostra l'esito.</span>
        {res && <TestResult r={res} />}
      </div>
    </div>
  );
}
