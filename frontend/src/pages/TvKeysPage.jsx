import { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { useNavigate } from "react-router-dom";
import { Television, Copy, Prohibit, ArrowLeft } from "@phosphor-icons/react";
import { QRCodeSVG } from "qrcode.react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/tv-keys`;
const fmt = (v) => (v ? new Date(v).toLocaleString("it-IT") : "mai");

const KeyRow = ({ k, onRevoke }) => (
  <div className="flex items-center justify-between gap-3 py-2 border-t border-[var(--bg-border)] text-xs" data-testid={`tv-key-row-${k.id}`}>
    <div>
      <div className="text-[var(--text-primary)] font-medium">{k.name} <span className="text-[var(--text-muted)] font-mono">{k.prefix}…</span></div>
      <div className="text-[var(--text-muted)] text-[11px]">Creata {fmt(k.created_at)} da {k.created_by} · ultimo uso {fmt(k.last_used_at)}{k.last_ip ? ` (${k.last_ip})` : ""}</div>
    </div>
    {k.revoked_at ? (
      <span className="text-red-400 text-[11px]" data-testid={`tv-key-revoked-${k.id}`}>Revocata {fmt(k.revoked_at)}</span>
    ) : (
      <Button size="sm" variant="outline" className="h-7 gap-1 border-red-500/30 text-red-300" onClick={() => onRevoke(k)} data-testid={`tv-key-revoke-${k.id}`}>
        <Prohibit size={12} /> Revoca
      </Button>
    )}
  </div>
);

const FIELDS = [
  ["connector_offline_min", "Connettore offline dopo (min)", 2, 60],
  ["feed_per_client", "Allarmi per cliente nel feed", 5, 100],
  ["refresh_sec", "Aggiornamento schermo (s)", 3, 60],
  ["popup_sec", "Durata popup allarme (s)", 5, 300],
  ["stale_banner_sec", "Avviso 'dati non aggiornati' dopo (s)", 10, 600],
];

const TvThresholds = () => {
  const [f, setF] = useState(null);
  useEffect(() => { axios.get(`${API}/settings`).then(({ data }) => setF(data)).catch(() => {}); }, []);
  if (!f) return null;
  const save = async () => {
    try { const { data } = await axios.put(`${API}/settings`, f); setF(data); toast.success("Soglie TV salvate"); }
    catch (e) { toast.error(e.response?.data?.detail?.toString?.() || "Errore salvataggio"); }
  };
  return (
    <div className="noc-panel p-4 space-y-3 text-xs" data-testid="tv-thresholds">
      <div className="font-semibold text-[var(--text-primary)]">Soglie degli schermi</div>
      <div className="grid grid-cols-2 gap-3">
        {FIELDS.map(([k, label, lo, hi]) => (
          <label key={k} className="space-y-1 block"><span className="text-[var(--text-muted)]">{label} ({lo}–{hi})</span>
            <Input type="number" min={lo} max={hi} value={f[k]} onChange={(e) => setF({ ...f, [k]: e.target.value })} className="h-8 text-xs w-28" data-testid={`tv-th-${k}`} /></label>))}
        <label className="space-y-1 block"><span className="text-[var(--text-muted)]">Feed "altri allarmi": gravità minima</span>
          <select value={f.feed_min_severity} onChange={(e) => setF({ ...f, feed_min_severity: e.target.value })} className="h-8 text-xs bg-[var(--bg-panel)] border border-[var(--bg-border)] rounded px-2 block" data-testid="tv-th-feed_min_severity">
            <option value="high">Critici e alti</option><option value="critical">Solo critici</option>
          </select></label>
      </div>
      <Button size="sm" className="h-8" onClick={save} data-testid="tv-th-save">Salva soglie</Button>
    </div>
  );
};

export default function TvKeysPage() {
  const navigate = useNavigate();
  const [keys, setKeys] = useState([]);
  const [name, setName] = useState("");
  const [created, setCreated] = useState(null);
  const load = useCallback(() => { axios.get(API).then(({ data }) => setKeys(data)).catch(() => toast.error("Errore caricamento chiavi TV")); }, []);
  useEffect(() => { load(); }, [load]);
  useEffect(() => { document.querySelector("[data-testid='tv-keys-page']")?.scrollIntoView({ block: "start" }); }, []);
  const tvUrl = (key) => `${window.location.origin}/tv?key=${key}`;
  const create = async () => {
    try {
      const { data } = await axios.post(API, { name });
      setCreated(data); setName(""); load();
    } catch (e) { toast.error(e.response?.data?.detail?.toString?.() || "Errore creazione chiave"); }
  };
  const revoke = async (k) => {
    if (!window.confirm(`Revocare la chiave "${k.name}"? Lo schermo smetterà subito di mostrare i dati.`)) return;
    try { await axios.post(`${API}/${k.id}/revoke`); toast.success("Chiave revocata"); load(); }
    catch (e) { toast.error(e.response?.data?.detail?.toString?.() || "Errore revoca"); }
  };
  const copy = (txt) => navigator.clipboard?.writeText(txt).then(() => toast.success("Indirizzo copiato"));
  return (
    <div className="max-w-3xl mx-auto p-5 space-y-4" data-testid="tv-keys-page">
      <button onClick={() => navigate("/settings")} className="flex items-center gap-1 text-xs text-[var(--text-muted)]" data-testid="tv-keys-back-btn"><ArrowLeft size={12} /> Impostazioni</button>
      <div className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]"><Television size={20} /> Schermi TV</div>
      <p className="text-xs text-[var(--text-muted)]">Ogni schermo TV usa una sua chiave. Apri sulla TV l'indirizzo mostrato una sola volta alla creazione: la chiave resta salvata nel browser della TV. Revocando la chiave lo schermo smette subito di mostrare i dati.</p>
      <div className="flex gap-2">
        <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="Nome schermo (es. TV sala NOC)" className="h-8 text-xs" data-testid="tv-key-name-input" />
        <Button size="sm" onClick={create} disabled={!name.trim()} className="h-8" data-testid="tv-key-create-btn">Crea chiave</Button>
      </div>
      {created && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 space-y-2" data-testid="tv-key-created">
          <div className="text-xs text-amber-200 font-semibold">Indirizzo per "{created.name}": copialo ora, non verrà più mostrato.</div>
          <div className="bg-white p-3 rounded inline-block" data-testid="tv-key-qr">
            <QRCodeSVG value={tvUrl(created.key)} size={200} />
          </div>
          <div className="text-[11px] text-amber-200/80">Inquadra il QR con la TV o con il telefono collegato alla TV per aprire l'indirizzo.</div>
          <div className="flex items-center gap-2">
            <code className="text-[11px] break-all text-[var(--text-primary)]" data-testid="tv-key-created-url">{tvUrl(created.key)}</code>
            <Button size="sm" variant="outline" className="h-7 gap-1" onClick={() => copy(tvUrl(created.key))} data-testid="tv-key-copy-btn"><Copy size={12} /> Copia</Button>
          </div>
        </div>
      )}
      <TvThresholds />
      <div data-testid="tv-keys-list">
        {keys.length === 0 && <div className="text-xs text-[var(--text-muted)]">Nessuna chiave creata.</div>}
        {keys.map((k) => <KeyRow key={k.id} k={k} onRevoke={revoke} />)}
      </div>
    </div>
  );
}
