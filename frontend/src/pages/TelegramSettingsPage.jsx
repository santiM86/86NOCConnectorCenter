import { useEffect, useState, useCallback } from "react";
import axios from "axios";
import { toast } from "sonner";
import { useNavigate } from "react-router-dom";
import { ArrowLeft, PaperPlaneTilt, Users, Moon, SunHorizon, Eye, LinkSimple, Trash } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/telegram`;
const errMsg = (e) => e?.response?.data?.detail || "richiesta non riuscita";
const SEVS = [["critical", "🔴 Critico"], ["high", "🟠 Alto"], ["medium", "🟡 Medio"], ["low", "🔵 Info"]];
const DAYS = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"];
const Time = ({ value, onChange, tid }) => (
  <Input value={value || ""} onChange={(e) => onChange(e.target.value)} placeholder="08:00" maxLength={5} inputMode="numeric" className="h-8 text-xs w-24" data-testid={tid} />
);

const Panel = ({ title, icon: I, tid, children }) => (
  <div className="noc-panel p-4 space-y-2 text-xs" data-testid={tid}>
    <div className="font-semibold text-[var(--text-primary)] flex items-center gap-1"><I size={13} /> {title}</div>{children}
  </div>
);
const Field = ({ label, children }) => <label className="space-y-1 block"><span className="text-[var(--text-muted)]">{label}</span>{children}</label>;
const save = async (patch, onSaved, ok = "Impostazioni salvate") => {
  try { const r = await axios.put(`${API}/settings`, patch); toast.success(ok); onSaved(r.data); } catch (e) { toast.error(errMsg(e)); }
};

const Buttons = ({ s, onSaved }) => {
  const [url, setUrl] = useState(s.public_url || window.location.origin);
  const call = async (path, body) => {
    try { const r = await axios.post(`${API}/webhook/${path}`, body); onSaved(r.data); toast.success(path === "enable" ? "Pulsanti attivi" : "Pulsanti disattivati"); }
    catch (e) { toast.error(errMsg(e)); }
  };
  return (
    <Panel title="Pulsanti nei messaggi" icon={LinkSimple} tid="tg-webhook">
      <div className="text-[var(--text-muted)]">Servono per "Prendo io", "Silenzia 1h" e "Apri". Indirizzo pubblico di ARGUS (https), usato anche per i link.</div>
      <div className="flex gap-2">
        <Input value={url} onChange={(e) => setUrl(e.target.value)} className="h-8 text-xs" data-testid="tg-public-url" />
        <Button size="sm" variant="outline" className="h-8" onClick={() => save({ public_url: url }, onSaved, "Indirizzo salvato")} data-testid="tg-public-url-save">Salva indirizzo</Button>
        <Button size="sm" className="h-8" onClick={() => call("enable", { public_url: url })} data-testid="tg-webhook-enable">{s.webhook_active ? "Riattiva" : "Attiva"}</Button>
        {s.webhook_active && <Button size="sm" variant="outline" className="h-8" onClick={() => call("disable", {})} data-testid="tg-webhook-disable">Disattiva</Button>}
      </div>
      <div data-testid="tg-webhook-status">{s.webhook_active ? <span className="text-emerald-400">Attivi · dal {String(s.webhook_set_at || "").slice(0, 16).replace("T", " ")}</span> : <span className="text-orange-300">Non attivi: i messaggi arrivano senza pulsanti funzionanti</span>}</div>
      {!s.token_set && <div className="text-red-400" data-testid="tg-token-missing">Token del bot non impostato: configuralo in Impostazioni › Alert Engine.</div>}
    </Panel>
  );
};

const Channels = ({ s, onSaved }) => {
  const [r, setR] = useState(s.routes);
  const [g, setG] = useState(s.group_minutes);
  return (
    <Panel title="Canali per gravità" icon={PaperPlaneTilt} tid="tg-routes">
      <div className="text-[var(--text-muted)]">ID della chat o del gruppo (es. -1001234567890). Vuoto = chat predefinita {s.default_chat_id || "(non impostata)"}.</div>
      <div className="grid grid-cols-4 gap-2">
        {SEVS.map(([k, l]) => <Field key={k} label={l}><Input value={r[k] || ""} onChange={(e) => setR({ ...r, [k]: e.target.value })} className="h-8 text-xs" data-testid={`tg-route-${k}`} /></Field>)}
      </div>
      <Field label="Raggruppa gli alert dello stesso cliente entro (minuti)"><Input type="number" min="1" max="30" value={g} onChange={(e) => setG(e.target.value)} className="h-8 text-xs w-24" data-testid="tg-group-minutes" /></Field>
      <Button size="sm" className="h-8" onClick={() => save({ routes: r, group_minutes: Number(g) }, onSaved)} data-testid="tg-routes-save">Salva</Button>
    </Panel>
  );
};

const Quiet = ({ s, onSaved }) => {
  const [f, setF] = useState({ quiet_enabled: s.quiet_enabled, quiet_start: s.quiet_start, quiet_end: s.quiet_end, quiet_severities: s.quiet_severities });
  const grp = (k) => (k === "low" ? ["low", "info"] : [k]);
  const tog = (k) => setF({ ...f, quiet_severities: f.quiet_severities.includes(k) ? f.quiet_severities.filter((x) => !grp(k).includes(x)) : [...f.quiet_severities, ...grp(k)] });
  return (
    <Panel title="Ore silenziose" icon={Moon} tid="tg-quiet">
      <label className="flex items-center gap-2"><input type="checkbox" checked={!!f.quiet_enabled} onChange={(e) => setF({ ...f, quiet_enabled: e.target.checked })} data-testid="tg-quiet-enabled" /> Attive: gli avvisi delle gravità scelte arrivano in un riepilogo a fine fascia. Sede/dispositivi giù e guasti hardware arrivano sempre.</label>
      <div className="flex gap-2 items-end">
        <Field label="Dalle"><Time value={f.quiet_start} onChange={(v) => setF({ ...f, quiet_start: v })} tid="tg-quiet-start-t" /></Field>
        <Field label="Alle"><Time value={f.quiet_end} onChange={(v) => setF({ ...f, quiet_end: v })} tid="tg-quiet-end-t" /></Field>
        {SEVS.map(([k, l]) => <label key={k} className="flex items-center gap-1 pb-2"><input type="checkbox" checked={f.quiet_severities.includes(k)} onChange={() => tog(k)} data-testid={`tg-quiet-sev-${k}`} />{l}</label>)}
      </div>
      <Button size="sm" className="h-8" onClick={() => save(f, onSaved)} data-testid="tg-quiet-save">Salva</Button>
    </Panel>
  );
};

const MODES = [["replies", "Solo le risposte (risolto, escalation, note): la scheda resta con lo stato"], ["all", "Anche la scheda principale"], ["off", "Non cancellare nulla"]];
const AutoDelete = ({ s, onSaved }) => {
  const [f, setF] = useState({ autodelete_mode: s.autodelete_mode, autodelete_minutes: s.autodelete_minutes });
  return (
    <Panel title="Cancellazione automatica dopo il rientro" icon={Trash} tid="tg-autodelete">
      <div className="space-y-1">{MODES.map(([k, l]) => (
        <label key={k} className="flex items-center gap-2"><input type="radio" name="tg-ad" checked={f.autodelete_mode === k} onChange={() => setF({ ...f, autodelete_mode: k })} data-testid={`tg-autodelete-${k}`} />{l}</label>))}
      </div>
      <Field label="Dopo quanti minuti dal rientro (Telegram consente fino a 48 h)"><Input type="number" min="0" max="2880" value={f.autodelete_minutes} onChange={(e) => setF({ ...f, autodelete_minutes: e.target.value })} className="h-8 text-xs w-24" data-testid="tg-autodelete-minutes" /></Field>
      <Button size="sm" className="h-8" onClick={() => save({ ...f, autodelete_minutes: Number(f.autodelete_minutes) }, onSaved)} data-testid="tg-autodelete-save">Salva</Button>
    </Panel>
  );
};

const Morning = ({ s, onSaved }) => {
  const [f, setF] = useState({ morning_enabled: s.morning_enabled, morning_time: s.morning_time, morning_days: s.morning_days });
  const tog = (d) => setF({ ...f, morning_days: f.morning_days.includes(d) ? f.morning_days.filter((x) => x !== d) : [...f.morning_days, d].sort() });
  return (
    <Panel title="Riepilogo mattutino" icon={SunHorizon} tid="tg-morning">
      <label className="flex items-center gap-2"><input type="checkbox" checked={!!f.morning_enabled} onChange={(e) => setF({ ...f, morning_enabled: e.target.checked })} data-testid="tg-morning-enabled" /> Per cliente: critici/alti aperti, chi li ha presi in carico, risolti nella notte</label>
      <div className="flex gap-3 items-end">
        <Field label="Orario"><Time value={f.morning_time} onChange={(v) => setF({ ...f, morning_time: v })} tid="tg-morning-time" /></Field>
        {DAYS.map((d, i) => <label key={d} className="flex items-center gap-1 pb-2"><input type="checkbox" checked={f.morning_days.includes(i)} onChange={() => tog(i)} data-testid={`tg-morning-day-${i}`} />{d}</label>)}
      </div>
      <Button size="sm" className="h-8" onClick={() => save(f, onSaved)} data-testid="tg-morning-save">Salva</Button>
    </Panel>
  );
};

const UserMap = ({ s, onSaved }) => {
  const [map, setMap] = useState(s.user_map);
  const [add, setAdd] = useState({ tg_id: "", tg_name: "", user_id: "" });
  const name = (id) => (s.users.find((u) => u.id === id) || {}).name || id;
  const commit = (m, after) => save({ user_map: m }, (d) => { setMap(d.user_map); if (after) after(); onSaved(d); }, "Associazioni salvate");
  return (
    <Panel title="Tecnici Telegram → utenti ARGUS" icon={Users} tid="tg-usermap">
      <div className="text-[var(--text-muted)]">Solo gli utenti associati possono usare i pulsanti; gli altri ricevono un rifiuto. Chi scrive /start al bot o preme un pulsante compare in "da associare".</div>
      {map.map((m) => (
        <div key={m.tg_id} className="flex items-center gap-2" data-testid={`tg-map-${m.tg_id}`}>
          <span className="w-56">{m.tg_name || "Telegram"} · {m.tg_id}</span><span>→ {name(m.user_id)}</span>
          <Button size="sm" variant="outline" className="h-6 text-[10px]" onClick={() => commit(map.filter((x) => x.tg_id !== m.tg_id))} data-testid={`tg-map-remove-${m.tg_id}`}>Rimuovi</Button>
        </div>))}
      {s.unmapped_seen.length > 0 && <div className="pt-1" data-testid="tg-unmapped">Da associare: {s.unmapped_seen.map((u) => (
        <button key={u.tg_id} className="underline mr-2" onClick={() => setAdd({ ...add, tg_id: u.tg_id, tg_name: u.tg_name || u.tg_username })} data-testid={`tg-unmapped-${u.tg_id}`}>{u.tg_name || u.tg_username || u.tg_id} ({u.tg_id})</button>))}</div>}
      <div className="flex gap-2">
        <Input placeholder="ID Telegram" value={add.tg_id} onChange={(e) => setAdd({ ...add, tg_id: e.target.value })} className="h-8 text-xs w-40" data-testid="tg-map-tgid" />
        <Input placeholder="Nome (facoltativo)" value={add.tg_name} onChange={(e) => setAdd({ ...add, tg_name: e.target.value })} className="h-8 text-xs w-40" data-testid="tg-map-tgname" />
        <Select value={add.user_id} onValueChange={(v) => setAdd({ ...add, user_id: v })}>
          <SelectTrigger className="h-8 text-xs w-72" data-testid="tg-map-user"><SelectValue placeholder="Utente ARGUS…" /></SelectTrigger>
          <SelectContent>{s.users.map((u) => <SelectItem key={u.id} value={u.id} className="text-xs" data-testid={`tg-map-user-${u.id}`}>{u.name} · {u.email} ({u.role})</SelectItem>)}</SelectContent>
        </Select>
        <Button size="sm" className="h-8" disabled={!add.tg_id || !add.user_id} onClick={() => commit([...map.filter((x) => x.tg_id !== add.tg_id), add], () => setAdd({ tg_id: "", tg_name: "", user_id: "" }))} data-testid="tg-map-add">Associa</Button>
      </div>
    </Panel>
  );
};

const Previews = () => {
  const [list, setList] = useState([]);
  useEffect(() => { axios.get(`${API}/previews`).then((r) => setList(r.data.previews)).catch(() => {}); }, []);
  const send = async (k) => { try { await axios.post(`${API}/previews/${k}/send`); toast.success("Messaggio di prova inviato"); } catch (e) { toast.error(errMsg(e)); } };
  return (
    <Panel title="Anteprima messaggi" icon={Eye} tid="tg-previews">
      <div className="grid md:grid-cols-2 gap-3">
        {list.map((p) => (
          <div key={p.kind} className="border border-[var(--bg-border)] rounded p-2 space-y-2" data-testid={`tg-preview-${p.kind}`}>
            <div className="flex justify-between items-center"><span className="font-medium">{p.label}</span>
              <Button size="sm" variant="outline" className="h-6 text-[10px]" onClick={() => send(p.kind)} data-testid={`tg-preview-send-${p.kind}`}>Invia messaggio di prova</Button></div>
            <div className="whitespace-pre-wrap text-[11px] leading-snug text-[var(--text-secondary)] [&_a]:text-cyan-300 [&_a]:underline" dangerouslySetInnerHTML={{ __html: p.text }} />
          </div>))}
      </div>
    </Panel>
  );
};

export default function TelegramSettingsPage() {
  const navigate = useNavigate();
  const [s, setS] = useState(null);
  const load = useCallback(() => { axios.get(`${API}/settings`).then((r) => setS(r.data)).catch(() => setS({ error: true })); }, []);
  useEffect(() => { load(); }, [load]);
  if (!s) return <div className="p-6 text-xs text-[var(--text-muted)]">Caricamento…</div>;
  if (s.error) return <div className="p-6 text-xs text-red-400" data-testid="tg-settings-error">Impossibile leggere le impostazioni Telegram (solo admin).</div>;
  const k = String(s.webhook_set_at) + s.user_map.length;
  return (
    <div className="p-6 max-w-5xl space-y-4" data-testid="telegram-settings-page">
      <button onClick={() => navigate("/settings")} className="flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text-primary)]" data-testid="tg-settings-back"><ArrowLeft size={12} /> Impostazioni</button>
      <h1 className="text-lg font-semibold text-[var(--text-primary)]">Telegram</h1>
      <Buttons key={`b-${k}`} s={s} onSaved={setS} />
      <Channels s={s} onSaved={setS} />
      <Quiet s={s} onSaved={setS} />
      <Morning s={s} onSaved={setS} />
      <AutoDelete s={s} onSaved={setS} />
      <UserMap key={`u-${k}`} s={s} onSaved={setS} />
      <Previews />
    </div>
  );
}
