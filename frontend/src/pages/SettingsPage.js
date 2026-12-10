import { useState, useEffect } from "react";
import axios from "axios";
import { API, useAuth } from "@/App";
import { useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { Gear, ShieldCheck, Bell, Key, BellRinging, BellSlash, Moon, Ghost, Trash, ArrowClockwise, Tag, DeviceMobile } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Input } from "@/components/ui/input";
import { usePwa } from "@/components/PwaProvider";

export default function SettingsPage() {
  const { user } = useAuth();
  const navigate = useNavigate();
  const pwa = usePwa();
  const [pushStatus, setPushStatus] = useState({ configured: false, active_subscriptions: 0 });
  const [pushBusy, setPushBusy] = useState(false);
  const [prefs, setPrefs] = useState({
    quiet_hours_enabled: false,
    quiet_start: "22:00",
    quiet_end: "07:00",
    quiet_timezone: "Europe/Rome",
    quiet_exclude_critical: true,
  });
  const [prefsBusy, setPrefsBusy] = useState(false);

  useEffect(() => {
    axios.get(`${API}/push/status`).then(r => setPushStatus(r.data)).catch(() => {});
    axios.get(`${API}/push/preferences`).then(r => setPrefs(p => ({ ...p, ...r.data }))).catch(() => {});
  }, []);

  const refreshPush = async () => {
    try {
      const r = await axios.get(`${API}/push/status`);
      setPushStatus(r.data);
    } catch {}
  };

  const enablePush = async () => {
    setPushBusy(true);
    try {
      if (!pwa) { toast.error("PWA non inizializzata"); return; }
      const perm = await pwa.requestNotificationPermission();
      if (perm !== "granted") {
        toast.error("Permesso notifiche negato dal browser");
        return;
      }
      const sub = await pwa.subscribeToPush();
      if (sub) {
        toast.success("Notifiche push attivate");
        await refreshPush();
      } else {
        toast.error("Impossibile attivare le notifiche push");
      }
    } finally {
      setPushBusy(false);
    }
  };

  const disablePush = async () => {
    setPushBusy(true);
    try {
      const ok = await pwa.unsubscribeFromPush();
      if (ok) {
        toast.success("Notifiche push disattivate");
        await refreshPush();
      } else {
        toast.error("Errore durante la disattivazione");
      }
    } finally {
      setPushBusy(false);
    }
  };

  const testPush = async () => {
    setPushBusy(true);
    try {
      const res = await pwa.sendTestPush();
      if (res?.success && (res.sent ?? 0) > 0) {
        toast.success(`Notifica di test inviata (${res.sent})`);
      } else if (res?.reason === "vapid_not_configured") {
        toast.error("Web Push non configurato lato server");
      } else {
        toast.error("Nessuna sottoscrizione attiva - attiva prima le notifiche");
      }
    } finally {
      setPushBusy(false);
    }
  };

  const savePrefs = async (next) => {
    setPrefsBusy(true);
    try {
      const body = next || prefs;
      const r = await axios.put(`${API}/push/preferences`, body);
      if (r.data?.success) {
        setPrefs(body);
        toast.success("Preferenze salvate");
      } else {
        toast.error("Errore nel salvataggio");
      }
    } catch (e) {
      toast.error(e.response?.data?.detail || "Errore nel salvataggio");
    } finally {
      setPrefsBusy(false);
    }
  };

  const pushEnabled = pushStatus.active_subscriptions > 0 && pwa?.notificationPermission === "granted";

  return (
    <div className="p-4 md:p-5 animate-fade-in" data-testid="settings-page">
      <div className="mb-5">
        <h1 className="font-heading text-xl font-bold text-[var(--text-primary)] tracking-tight">Impostazioni</h1>
        <p className="text-[var(--text-muted)] text-xs mt-0.5">Profilo, sicurezza e notifiche</p>
      </div>

      <div className="space-y-4 max-w-lg">
        <div className="noc-panel p-5">
          <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
            <Gear size={13} /> Profilo
          </h3>
          <div className="space-y-2">
            <SettingRow label="Nome" value={user?.name} />
            <SettingRow label="Email" value={user?.email} mono />
            <SettingRow label="Ruolo" value={user?.role?.toUpperCase()} />
          </div>
        </div>

        <div className="noc-panel p-5">
          <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
            <ShieldCheck size={13} /> Sicurezza
          </h3>
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Autenticazione 2FA</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  {user?.two_factor_enabled ? "Attiva - La verifica TOTP è abilitata" : "Non attiva - Si consiglia di abilitarla"}
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/2fa")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-2fa-btn">
                {user?.two_factor_enabled ? "Gestisci" : "Attiva"}
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium flex items-center gap-1.5">
                  <DeviceMobile size={13} className="text-teal-400" /> Accesso Mobile (QR)
                </p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Aggancia il tuo telefono con un QR e monitora tutte le aziende in tempo reale, senza reinserire la password.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/mobile-access")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-mobile-access-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">IP Pubblici Autorizzati</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Limita l'accesso al Center solo da IP/range autorizzati (military-grade allowlist).
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/ip-allowlist")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-ip-allowlist-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Alert Engine proattivo</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Avvisi automatici (Push + Telegram) per dispositivi vitali offline e disconnessioni Datto RMM, con escalation e auto-recovery.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/alert-engine")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-alert-engine-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Schermi TV</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Chiavi di accesso per la dashboard TV (/tv): una per schermo, revocabili.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/tv-keys")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-tv-keys-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Stato AI</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Provider e modello attivi, chiamate, token ed errori delle ultime 24h, prova di connessione.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/ai-status")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="open-ai-status-btn">
                Apri
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Stato sistema</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Backup, controllo esterno, verifiche e conservazione dati. La configurazione dei backup è in Impostazioni › Backup.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/system-status")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="open-system-status-btn">
                Apri
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Telegram</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Canali per gravità, pulsanti "Prendo io"/"Silenzia", tecnici associati, ore silenziose, riepilogo mattutino e anteprime.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/telegram")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="open-telegram-settings-btn">
                Apri
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Hornetsecurity 365 Backup</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Monitoraggio backup Microsoft 365 (Mailbox, OneDrive, SharePoint, Teams) per tutti i tenant.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/hornetsecurity")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-hornetsecurity-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Datto RMM API</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Sync dispositivi Datto RMM (nome, MAC, IP, OS) e match automatico con switch ports — zero "Dispositivo sconosciuto".
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/datto")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-datto-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Zyxel Nebula (NCC OpenAPI)</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Monitoraggio cloud dei firewall USG FLEX serie H, switch e AP Zyxel: stato, firmware e metriche live (CPU/memoria/sessioni) via Nebula Control Center.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/zyxel")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-zyxel-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">TP-Link Omada (Open API)</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Gateway, switch (porte/PoE → memoria porte) e access point dei siti Omada: stato, modello, IP e client collegati via Open API in sola lettura.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/omada")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-omada-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Diagnosi Percorso (traceroute / MTR)</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Esegui traceroute/MTR da un agent-sonda (es. nella tua sede) verso l'IP pubblico di un cliente: loss% e latenza per hop, per localizzare guasti carrier vs ultimo miglio.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/tools/path-trace")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-path-trace-btn">
                Apri
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Fingerbank Device Identification</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  API key Fingerbank.org per identificare modelli precisi (HP LaserJet M404, Polycom VVX 411…) dei device sconosciuti via DHCP fingerprint. Cifrata AES-256-GCM. Free tier 250 query/giorno.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/fingerbank")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-fingerbank-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Correlazione Outage ISP (IODA / RIPEstat / Cloudflare Radar)</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Stabilisce se un disservizio è un guasto DIFFUSO dell'operatore o ISOLATO alla sede. Alimenta "⚖️ Diagnosi colpa" (WAN) e gli alert Telegram proattivi. Verifica stato fonti e token Cloudflare.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/outage-sources")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-outage-sources-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Cifratura &amp; Master Key</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  AES-256-GCM, salt random per deployment, 600k iter PBKDF2. Migrazione legacy + rotazione master key.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/encryption")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-encryption-btn">
                Gestisci
              </Button>
            </div>
            <div className="flex items-center justify-between pt-3 border-t border-[var(--bg-border)]">
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Audit &amp; Security Events</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Login falliti, IP bloccati per brute-force, eventi critici, top IP — visibilita` real-time.
                </p>
              </div>
              <Button size="sm" variant="outline"
                onClick={() => navigate("/settings/audit")}
                className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                data-testid="manage-audit-btn">
                Apri
              </Button>
            </div>
          </div>
        </div>

        <div className="noc-panel p-5" data-testid="push-notifications-card">
          <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
            <Bell size={13} /> Notifiche Push
          </h3>
          {!pushStatus.configured ? (
            <p className="text-[var(--text-muted)] text-xs">
              Web Push non configurato. Contatta l'amministratore.
            </p>
          ) : (
            <div className="space-y-3">
              <div className="flex items-start justify-between gap-3">
                <div className="flex-1">
                  <p className="text-[var(--text-primary)] text-xs font-medium flex items-center gap-1.5">
                    {pushEnabled ? <BellRinging size={13} className="text-emerald-400" /> : <BellSlash size={13} className="text-[var(--text-muted)]" />}
                    {pushEnabled ? "Attive su questo dispositivo" : "Non attive"}
                  </p>
                  <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                    Ricevi alert (critical/high) sul browser e PWA anche se l'app è chiusa.
                  </p>
                  <p className="text-[var(--text-muted)] text-[10px] mt-1">
                    Dispositivi sottoscritti: <span className="font-mono text-[var(--text-primary)]">{pushStatus.active_subscriptions}</span>
                  </p>
                </div>
                {pushEnabled ? (
                  <Button size="sm" variant="outline" disabled={pushBusy}
                    onClick={disablePush}
                    className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                    data-testid="disable-push-btn">
                    Disattiva
                  </Button>
                ) : (
                  <Button size="sm" disabled={pushBusy}
                    onClick={enablePush}
                    className="rounded-md text-xs h-7 bg-indigo-600 hover:bg-indigo-700 text-white"
                    data-testid="enable-push-btn">
                    Attiva
                  </Button>
                )}
              </div>
              {pushEnabled && (
                <div className="pt-2 border-t border-[var(--bg-border)]">
                  <Button size="sm" variant="outline" disabled={pushBusy}
                    onClick={testPush}
                    className="rounded-md text-xs h-7 border-[var(--bg-border)] hover:bg-[var(--bg-hover)] gap-1.5"
                    data-testid="test-push-btn">
                    <Bell size={12} /> Invia notifica di test
                  </Button>
                </div>
              )}
            </div>
          )}
        </div>

        <div className="noc-panel p-5" data-testid="quiet-hours-card">
          <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
            <Moon size={13} /> Notte silenziosa (Quiet Hours)
          </h3>
          <p className="text-[var(--text-muted)] text-[10px] mb-3">
            Durante la finestra impostata non riceverai notifiche push (utile per evitare sveglie notturne). I CRITICAL possono bypassare la quiet window.
          </p>
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <Label htmlFor="qh-enabled" className="text-[var(--text-primary)] text-xs font-medium">Attiva Quiet Hours</Label>
              <Switch
                id="qh-enabled"
                checked={prefs.quiet_hours_enabled}
                disabled={prefsBusy}
                onCheckedChange={(v) => savePrefs({ ...prefs, quiet_hours_enabled: v })}
                data-testid="quiet-hours-toggle"
              />
            </div>
            <div className={`grid grid-cols-2 gap-3 ${prefs.quiet_hours_enabled ? "" : "opacity-50 pointer-events-none"}`}>
              <div className="space-y-1.5">
                <Label className="text-[var(--text-muted)] text-[10px] uppercase tracking-widest">Dalle</Label>
                <Input type="time" value={prefs.quiet_start}
                  onChange={(e) => setPrefs(p => ({ ...p, quiet_start: e.target.value }))}
                  onBlur={() => savePrefs()}
                  className="bg-[var(--bg-card)] border-[var(--bg-border)] text-[var(--text-primary)] rounded-md text-xs h-8"
                  data-testid="quiet-start-input" />
              </div>
              <div className="space-y-1.5">
                <Label className="text-[var(--text-muted)] text-[10px] uppercase tracking-widest">Alle</Label>
                <Input type="time" value={prefs.quiet_end}
                  onChange={(e) => setPrefs(p => ({ ...p, quiet_end: e.target.value }))}
                  onBlur={() => savePrefs()}
                  className="bg-[var(--bg-card)] border-[var(--bg-border)] text-[var(--text-primary)] rounded-md text-xs h-8"
                  data-testid="quiet-end-input" />
              </div>
            </div>
            <div className={`flex items-center justify-between ${prefs.quiet_hours_enabled ? "" : "opacity-50 pointer-events-none"}`}>
              <div>
                <p className="text-[var(--text-primary)] text-xs font-medium">Bypass per CRITICAL</p>
                <p className="text-[var(--text-muted)] text-[10px] mt-0.5">
                  Ricevi comunque gli alert critici durante la notte silenziosa
                </p>
              </div>
              <Switch
                checked={prefs.quiet_exclude_critical}
                disabled={prefsBusy}
                onCheckedChange={(v) => savePrefs({ ...prefs, quiet_exclude_critical: v })}
                data-testid="quiet-exclude-critical-toggle"
              />
            </div>
            <p className="text-[var(--text-muted)] text-[9px] pt-1 border-t border-[var(--bg-border)]">
              Fuso orario: <span className="font-mono">{prefs.quiet_timezone}</span>
            </p>
          </div>
        </div>

        <div className="noc-panel p-5">
          <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
            <Key size={13} /> API Keys
          </h3>
          <p className="text-[var(--text-muted)] text-xs">
            Usa le API keys dei clienti per inviare trap SNMP e syslog al sistema.
          </p>
        </div>

        {user?.role === "admin" && <GhostAgentsPanel />}
        {user?.role === "admin" && <AgentLatestVersionPanel />}
      </div>
    </div>
  );
}

function SettingRow({ label, value, mono }) {
  return (
    <div className="flex items-center justify-between py-2 border-b border-[var(--bg-border)] last:border-0">
      <span className="text-[var(--text-muted)] text-xs">{label}</span>
      <span className={`text-[var(--text-primary)] text-xs ${mono ? "font-mono" : ""}`}>{value}</span>
    </div>
  );
}

/**
 * GhostAgentsPanel — admin-only.
 *
 * Mostra i record `managed_agents` "ghost" (mai connessi o stale > 7gg).
 * Storicamente l'agent generava un UUID nuovo ad ogni restart prima del
 * fix v4.4.0 → si arrivava a 14 record orfani per singolo cliente.
 *
 * Usa POST /api/agents/cleanup con `cleanup_all_stale: true`.
 */
function GhostAgentsPanel() {
  const [staleDays, setStaleDays] = useState(7);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [cleaning, setCleaning] = useState(false);

  const fetchStale = async (days = staleDays) => {
    setLoading(true);
    try {
      const r = await axios.get(`${API}/agents/stale`, { params: { stale_days: days } });
      setData(r.data);
    } catch (err) {
      toast.error(err.response?.data?.detail || "Errore caricamento ghost agents");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { fetchStale(staleDays); /* eslint-disable-next-line */ }, []);

  const cleanupAll = async () => {
    if (!data?.stale_count) return;
    if (!confirm(`Cancellare definitivamente ${data.stale_count} ghost agents (più vecchi di ${staleDays} giorni)?\n\nNB: gli agent attualmente connessi non vengono toccati.`)) return;
    setCleaning(true);
    try {
      const r = await axios.post(`${API}/agents/cleanup`, {
        cleanup_all_stale: true,
        stale_days: staleDays,
      });
      toast.success(`${r.data.deleted_count} ghost agents rimossi`);
      await fetchStale(staleDays);
    } catch (err) {
      toast.error(err.response?.data?.detail || "Errore cleanup");
    } finally {
      setCleaning(false);
    }
  };

  const deleteOne = async (agent_id, hostname) => {
    if (!confirm(`Cancellare ghost agent "${hostname || agent_id}"?`)) return;
    try {
      const r = await axios.post(`${API}/agents/cleanup`, { agent_ids: [agent_id] });
      toast.success(`Rimosso (${r.data.deleted_count})`);
      await fetchStale(staleDays);
    } catch (err) {
      toast.error(err.response?.data?.detail || "Errore");
    }
  };

  return (
    <div className="noc-panel p-5" data-testid="ghost-agents-panel">
      <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
        <Ghost size={13} /> Pulizia Ghost Agents
      </h3>
      <p className="text-[var(--text-muted)] text-xs mb-3">
        Record orfani in <code className="font-mono text-indigo-400">managed_agents</code> generati da
        vecchie versioni del Connector che cambiavano UUID ad ogni restart.
        Gli agent attualmente connessi non vengono mai toccati.
      </p>

      <div className="flex items-center gap-2 mb-3">
        <Label className="text-xs text-[var(--text-muted)]">Soglia giorni:</Label>
        <Input
          type="number"
          min={1}
          max={365}
          value={staleDays}
          onChange={(e) => setStaleDays(parseInt(e.target.value || "7", 10))}
          className="w-20 h-7 text-xs"
          data-testid="ghost-days-input"
        />
        <Button size="sm" variant="outline" onClick={() => fetchStale(staleDays)}
          disabled={loading} className="h-7 text-[10px]"
          data-testid="ghost-refresh-btn">
          <ArrowClockwise size={12} className={`mr-1 ${loading ? "animate-spin" : ""}`} />
          Aggiorna
        </Button>
        <div className="flex-1" />
        <Button size="sm" onClick={cleanupAll}
          disabled={cleaning || !data?.stale_count}
          className="h-7 text-[10px] bg-red-600/90 hover:bg-red-600 text-white"
          data-testid="ghost-cleanup-all-btn">
          <Trash size={12} className="mr-1" />
          Pulisci tutti ({data?.stale_count || 0})
        </Button>
      </div>

      {loading ? (
        <p className="text-[var(--text-muted)] text-xs">Caricamento…</p>
      ) : data?.stale_count === 0 ? (
        <p className="text-[var(--ok)] text-xs">✓ Nessun ghost agent. DB pulito.</p>
      ) : (
        <div className="max-h-72 overflow-y-auto border border-[var(--bg-border)] rounded">
          <table className="w-full text-[10px]">
            <thead className="bg-[var(--bg-card)] text-[var(--text-muted)] uppercase tracking-wider">
              <tr>
                <th className="text-left p-1.5">Hostname</th>
                <th className="text-left p-1.5">Client</th>
                <th className="text-left p-1.5">Versione</th>
                <th className="text-right p-1.5">Età (gg)</th>
                <th className="p-1.5"></th>
              </tr>
            </thead>
            <tbody>
              {(data?.agents || []).map((a) => (
                <tr key={a.agent_id} className="border-t border-[var(--bg-border)]"
                  data-testid={`ghost-row-${a.agent_id}`}>
                  <td className="p-1.5 font-mono text-[var(--text-primary)]">
                    {a.hostname || <span className="text-[var(--text-muted)]">—</span>}
                  </td>
                  <td className="p-1.5 font-mono text-[var(--text-muted)]" title={a.client_id}>
                    {(a.client_id || "").slice(0, 8)}
                  </td>
                  <td className="p-1.5 text-[var(--text-muted)] font-mono">{a.agent_version || "—"}</td>
                  <td className="p-1.5 text-right text-amber-400">{a.age_days ?? "—"}</td>
                  <td className="p-1.5 text-right">
                    <button onClick={() => deleteOne(a.agent_id, a.hostname)}
                      className="text-red-400 hover:text-red-300"
                      data-testid={`ghost-del-${a.agent_id}`}
                      title="Cancella questo record">
                      <Trash size={11} />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/**
 * AgentLatestVersionPanel — admin override versione latest Agent.
 *
 * Quando il backend non riesce a leggere la latest release da GitHub
 * (rate-limit unauth = 60/h IP), gli aggiornamenti remoti falliscono
 * con timeout. Questo pannello permette di:
 *   1) Vedere lo stato corrente di risoluzione (DB / env / GitHub)
 *   2) Forzare una versione manualmente (es. "v4.11.0")
 *   3) Cancellare l'override e tornare alla risoluzione automatica
 */
function AgentLatestVersionPanel() {
  const [status, setStatus] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [draftVersion, setDraftVersion] = useState("");

  const fetchStatus = async () => {
    setLoading(true);
    try {
      const r = await axios.get(`${API}/admin/agent-latest-override`);
      setStatus(r.data);
      setDraftVersion(r.data.db_override || r.data.env_override || (r.data.resolved !== "latest" ? r.data.resolved : ""));
    } catch (err) {
      toast.error(err.response?.data?.detail || "Errore caricamento stato override");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { fetchStatus(); }, []);

  const save = async () => {
    setSaving(true);
    try {
      const r = await axios.post(`${API}/admin/agent-latest-override`, { version: draftVersion });
      toast.success(`Override salvato: ${r.data.resolved}`);
      await fetchStatus();
    } catch (err) {
      toast.error(err.response?.data?.detail || "Errore salvataggio");
    } finally {
      setSaving(false);
    }
  };

  const clear = async () => {
    if (!confirm("Cancellare l'override DB? Tornerà a risolvere via env/GitHub API.")) return;
    setSaving(true);
    try {
      await axios.post(`${API}/admin/agent-latest-override`, { version: "" });
      toast.success("Override rimosso");
      await fetchStatus();
    } catch (err) {
      toast.error(err.response?.data?.detail || "Errore");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="noc-panel p-5" data-testid="agent-latest-panel">
      <h3 className="text-[var(--text-muted)] text-[10px] font-medium uppercase tracking-widest mb-3 flex items-center gap-1.5">
        <Tag size={13} /> Versione Agent latest (override)
      </h3>
      <p className="text-[var(--text-muted)] text-xs mb-3">
        Forza la versione target degli aggiornamenti remoti quando il Center
        non riesce a leggere automaticamente l'ultima release da GitHub
        (rate-limit, repo privato, ecc.). L'effetto è immediato — non serve
        riavviare il backend.
      </p>

      {loading ? (
        <p className="text-[var(--text-muted)] text-xs">Caricamento…</p>
      ) : status && (
        <>
          <div className="grid grid-cols-2 gap-2 mb-3 text-[10px]">
            <StateRow label="Override DB" value={status.db_override || "—"}
              mono active={!!status.db_override} testId="state-db-override" />
            <StateRow label="Env AGENT_LATEST_VERSION" value={status.env_override || "—"}
              mono active={!!status.env_override} testId="state-env-override" />
            <StateRow label="AGENT_GITHUB_TOKEN" value={status.github_token_set ? "configurato" : "MANCANTE"}
              ok={status.github_token_set} testId="state-gh-token" />
            <StateRow label="Repository" value={status.repo} mono testId="state-repo" />
          </div>

          <div className={`p-2.5 rounded mb-3 border text-[11px] ${
            status.is_unresolved
              ? "bg-red-500/10 border-red-500/30 text-red-300"
              : "bg-emerald-500/10 border-emerald-500/30 text-emerald-300"
          }`} data-testid="resolved-banner">
            <span className="font-semibold">Versione risolta attualmente:</span>{" "}
            <span className="font-mono font-bold">{status.resolved}</span>
            {status.is_unresolved && (
              <span className="block text-[10px] mt-1">
                ⚠ Impossibile risolvere — gli update remoti falliranno. Imposta un override sotto.
              </span>
            )}
          </div>

          <div className="flex items-center gap-2">
            <Input
              type="text"
              value={draftVersion}
              onChange={(e) => setDraftVersion(e.target.value)}
              placeholder="v4.11.0"
              className="flex-1 h-8 text-xs font-mono"
              data-testid="version-input"
            />
            <Button size="sm" onClick={save} disabled={saving || !draftVersion}
              className="h-8 text-[11px]"
              data-testid="version-save-btn">
              <Tag size={11} className="mr-1" />
              {saving ? "..." : "Forza versione"}
            </Button>
            {status.db_override && (
              <Button size="sm" variant="outline" onClick={clear} disabled={saving}
                className="h-8 text-[11px]"
                data-testid="version-clear-btn">
                <Trash size={11} className="mr-1" />
                Rimuovi
              </Button>
            )}
            <Button size="sm" variant="outline" onClick={fetchStatus} disabled={loading}
              className="h-8 w-8 p-0"
              data-testid="version-refresh-btn">
              <ArrowClockwise size={12} className={loading ? "animate-spin" : ""} />
            </Button>
          </div>

          {status.db_override_updated_at && (
            <p className="text-[9px] text-[var(--text-muted)] mt-2">
              Ultimo update: {new Date(status.db_override_updated_at).toLocaleString()} · da {status.db_override_updated_by}
            </p>
          )}
        </>
      )}
    </div>
  );
}

function StateRow({ label, value, mono, ok, active, testId }) {
  return (
    <div className="flex items-center justify-between bg-[var(--bg-card)] p-2 rounded border border-[var(--bg-border)]" data-testid={testId}>
      <span className="text-[var(--text-muted)]">{label}</span>
      <span className={`${mono ? "font-mono" : ""} ${
        ok === true ? "text-emerald-400" : ok === false ? "text-red-400" : active ? "text-amber-400" : "text-[var(--text-primary)]"
      } truncate ml-2 max-w-[60%] text-right`}>{value}</span>
    </div>
  );
}

