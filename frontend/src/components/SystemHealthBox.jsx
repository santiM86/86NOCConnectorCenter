import { useEffect, useState, useCallback } from "react";
import axios from "axios";
import { toast } from "sonner";
import { Heartbeat, Trash } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

const BASE = process.env.REACT_APP_BACKEND_URL;
const API = `${BASE}/api/admin/system`;
const fmt = (v) => (v ? new Date(v).toLocaleString("it-IT") : "—");
const errMsg = (e) => e?.response?.data?.detail || "richiesta non riuscita";
const Dot = ({ on }) => <span className={on ? "text-emerald-400" : "text-red-400"}>{on ? "ok" : "KO"}</span>;

const HeartbeatForm = ({ hb, onChange }) => {
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const save = async () => {
    setBusy(true);
    try { const r = await axios.post(`${API}/heartbeat`, { url }); toast.success(r.data.message); setUrl(""); onChange(); }
    catch (e) { toast.error(errMsg(e)); }
    setBusy(false);
  };
  const remove = async () => {
    if (!window.confirm("Rimuovere l'URL heartbeat?")) return;
    try { await axios.delete(`${API}/heartbeat`); toast.success("URL rimosso"); onChange(); } catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <div className="flex gap-2 mt-2">
      <Input type="password" autoComplete="off" value={url} onChange={(e) => setUrl(e.target.value)}
        placeholder="https://hc-ping.com/…" className="h-8 text-xs" data-testid="heartbeat-url-input" />
      <Button size="sm" onClick={save} disabled={busy || !url.trim()} className="h-8" data-testid="heartbeat-save">{busy ? "Prova…" : "Salva e prova"}</Button>
      {hb?.source === "argus" && <Button size="sm" variant="outline" onClick={remove} className="h-8 gap-1" data-testid="heartbeat-remove"><Trash size={12} /> Rimuovi</Button>}
    </div>
  );
};

export const SystemHealthBox = () => {
  const [d, setD] = useState(null);
  const load = useCallback(() => { axios.get(`${API}/health`).then((r) => setD(r.data)).catch(() => setD({ error: true })); }, []);
  useEffect(() => { load(); }, [load]);
  if (!d) return null;
  if (d.error) return <div className="noc-panel p-4 text-xs text-red-400" data-testid="health-error">Stato non disponibile.</div>;
  const h = d.health, hb = d.heartbeat, lp = hb.last_ping;
  return (
    <div className="noc-panel p-4 text-xs space-y-1.5" data-testid="health-panel">
      <div className="font-semibold text-[var(--text-primary)] flex items-center gap-1"><Heartbeat size={13} /> Controllo esterno</div>
      <div data-testid="health-summary">Stato pubblico: <Dot on={h.ok} /> · database <Dot on={h.db_ok} /> · motore alert <Dot on={h.engine_ok} />
        <span className="text-[var(--text-muted)]"> (ultimo giro {h.engine_last_tick_age_s ?? "—"} s fa · versione {h.version || "—"})</span></div>
      <div className="text-[var(--text-muted)]">Indirizzo per UptimeRobot (parola chiave <code>"ok":true</code>):{" "}
        <code className="text-[var(--text-secondary)]" data-testid="health-public-url">{BASE}/api/health</code></div>
      <div data-testid="heartbeat-state">Heartbeat esterno: {hb.configured
        ? <span className="text-emerald-400">configurato {hb.hint}{hb.source === "argus" ? ` · da ${hb.set_by} il ${fmt(hb.set_at)}` : " · dal file .env"}</span>
        : <span className="text-orange-300">non configurato: se il server muore nessuno avvisa da fuori</span>}</div>
      {lp && <div className="text-[var(--text-muted)]" data-testid="heartbeat-last">Ultimo invio: {fmt(lp.at)} · {lp.ok ? "riuscito" : "fallito"} ({lp.info}){lp.fail_sent ? " · segnalato motore fermo" : ""}</div>}
      <HeartbeatForm hb={hb} onChange={load} />
    </div>
  );
};
