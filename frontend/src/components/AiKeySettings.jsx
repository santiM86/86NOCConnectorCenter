import { useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { Key, Trash, FloppyDisk } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/ai`;
const fmt = (v) => (v ? new Date(v).toLocaleString("it-IT") : "");
const errMsg = (e) => e?.response?.data?.detail || "richiesta non riuscita";

const KeyState = ({ info, p }) => {
  if (!info?.configured) return <span className="text-red-400" data-testid={`ai-key-${p}-state`}>non configurata</span>;
  return (
    <span className="text-emerald-400" data-testid={`ai-key-${p}-state`}>
      configurata ··· {info.last4 || "****"}
      <span className="text-[var(--text-muted)]">
        {info.source === "argus" ? ` · inserita da ${info.set_by} il ${fmt(info.set_at)}` : " · dal file .env del server"}
      </span>
    </span>
  );
};

export const AiKeyBox = ({ p, label, info, onChange }) => {
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState(null);
  const save = async () => {
    setBusy(true); setRes(null);
    try {
      const r = await axios.post(`${API}/key/${p}`, { key });
      setRes({ ok: true, msg: r.data.message }); setKey(""); onChange();
    } catch (e) { setRes({ ok: false, msg: errMsg(e) }); }
    setBusy(false);
  };
  const remove = async () => {
    if (!window.confirm(`Rimuovere la chiave ${label} salvata in ARGUS?`)) return;
    try { await axios.delete(`${API}/key/${p}`); toast.success("Chiave rimossa"); onChange(); } catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <div className="noc-panel p-4 space-y-2 text-xs" data-testid={`ai-key-${p}-box`}>
      <div className="flex items-center justify-between">
        <span className="font-semibold text-[var(--text-primary)] flex items-center gap-1"><Key size={13} /> Chiave {label}</span>
        <KeyState info={info} p={p} />
      </div>
      <div className="flex gap-2">
        <Input type="password" autoComplete="new-password" value={key} onChange={(e) => setKey(e.target.value)}
          placeholder="Incolla la nuova chiave" className="h-8 text-xs" data-testid={`ai-key-${p}-input`} />
        <Button size="sm" onClick={save} disabled={busy || key.trim().length < 8} className="h-8" data-testid={`ai-key-${p}-save`}>
          {busy ? "Prova in corso…" : "Salva e prova"}
        </Button>
        {info?.source === "argus" && (
          <Button size="sm" variant="outline" onClick={remove} className="h-8 gap-1" data-testid={`ai-key-${p}-remove`}><Trash size={12} /> Rimuovi</Button>
        )}
      </div>
      {res && <div className={res.ok ? "text-emerald-300" : "text-red-300"} data-testid={`ai-key-${p}-result`}>{res.msg}</div>}
    </div>
  );
};

export const AiConfigBox = ({ st, onChange }) => {
  const [f, setF] = useState({ model_fast: st.model_fast || "", model_deep: st.model_deep || "", daily_limit: String(st.daily_limit ?? "") });
  const set = (k) => (e) => setF({ ...f, [k]: e.target.value });
  const save = async () => {
    try {
      await axios.put(`${API}/config`, { model_fast: f.model_fast, model_deep: f.model_deep,
        daily_limit: f.daily_limit === "" ? null : Number(f.daily_limit) });
      toast.success("Configurazione AI salvata"); onChange();
    } catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <div className="noc-panel p-4 space-y-2 text-xs" data-testid="ai-config-box">
      <div className="font-semibold text-[var(--text-primary)]">Modelli e limite</div>
      <div className="grid grid-cols-3 gap-2">
        <label className="space-y-1"><span className="text-[var(--text-muted)]">Modello veloce</span>
          <Input value={f.model_fast} onChange={set("model_fast")} placeholder="claude-haiku-5-5" className="h-8 text-xs" data-testid="ai-config-model-fast" /></label>
        <label className="space-y-1"><span className="text-[var(--text-muted)]">Modello profondo</span>
          <Input value={f.model_deep} onChange={set("model_deep")} placeholder="claude-sonnet-5-5" className="h-8 text-xs" data-testid="ai-config-model-deep" /></label>
        <label className="space-y-1"><span className="text-[var(--text-muted)]">Chiamate al giorno (0 = nessun limite)</span>
          <Input type="number" min="0" value={f.daily_limit} onChange={set("daily_limit")} className="h-8 text-xs" data-testid="ai-config-daily-limit" /></label>
      </div>
      <Button size="sm" onClick={save} className="h-8 gap-1" data-testid="ai-config-save"><FloppyDisk size={12} /> Salva configurazione</Button>
      <span className="ml-3 text-[11px] text-[var(--text-muted)]">Campo vuoto = valore del file .env o predefinito.</span>
    </div>
  );
};
