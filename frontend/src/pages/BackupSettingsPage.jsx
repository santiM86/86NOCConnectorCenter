import { useEffect, useState, useCallback } from "react";
import axios from "axios";
import { toast } from "sonner";
import { useNavigate } from "react-router-dom";
import { ArrowLeft, Database, CloudArrowUp, Key, Play, ArrowCounterClockwise, Trash } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useAuth } from "@/App";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/backup`;
const errMsg = (e) => e?.response?.data?.detail || "richiesta non riuscita";
const LABELS = { b2: "Backblaze B2", s3: "S3 compatibile (AWS, Wasabi, MinIO…)", sftp: "SFTP", webdav: "WebDAV (Nextcloud, SharePoint…)" };
const FIELD = { account: "Key ID", key: "Application key", provider: "Provider (es. AWS, Wasabi, Other)", endpoint: "Endpoint", region: "Regione",
  access_key_id: "Access key ID", secret_access_key: "Secret access key", host: "Host", port: "Porta", user: "Utente", pass: "Password", url: "URL", vendor: "Tipo (other, nextcloud, sharepoint)" };

const Panel = ({ title, icon: I, tid, children }) => (
  <div className="noc-panel p-4 space-y-2 text-xs" data-testid={tid}>
    <div className="font-semibold text-[var(--text-primary)] flex items-center gap-1"><I size={13} /> {title}</div>{children}
  </div>
);
const Field = ({ label, children }) => <label className="space-y-1 block"><span className="text-[var(--text-muted)]">{label}</span>{children}</label>;

const Tools = ({ tools }) => (
  <Panel title="Strumenti" icon={Database} tid="backup-tools">
    {Object.entries(tools || {}).map(([n, t]) => (
      <div key={n} data-testid={`backup-tool-${n}`}>{n}: {t.ok ? <span className="text-emerald-400">{t.version}{t.bundled ? " · installato dal deploy" : " · di sistema"}</span>
        : <span className="text-orange-300">non presente: lo installa il prossimo deploy</span>}</div>))}
  </Panel>
);

const General = ({ s, onSaved }) => {
  const [f, setF] = useState({ enabled: s.enabled, time: s.time, keep_daily: s.keep_daily, keep_weekly: s.keep_weekly, dir: s.dir, exclude: (s.exclude || []).join(", ") });
  const set = (k) => (e) => setF({ ...f, [k]: e.target.type === "checkbox" ? e.target.checked : e.target.value });
  const save = async () => {
    try { await axios.put(`${API}/settings`, { ...f, exclude: f.exclude.split(",").map((x) => x.trim()).filter(Boolean) }); toast.success("Impostazioni salvate"); onSaved(); }
    catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <Panel title="Backup notturno" icon={Database} tid="backup-general">
      <label className="flex items-center gap-2"><input type="checkbox" checked={!!f.enabled} onChange={set("enabled")} data-testid="backup-enabled" /> Backup automatico attivo</label>
      <div className="grid grid-cols-4 gap-2">
        <Field label="Orario (ora italiana)"><Input type="time" value={f.time} onChange={set("time")} className="h-8 text-xs" data-testid="backup-time" /></Field>
        <Field label="Giornalieri da tenere"><Input type="number" min="1" value={f.keep_daily} onChange={set("keep_daily")} className="h-8 text-xs" data-testid="backup-keep-daily" /></Field>
        <Field label="Settimanali da tenere"><Input type="number" min="0" value={f.keep_weekly} onChange={set("keep_weekly")} className="h-8 text-xs" data-testid="backup-keep-weekly" /></Field>
        <Field label="Cartella sul server"><Input value={f.dir} onChange={set("dir")} className="h-8 text-xs" data-testid="backup-dir" /></Field>
      </div>
      <Field label="Collezioni escluse (ricostruibili o temporanee)"><Input value={f.exclude} onChange={set("exclude")} className="h-8 text-xs" data-testid="backup-exclude" /></Field>
      <Button size="sm" onClick={save} className="h-8" data-testid="backup-general-save">Salva</Button>
    </Panel>
  );
};

const Destination = ({ s, onSaved }) => {
  const d = s.dest || {};
  const [f, setF] = useState({ type: d.type || "b2", path: d.path || "", crypt: s.crypt, crypt_password: "", ...Object.fromEntries(Object.entries(d).filter(([k]) => k !== "secrets_set")) });
  const spec = s.dest_types[f.type] || { fields: [], secrets: [] };
  const set = (k) => (e) => setF({ ...f, [k]: e.target.type === "checkbox" ? e.target.checked : e.target.value });
  const call = async (fn, ok) => { try { const r = await fn(); toast.success(ok(r)); onSaved(); } catch (e) { toast.error(errMsg(e)); } };
  return (
    <Panel title="Copia fuori dal server" icon={CloudArrowUp} tid="backup-destination">
      {!s.dest && <div className="text-orange-300" data-testid="backup-dest-missing">Nessuna destinazione: i backup restano solo sul server.</div>}
      <Field label="Destinazione">
        <select value={f.type} onChange={set("type")} className="h-8 w-full rounded bg-transparent border border-[var(--bg-border)] px-2" data-testid="backup-dest-type">
          {Object.keys(s.dest_types).map((t) => <option key={t} value={t} className="bg-black">{LABELS[t] || t}</option>)}
        </select>
      </Field>
      <div className="grid grid-cols-2 gap-2">
        {spec.fields.map((k) => <Field key={k} label={FIELD[k] || k}><Input value={f[k] || ""} onChange={set(k)} className="h-8 text-xs" data-testid={`backup-dest-${k}`} /></Field>)}
        {spec.secrets.map((k) => <Field key={k} label={`${FIELD[k] || k}${d.secrets_set?.[k] && d.type === f.type ? " (salvata: lascia vuoto per non cambiarla)" : ""}`}>
          <Input type="password" autoComplete="new-password" value={f[k] || ""} onChange={set(k)} className="h-8 text-xs" data-testid={`backup-dest-${k}`} /></Field>)}
        <Field label={f.type === "b2" || f.type === "s3" ? "Bucket/cartella (es. argus-backup/prod)" : "Cartella"}><Input value={f.path} onChange={set("path")} className="h-8 text-xs" data-testid="backup-dest-path" /></Field>
      </div>
      <label className="flex items-center gap-2"><input type="checkbox" checked={!!f.crypt} onChange={set("crypt")} data-testid="backup-crypt" /> Cifra i backup fuori sede (rclone crypt)</label>
      {f.crypt && <Field label={`Password di cifratura (min 12)${s.crypt_password_set ? " · salvata: lascia vuoto per non cambiarla" : ""}. Conservala anche fuori da ARGUS: senza, i backup esterni sono illeggibili.`}>
        <Input type="password" autoComplete="new-password" value={f.crypt_password} onChange={set("crypt_password")} className="h-8 text-xs" data-testid="backup-crypt-password" /></Field>}
      <div className="flex gap-2">
        <Button size="sm" className="h-8" data-testid="backup-dest-save" onClick={() => call(() => axios.put(`${API}/destination`, f), () => "Destinazione salvata")}>Salva</Button>
        <Button size="sm" variant="outline" className="h-8" data-testid="backup-dest-test" onClick={() => call(() => axios.post(`${API}/destination/test`), (r) => `Prova destinazione: ${r.data.message}`)}>Prova destinazione</Button>
        {s.dest && <Button size="sm" variant="outline" className="h-8 gap-1" data-testid="backup-dest-remove" onClick={() => window.confirm("Rimuovere la destinazione?") && call(() => axios.delete(`${API}/destination`), () => "Destinazione rimossa")}><Trash size={12} /> Rimuovi</Button>}
      </div>
    </Panel>
  );
};

const Actions = () => {
  const run = async (kind) => { try { const r = await axios.post(`${API}/run`, { kind }); toast.success(r.data.message); } catch (e) { toast.error(errMsg(e)); } };
  return (
    <Panel title="Esegui ora" icon={Play} tid="backup-actions">
      <div className="flex gap-2">
        <Button size="sm" className="h-8 gap-1" onClick={() => run("backup")} data-testid="backup-run-now"><Play size={12} /> Esegui backup ora</Button>
        <Button size="sm" variant="outline" className="h-8 gap-1" onClick={() => run("restore_test")} data-testid="backup-restore-now"><ArrowCounterClockwise size={12} /> Prova ripristino ora</Button>
      </div>
      <div className="text-[var(--text-muted)]">La prova ripristina l'ultimo backup in un database temporaneo, confronta i conteggi con la produzione e lo cancella. Fallo una volta al mese. Esito in Stato sistema e su Telegram.</div>
    </Panel>
  );
};

const VaultKey = ({ isSuper }) => {
  const [pp, setPp] = useState(""); const [code, setCode] = useState("");
  const exp = async () => {
    try {
      const { data } = await axios.post(`${API}/vault-key-export`, { passphrase: pp, code });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
      a.download = `argus-chiave-vault-${new Date().toISOString().slice(0, 10)}.json`; a.click();
      toast.success("Chiave esportata (cifrata con la tua passphrase)"); setPp(""); setCode("");
    } catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <Panel title="Chiave del vault" icon={Key} tid="backup-vault-key">
      <div className="text-orange-300">Senza la chiave di cifratura del vault le credenziali di un backup ripristinato sono illeggibili. Esportala e conservala in un posto sicuro, separato dal server e dai backup (es. password manager o cassaforte).</div>
      {isSuper ? (
        <div className="flex gap-2">
          <Input type="password" autoComplete="new-password" placeholder="Passphrase (min 16 caratteri)" value={pp} onChange={(e) => setPp(e.target.value)} className="h-8 text-xs" data-testid="vault-export-passphrase" />
          <Input inputMode="numeric" placeholder="Codice 2FA" value={code} onChange={(e) => setCode(e.target.value)} className="h-8 text-xs w-32" data-testid="vault-export-code" />
          <Button size="sm" className="h-8" onClick={exp} disabled={pp.length < 16 || code.length < 6} data-testid="vault-export-btn">Esporta chiave vault</Button>
        </div>
      ) : <div className="text-[var(--text-muted)]" data-testid="vault-export-superadmin-only">L'esportazione è riservata al superadmin.</div>}
    </Panel>
  );
};

export default function BackupSettingsPage() {
  const navigate = useNavigate();
  const { user } = useAuth() || {};
  const [s, setS] = useState(null);
  const load = useCallback(() => { axios.get(`${API}/settings`).then((r) => setS(r.data)).catch(() => setS({ error: true })); }, []);
  useEffect(() => { load(); }, [load]);
  if (!s) return <div className="p-6 text-xs text-[var(--text-muted)]">Caricamento…</div>;
  if (s.error) return <div className="p-6 text-xs text-red-400" data-testid="backup-settings-error">Impossibile leggere le impostazioni backup.</div>;
  return (
    <div className="p-6 max-w-3xl space-y-4" data-testid="backup-settings-page">
      <button onClick={() => navigate("/settings")} className="flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text-primary)]" data-testid="backup-settings-back"><ArrowLeft size={12} /> Impostazioni</button>
      <h1 className="text-lg font-semibold text-[var(--text-primary)]">Backup</h1>
      <Tools tools={s.tools} />
      <General key={`g-${s.updated_at}`} s={s} onSaved={load} />
      <Destination key={`d-${s.updated_at}`} s={s} onSaved={load} />
      <Actions />
      <VaultKey isSuper={user?.role === "superadmin"} />
    </div>
  );
}
