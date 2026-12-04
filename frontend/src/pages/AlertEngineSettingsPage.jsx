import { useState, useEffect, useCallback } from "react";
import { useNavigate } from "react-router-dom";
import axios from "axios";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  ArrowLeft, BellRinging, Pulse, Cloud, PaperPlaneTilt, ArrowsClockwise,
  Warning, CheckCircle, Broadcast, ShieldCheck, Lightning, ChartLineUp, TreeStructure,
} from "@phosphor-icons/react";
import { AlertRulesPanel } from "@/components/AlertRulesPanel";
import { AlertGuardPanel } from "@/components/AlertGuardPanel";
import { AlertDependenciesPanel } from "@/components/AlertDependenciesPanel";

const API = process.env.REACT_APP_BACKEND_URL;

const NumField = ({ label, hint, value, onChange, testid }) => (
  <div>
    <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">{label}</Label>
    <Input
      type="number" min={0} value={value ?? ""}
      onChange={(e) => onChange(e.target.value === "" ? "" : Number(e.target.value))}
      className="h-9 text-sm font-mono bg-[var(--bg-panel)] border-[var(--bg-border)] mt-1"
      data-testid={testid}
    />
    {hint && <p className="text-[9px] text-[var(--text-muted)] mt-1">{hint}</p>}
  </div>
);

const Section = ({ icon: Icon, color, title, desc, children }) => (
  <div className="rounded-xl border border-[var(--bg-border)] bg-[var(--bg-card)] p-4 space-y-4">
    <div className="flex items-center gap-2">
      <Icon size={16} weight="bold" style={{ color }} />
      <div>
        <h3 className="text-xs font-bold text-[var(--text-primary)]">{title}</h3>
        {desc && <p className="text-[10px] text-[var(--text-muted)]">{desc}</p>}
      </div>
    </div>
    {children}
  </div>
);

export default function AlertEngineSettingsPage() {
  const navigate = useNavigate();
  const token = localStorage.getItem("noc_token");
  const headers = { Authorization: `Bearer ${token}` };

  const [cfg, setCfg] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState(null);
  const [tgToken, setTgToken] = useState("");
  const [detected, setDetected] = useState(null);
  const [busy, setBusy] = useState("");
  const [coverage, setCoverage] = useState(null);

  const reload = useCallback(async () => {
    try {
      const [c, s] = await Promise.all([
        axios.get(`${API}/api/alert-engine/config`, { headers }),
        axios.get(`${API}/api/alert-engine/status`, { headers }),
      ]);
      setCfg(c.data);
      setStatus(s.data);
    } catch {
      toast.error("Errore caricamento configurazione Alert Engine");
    } finally {
      setLoading(false);
    }
    try {
      const cov = await axios.get(`${API}/api/alert-engine/match-coverage`, { headers });
      setCoverage(cov.data?.clients || []);
    } catch { /* opzionale */ }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => { reload(); }, [reload]);

  const set = (k, v) => setCfg((p) => ({ ...p, [k]: v }));
  const toggleChannel = (ch) => {
    const cur = new Set(cfg.channels || []);
    if (cur.has(ch)) cur.delete(ch); else cur.add(ch);
    set("channels", Array.from(cur));
  };

  const save = async () => {
    setSaving(true);
    try {
      const payload = { ...cfg };
      delete payload.telegram_bot_token_set;
      if (tgToken.trim()) payload.telegram_bot_token = tgToken.trim();
      else delete payload.telegram_bot_token;
      const r = await axios.put(`${API}/api/alert-engine/config`, payload, { headers });
      setCfg(r.data);
      setTgToken("");
      toast.success("Configurazione salvata");
    } catch (e) {
      toast.error(e.response?.data?.detail || "Errore salvataggio");
    } finally { setSaving(false); }
  };

  const runNow = async () => {
    setBusy("run");
    try {
      const r = await axios.post(`${API}/api/alert-engine/run-now`, {}, { headers });
      toast.success(`Scansione eseguita: ${r.data.result.vital_actions} vitali, ${r.data.result.datto_actions} Datto`);
      reload();
    } catch (e) { toast.error(e.response?.data?.detail || "Errore"); }
    finally { setBusy(""); }
  };

  const testTelegram = async () => {
    setBusy("test");
    try {
      await axios.post(`${API}/api/alert-engine/telegram/test`,
        { token: tgToken.trim() || undefined, chat_id: cfg.telegram_chat_id || undefined }, { headers });
      toast.success("Messaggio di test inviato su Telegram!");
    } catch (e) { toast.error(e.response?.data?.detail || "Invio fallito — verifica token e chat_id"); }
    finally { setBusy(""); }
  };

  const detectChats = async () => {
    setBusy("detect");
    try {
      const qs = tgToken.trim() ? `?token=${encodeURIComponent(tgToken.trim())}` : "";
      const r = await axios.get(`${API}/api/alert-engine/telegram/detect-chats${qs}`, { headers });
      setDetected(r.data.chats || []);
      if (!(r.data.chats || []).length) toast.info("Nessuna chat trovata. Invia prima /start al bot da Telegram.");
    } catch (e) { toast.error(e.response?.data?.detail || "Errore"); }
    finally { setBusy(""); }
  };

  const resolveSwitchLinks = async () => {
    setBusy("switch");
    try {
      const r = await axios.post(`${API}/api/topology/resolve-switch-links`, {}, { headers });
      toast.success(`Link switch ricalcolati dalla FDB: ${r.data.devices_mapped} device mappati.`);
    } catch (e) { toast.error(e.response?.data?.detail || "Errore"); }
    finally { setBusy(""); }
  };

  if (loading || !cfg) {
    return <div className="p-8 text-sm text-[var(--text-muted)]">Caricamento…</div>;
  }

  const channels = cfg.channels || [];

  return (
    <div className="max-w-4xl mx-auto p-5 space-y-4" data-testid="alert-engine-settings">
      {/* Header */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-3">
          <Button variant="ghost" size="sm" onClick={() => navigate("/settings")} className="h-8 gap-1" data-testid="back-btn">
            <ArrowLeft size={14} /> Indietro
          </Button>
          <div>
            <h1 className="text-lg font-bold text-[var(--text-primary)] flex items-center gap-2">
              <BellRinging size={20} weight="bold" className="text-amber-400" /> Alert Engine proattivo
            </h1>
            <p className="text-[11px] text-[var(--text-muted)]">Avvisi automatici per dispositivi vitali offline e disconnessioni Datto RMM.</p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={runNow} disabled={busy === "run"} className="h-8 gap-1 border-cyan-500/30 text-cyan-300" data-testid="run-now-btn">
            <Lightning size={13} weight="bold" /> {busy === "run" ? "Scansione…" : "Esegui scansione ora"}
          </Button>
          <Button size="sm" onClick={save} disabled={saving} className="h-8 bg-amber-600 hover:bg-amber-700 text-white" data-testid="save-btn">
            {saving ? "Salvataggio…" : "Salva"}
          </Button>
        </div>
      </div>

      <AlertGuardPanel />

      {/* Master toggle + status */}
      <div className="rounded-xl border border-[var(--bg-border)] bg-[var(--bg-panel)] p-4 flex items-center justify-between flex-wrap gap-3">
        <div className="flex items-center gap-3">
          <Switch checked={!!cfg.enabled} onCheckedChange={(v) => set("enabled", v)} data-testid="enabled-switch" />
          <div>
            <p className="text-sm font-semibold text-[var(--text-primary)]">Motore {cfg.enabled ? "attivo" : "disattivato"}</p>
            <p className="text-[10px] text-[var(--text-muted)]">Scansione automatica ogni 60 secondi.</p>
          </div>
        </div>
        {status?.last_run?.at && (
          <div className="text-[10px] text-[var(--text-muted)] text-right">
            <div>Ultima scansione: {new Date(status.last_run.at).toLocaleTimeString("it-IT")}</div>
            <div>{status.vital_offline_tracked} vitali monitorati · {status.datto_offline_tracked} server Datto</div>
          </div>
        )}
      </div>

      {/* Vital devices */}
      <Section icon={Pulse} color="#F59E0B" title="Dispositivi vitali offline"
        desc="Soglie di escalation per i device marcati come vitali (non silenziabili).">
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <NumField label="Warning dopo (minuti)" hint="Alert ALTO dopo N minuti di offline continuo." value={cfg.vital_warn_minutes} onChange={(v) => set("vital_warn_minutes", v)} testid="vital-warn" />
          <NumField label="Critico dopo (minuti)" hint="Escalation a CRITICO dopo N minuti." value={cfg.vital_crit_minutes} onChange={(v) => set("vital_crit_minutes", v)} testid="vital-crit" />
        </div>
      </Section>

      {/* Datto */}
      <Section icon={Cloud} color="#10B981" title="Datto RMM"
        desc="Allerta quando un server perde la connessione al cloud o il sync si ferma.">
        <div className="flex items-center gap-3 mb-1">
          <Switch checked={!!cfg.datto_enabled} onCheckedChange={(v) => set("datto_enabled", v)} data-testid="datto-enabled-switch" />
          <span className="text-xs text-[var(--text-primary)]">Watchdog Datto attivo</span>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <NumField label="Server offline (ore)" hint="Alert ALTO se un server Datto è offline oltre N ore." value={cfg.datto_server_offline_hours} onChange={(v) => set("datto_server_offline_hours", v)} testid="datto-warn-h" />
          <NumField label="Critico (ore)" hint="Escalation a CRITICO oltre N ore." value={cfg.datto_server_crit_hours} onChange={(v) => set("datto_server_crit_hours", v)} testid="datto-crit-h" />
          <NumField label="Sync fermo (minuti)" hint="Alert se il sync Datto non si aggiorna da N minuti." value={cfg.datto_sync_stale_minutes} onChange={(v) => set("datto_sync_stale_minutes", v)} testid="datto-sync-stale" />
        </div>
      </Section>

      {/* Fusione multi-fonte & affidabilità sorgenti */}
      <Section icon={ShieldCheck} color="#22D3EE" title="Fusione multi-fonte & affidabilità"
        desc="Incrocia TUTTE le sorgenti (Ping · L2/ARP · SNMP · Datto · WAN esterno · iLO). Quando una sorgente diventa inaffidabile (es. internet giù), viene scartata per non generare falsi allarmi.">
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <NumField
            label="Blackout Datto (% offline)"
            hint="Se ≥ questa % di device Datto va offline insieme, il segnale Datto viene SCARTATO (probabile internet/portale giù, non device spenti)."
            value={cfg.datto_blackout_ratio != null ? Math.round(cfg.datto_blackout_ratio * 100) : ""}
            onChange={(v) => set("datto_blackout_ratio", v === "" ? "" : Number(v) / 100)}
            testid="datto-blackout-ratio" />
          <NumField
            label="Sito giù (% irraggiungibili)"
            hint="Se ≥ questa % dei device del sito è irraggiungibile, emette UN SOLO alert aggregato (sito isolato / assenza corrente) e sopprime i figli."
            value={cfg.site_down_ratio != null ? Math.round(cfg.site_down_ratio * 100) : ""}
            onChange={(v) => set("site_down_ratio", v === "" ? "" : Number(v) / 100)}
            testid="site-down-ratio" />
        </div>

        {coverage && coverage.length > 0 && (
          <div className="pt-2 border-t border-[var(--bg-border)]" data-testid="match-coverage-panel">
            <p className="text-[10px] uppercase tracking-wider text-[var(--text-muted)] mb-2">Copertura match Datto & stato sorgenti per cliente</p>
            <div className="space-y-1.5 max-h-72 overflow-auto pr-1">
              {coverage.filter(c => c.datto_total > 0 || c.connector_reliable === false).map((c) => (
                <div key={c.client_id} className="flex items-center justify-between gap-2 px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--bg-border)] text-[11px]"
                  data-testid={`coverage-row-${c.client_id}`}>
                  <div className="min-w-0 flex-1 truncate font-medium text-[var(--text-primary)]">{c.client_name}</div>
                  {c.datto_total > 0 && (
                    <div className="flex items-center gap-1.5" title="Device Datto agganciati / totali">
                      <span className={`font-mono font-bold ${c.match_rate === 100 ? "text-emerald-400" : c.match_rate >= 80 ? "text-amber-400" : "text-red-400"}`}>
                        {c.datto_matched}/{c.datto_total}
                      </span>
                      <span className="text-[var(--text-muted)]">match</span>
                      {c.datto_unmatched > 0 && <span className="text-red-400/80" title="Device Datto NON agganciati (ciechi)">· {c.datto_unmatched} ciechi</span>}
                      {c.low_confidence_matches > 0 && <span className="text-amber-400/80" title="Match a bassa confidenza (solo hostname/IP)">· {c.low_confidence_matches} deboli</span>}
                    </div>
                  )}
                  <div className="flex items-center gap-1">
                    <span className={`px-1.5 py-0.5 rounded text-[9px] font-semibold ${c.connector_reliable ? "bg-emerald-500/15 text-emerald-400" : "bg-red-500/15 text-red-400"}`} title="Connettore on-site">
                      {c.connector_reliable ? "conn OK" : "conn KO"}
                    </span>
                    <span className={`px-1.5 py-0.5 rounded text-[9px] font-semibold ${c.datto_reliable ? "bg-emerald-500/15 text-emerald-400" : "bg-slate-500/20 text-slate-400"}`} title={`Affidabilità Datto: ${c.datto_reason || ""}`}>
                      {c.datto_reliable ? "datto ✓" : `datto ✕ ${c.datto_reason === "sync_stale" ? "(sync)" : c.datto_reason === "no_datto" ? "" : c.datto_reason?.startsWith("mass") ? "(blackout)" : ""}`}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </Section>

      {/* Rilevamento & Provisioning */}
      <Section icon={Pulse} color="#8B5CF6" title="Rilevamento & Provisioning"
        desc="Gestione dei nuovi dispositivi scoperti in rete.">
        <div className="flex items-center gap-3 flex-wrap">
          <div className="flex items-center gap-2">
            <Switch checked={!!cfg.new_device_detection} onCheckedChange={(v) => set("new_device_detection", v)} data-testid="newdev-switch" />
            <span className="text-xs text-[var(--text-primary)]">Avvisa sui nuovi dispositivi da classificare</span>
          </div>
          <div className="w-40">
            <NumField label="Finestra (ore)" hint="Considera 'nuovi' i device scoperti entro N ore." value={cfg.new_device_window_hours} onChange={(v) => set("new_device_window_hours", v)} testid="newdev-window" />
          </div>
        </div>
        <div className="flex items-center gap-2 pt-1 border-t border-[var(--bg-border)]">
          <Switch checked={!!cfg.auto_promote_infra} onCheckedChange={(v) => set("auto_promote_infra", v)} data-testid="autopromote-switch" />
          <div>
            <span className="text-xs text-[var(--text-primary)]">Auto-promuovi infrastruttura a Vitale ⭐</span>
            <p className="text-[9px] text-[var(--text-muted)]">Ogni nuovo firewall/switch/server/NAS/UPS scoperto viene agganciato automaticamente come Vitale.</p>
          </div>
        </div>
      </Section>

      {/* Channels */}
      <Section icon={Broadcast} color="#6366F1" title="Canali di notifica" desc="Come vuoi ricevere gli avvisi.">
        <div className="flex items-center gap-3 flex-wrap">
          {[
            { id: "push", label: "Push browser" },
            { id: "telegram", label: "Telegram" },
          ].map((ch) => (
            <button key={ch.id} onClick={() => toggleChannel(ch.id)}
              className={`px-3 h-8 rounded-lg border text-xs font-medium transition-colors ${channels.includes(ch.id) ? "bg-indigo-500/15 border-indigo-500/50 text-indigo-300" : "border-[var(--bg-border)] text-[var(--text-muted)]"}`}
              data-testid={`channel-${ch.id}`}>
              {channels.includes(ch.id) ? "✓ " : ""}{ch.label}
            </button>
          ))}
          <div className="flex items-center gap-2 ml-2">
            <Switch checked={!!cfg.auto_recovery} onCheckedChange={(v) => set("auto_recovery", v)} data-testid="auto-recovery-switch" />
            <span className="text-xs text-[var(--text-primary)]">Avviso "tornato ONLINE"</span>
          </div>
        </div>
      </Section>

      {/* Telegram config */}
      {channels.includes("telegram") && (
        <Section icon={PaperPlaneTilt} color="#22B8EB" title="Configurazione Telegram"
          desc="Crea un bot con @BotFather, incolla il token, poi rileva la chat.">
          <div className="flex items-center gap-2 mb-2">
            {cfg.telegram_bot_token_set
              ? <span className="text-[10px] px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 flex items-center gap-1"><CheckCircle size={11} weight="bold" /> Token configurato</span>
              : <span className="text-[10px] px-2 py-0.5 rounded bg-amber-500/15 text-amber-300 flex items-center gap-1"><Warning size={11} weight="bold" /> Token mancante</span>}
            <Switch checked={!!cfg.telegram_enabled} onCheckedChange={(v) => set("telegram_enabled", v)} data-testid="telegram-enabled-switch" />
            <span className="text-[10px] text-[var(--text-muted)]">Abilitato</span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Bot Token</Label>
              <Input type="password" value={tgToken} onChange={(e) => setTgToken(e.target.value)}
                placeholder={cfg.telegram_bot_token_set ? "•••••• (lascia vuoto per non cambiare)" : "123456:ABC-DEF…"}
                className="h-9 text-sm font-mono bg-[var(--bg-panel)] border-[var(--bg-border)] mt-1" data-testid="tg-token" />
            </div>
            <div>
              <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Chat ID</Label>
              <Input value={cfg.telegram_chat_id || ""} onChange={(e) => set("telegram_chat_id", e.target.value)}
                placeholder="-1001234567890" className="h-9 text-sm font-mono bg-[var(--bg-panel)] border-[var(--bg-border)] mt-1" data-testid="tg-chat" />
            </div>
          </div>
          <div>
            <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Invia su Telegram</Label>
            <select
              value={cfg.telegram_min_severity || "critical"}
              onChange={(e) => set("telegram_min_severity", e.target.value)}
              className="h-9 w-full sm:w-64 text-sm bg-[var(--bg-panel)] border border-[var(--bg-border)] rounded-md px-2 mt-1 text-[var(--text-primary)]"
              data-testid="tg-min-severity"
            >
              <option value="critical">Solo CRITICI (consigliato — meno rumore)</option>
              <option value="high">Alti e Critici (più notifiche)</option>
            </select>
            <p className="text-[9px] text-[var(--text-muted)] mt-1">
              Con "Solo critici" ricevi solo gli eventi gravi (es. server/sito down, blackout, C2, ransomware KEV) ed eviti decine di messaggi non urgenti.
            </p>
          </div>
          <div className="rounded-md border border-[var(--bg-border)] p-3 space-y-2">
            <div className="flex items-center gap-2">
              <Switch checked={!!cfg.telegram_quiet_enabled} onCheckedChange={(v) => set("telegram_quiet_enabled", v)} data-testid="tg-quiet-switch" />
              <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Orari silenziosi (quiet hours)</Label>
            </div>
            <div className="flex items-center gap-3">
              <div className="flex items-center gap-1">
                <span className="text-[10px] text-[var(--text-muted)]">Dalle</span>
                <Input type="time" value={cfg.telegram_quiet_start || "22:00"} onChange={(e) => set("telegram_quiet_start", e.target.value)}
                  className="h-8 w-28 text-sm bg-[var(--bg-panel)] border-[var(--bg-border)]" data-testid="tg-quiet-start" disabled={!cfg.telegram_quiet_enabled} />
              </div>
              <div className="flex items-center gap-1">
                <span className="text-[10px] text-[var(--text-muted)]">alle</span>
                <Input type="time" value={cfg.telegram_quiet_end || "07:00"} onChange={(e) => set("telegram_quiet_end", e.target.value)}
                  className="h-8 w-28 text-sm bg-[var(--bg-panel)] border-[var(--bg-border)]" data-testid="tg-quiet-end" disabled={!cfg.telegram_quiet_enabled} />
              </div>
            </div>
            <p className="text-[9px] text-[var(--text-muted)]">
              Durante questa fascia gli alert NON di down (es. C2, KEV, anomalie) vengono accorpati in un unico riepilogo inviato al termine. I veri down (server/sito/blackout) restano istantanei.
            </p>
          </div>
          <div className="rounded-md border border-[var(--bg-border)] p-3 space-y-2">
            <div className="flex items-center gap-2">
              <Switch checked={cfg.morning_digest_enabled !== false} onCheckedChange={(v) => set("morning_digest_enabled", v)} data-testid="morning-digest-switch" />
              <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Digest mattutino "Cosa è DOWN"</Label>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-[10px] text-[var(--text-muted)]">Invia ogni giorno alle</span>
              <Input type="time" value={cfg.morning_digest_time || "07:00"} onChange={(e) => set("morning_digest_time", e.target.value)}
                className="h-8 w-28 text-sm bg-[var(--bg-panel)] border-[var(--bg-border)]" data-testid="morning-digest-time" disabled={cfg.morning_digest_enabled === false} />
              <span className="text-[10px] text-[var(--text-muted)]">(ora italiana)</span>
            </div>
            <p className="text-[9px] text-[var(--text-muted)]">
              Un unico messaggio con SOLO ciò che è DOWN (vitali spenti, siti/WAN giù, guasti operatori), l'orario da quando è giù e la lista dei "Rientrati nella notte".
            </p>
          </div>
          <div className="rounded-md border border-orange-500/30 p-3 space-y-2" data-testid="tg-antiflood-box">
            <div className="flex items-center gap-2">
              <Switch checked={cfg.telegram_batch_enabled !== false} onCheckedChange={(v) => set("telegram_batch_enabled", v)} data-testid="tg-batch-switch" />
              <Label className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Anti-intasamento: raggruppa gli alert per cliente</Label>
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-[10px] text-[var(--text-muted)]">Un messaggio per cliente ogni</span>
              <Input type="number" min="1" max="60" value={cfg.telegram_batch_minutes ?? 5} onChange={(e) => set("telegram_batch_minutes", Number(e.target.value))}
                className="h-8 w-20 text-sm bg-[var(--bg-panel)] border-[var(--bg-border)]" data-testid="tg-batch-minutes" disabled={cfg.telegram_batch_enabled === false} />
              <span className="text-[10px] text-[var(--text-muted)]">min · cancella dalla chat i messaggi degli alert rientrati dopo</span>
              <Input type="number" min="0" max="2880" value={cfg.telegram_autodelete_resolved_minutes ?? 10} onChange={(e) => set("telegram_autodelete_resolved_minutes", Number(e.target.value))}
                className="h-8 w-20 text-sm bg-[var(--bg-panel)] border-[var(--bg-border)]" data-testid="tg-autodelete-minutes" />
              <span className="text-[10px] text-[var(--text-muted)]">min (0 = mai)</span>
            </div>
            <p className="text-[9px] text-[var(--text-muted)]">
              I guasti hardware istantanei (PSU, ventole, dischi) partono subito. Un alert che rientra prima dell'invio non genera nessun messaggio. Il bot può cancellare solo messaggi più recenti di 48h.
            </p>
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <Button variant="outline" size="sm" onClick={detectChats} disabled={busy === "detect"} className="h-8 gap-1 text-xs" data-testid="detect-chats-btn">
              <ArrowsClockwise size={12} /> {busy === "detect" ? "Rilevo…" : "Rileva chat"}
            </Button>
            <Button variant="outline" size="sm" onClick={testTelegram} disabled={busy === "test"} className="h-8 gap-1 text-xs border-cyan-500/30 text-cyan-300" data-testid="tg-test-btn">
              <PaperPlaneTilt size={12} weight="bold" /> {busy === "test" ? "Invio…" : "Invia test"}
            </Button>
            <span className="text-[9px] text-[var(--text-muted)]">Suggerimento: salva il token prima di rilevare la chat.</span>
          </div>
          {detected && detected.length > 0 && (
            <div className="space-y-1 pt-1">
              {detected.map((c) => (
                <button key={c.chat_id} onClick={() => set("telegram_chat_id", c.chat_id)}
                  className="w-full text-left flex items-center justify-between px-2 py-1.5 rounded border border-[var(--bg-border)] hover:border-cyan-500/40 text-xs" data-testid={`chat-opt-${c.chat_id}`}>
                  <span className="text-[var(--text-primary)]">{c.title} <span className="text-[9px] text-[var(--text-muted)]">({c.type})</span></span>
                  <span className="font-mono text-[10px] text-cyan-300">{c.chat_id}</span>
                </button>
              ))}
            </div>
          )}
        </Section>
      )}

      {/* Come funziona la correlazione */}
      <Section icon={ShieldCheck} color="#10B981" title="Correlazione multi-sorgente (anti falsi-positivi)"
        desc="Argus incrocia più segnali prima di allertare: ping, Datto, evidenza L2 (switch/ARP), WAN e iLO.">
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[10px]">
          {[
            ["Ping FAIL + Datto OFFLINE + iLO Off", "SERVER SPENTO · 100%", "#EF4444"],
            ["Ping FAIL + Datto OFFLINE + iLO On", "OS BLOCCATO · 92%", "#EF4444"],
            ["Ping FAIL + Datto OFFLINE (no L2)", "SERVER DOWN · 95%", "#EF4444"],
            ["Ping OK + Datto OFFLINE", "AGENT DATTO KO (server su) · 85%", "#3B82F6"],
            ["Ping FAIL + Datto ONLINE", "Monitoraggio cieco · 50%", "#F59E0B"],
            ["Firewall down + sito giù", "SITO ISOLATO (1 alert) · 97%", "#EF4444"],
            ["Firewall su + Internet giù", "LINEA ISP DOWN · 95%", "#EF4444"],
            ["Switch down + figli giù", "SWITCH DOWN (figli soppressi) · 95%", "#EF4444"],
          ].map(([cond, verdict, col]) => (
            <div key={cond} className="flex items-center justify-between gap-2 px-2 py-1.5 rounded border border-[var(--bg-border)]">
              <span className="text-[var(--text-muted)] font-mono">{cond}</span>
              <span className="font-semibold shrink-0" style={{ color: col }}>{verdict}</span>
            </div>
          ))}
        </div>
        <p className="text-[9px] text-[var(--text-muted)]">Ogni alert riporta il ragionamento e la % di confidenza. La correlazione è sempre attiva quando il motore è acceso.</p>
        <div className="flex items-center gap-2 flex-wrap pt-1">
          <Button variant="outline" size="sm" onClick={resolveSwitchLinks} disabled={busy === "switch"}
            className="h-8 gap-1 text-xs border-emerald-500/30 text-emerald-300" data-testid="resolve-switch-btn">
            <ArrowsClockwise size={12} /> {busy === "switch" ? "Ricalcolo…" : "Ricalcola link switch (FDB)"}
          </Button>
          <span className="text-[9px] text-[var(--text-muted)]">Popola switch_ip dai dati SNMP FDB → abilita la soppressione switch-level (auto ogni 10 min).</span>
        </div>
      </Section>

      <Section icon={ChartLineUp} color="#22D3EE" title="Regole su metrica"
        desc="Esempio: perdita pacchetti > 5% per 15 minuti → alert alto. Si applicano a tutti i clienti, a un cliente o a un singolo dispositivo; l'alert si chiude da solo quando la metrica rientra.">
        <AlertRulesPanel />
      </Section>

      <Section icon={TreeStructure} color="#F59E0B" title="Dipendenze padre → figli (anti alert-storm)"
        desc="Se il padre va giù arriva UN solo alert con l'elenco dei figli impattati; gli alert dei figli vengono soppressi. Quando il padre torna, restano solo i figli ancora giù. Si somma all'inibizione automatica switch/sito.">
        <AlertDependenciesPanel />
      </Section>

      <div className="flex items-center gap-2 text-[10px] text-[var(--text-muted)] px-1">
        <ShieldCheck size={12} className="text-emerald-400" />
        I dispositivi vitali non possono essere silenziati: generano sempre alert. Le soglie possono essere sovrascritte per singolo cliente.
      </div>
    </div>
  );
}
