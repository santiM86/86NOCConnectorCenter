import { useState, useEffect, useRef, useCallback, useMemo } from "react";
import axios from "axios";
import "./TvDashboard.css";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
const REFRESH_INTERVAL = 5000;
const POPUP_TTL_MS = 30000;

/* ---------- Audio alarm + popup criticals ---------- */
function useAlarmSystem() {
  const audioCtxRef = useRef(null);
  const prevRef = useRef({ vitalKeys: new Set(), bkKeys: new Set(), primed: false });
  const [soundOn, setSoundOn] = useState(false);
  const [popups, setPopups] = useState([]);
  const init = useCallback(() => {
    if (!audioCtxRef.current) audioCtxRef.current = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtxRef.current.state === "suspended") audioCtxRef.current.resume();
    setSoundOn(true);
  }, []);
  const beep = useCallback((f, d, n = 1, t = "square") => {
    const ctx = audioCtxRef.current; if (!ctx || ctx.state === "suspended") return;
    const now = ctx.currentTime;
    for (let i = 0; i < n; i++) {
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.type = t; o.frequency.value = f;
      g.gain.setValueAtTime(0.16, now + i * (d + 0.12));
      g.gain.exponentialRampToValueAtTime(0.001, now + i * (d + 0.12) + d);
      o.connect(g); g.connect(ctx.destination);
      o.start(now + i * (d + 0.12)); o.stop(now + i * (d + 0.12) + d);
    }
  }, []);
  const pushPopup = useCallback((kind, client, title) => {
    setPopups(prev => {
      const fresh = prev.filter(p => Date.now() - p.ts < POPUP_TTL_MS);
      if (fresh.some(p => p.client === client && p.title === title)) return fresh;
      return [...fresh, { id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`, kind, client, title, ts: Date.now() }].slice(-3);
    });
  }, []);
  const dismiss = useCallback((id) => setPopups(prev => prev.filter(p => p.id !== id)), []);
  const check = useCallback((data) => {
    if (!data) return;
    const p = prevRef.current;
    const vitalKeys = new Set();
    const bkKeys = new Set();
    const wanKeys = new Set();
    const sondaKeys = new Set();
    const alertKeys = new Set();
    (data.clients || []).forEach(c => {
      (c.vital_down || []).forEach(v => vitalKeys.add(`${c.id}:${v.ip}`));
      if (c.backup && (c.backup.failed || 0) > 0) bkKeys.add(`${c.id}:bk`);
      if (c.backup && (c.backup.missing || 0) > 0) bkKeys.add(`${c.id}:bkmiss`);
      if (c.backup && (c.backup.warning || 0) > 0) bkKeys.add(`${c.id}:bkwarn`);
      (c.wan_targets || []).filter(w => w.status === "offline").forEach(w => wanKeys.add(`${c.id}:${w.public_ip}`));
      if (c.connector_online === false) sondaKeys.add(c.id);
      (c.alerts || []).forEach(a => alertKeys.add(a.id));
    });
    const ispKeys = new Set((data.isp_outages || []).map(o => o.id));
    const secKeys = new Set((data.security_incidents || []).map(s => s.id));
    const newDevKeys = new Set((data.new_devices || []).map(d => d.id));
    if (!p.primed) { prevRef.current = { vitalKeys, bkKeys, wanKeys, sondaKeys, alertKeys, ispKeys, secKeys, newDevKeys, primed: true }; return; }
    const has = (set, k) => (set || new Set()).has(k);
    let any = false;
    (data.clients || []).forEach(c => {
      (c.vital_down || []).forEach(v => {
        if (!has(p.vitalKeys, `${c.id}:${v.ip}`)) { pushPopup("off", c.name, `VITALE DOWN — ${v.name || v.ip}`); any = true; }
      });
      (c.wan_targets || []).filter(w => w.status === "offline").forEach(w => {
        if (!has(p.wanKeys, `${c.id}:${w.public_ip}`)) { pushPopup("off", c.name, `WAN OFFLINE — ${w.label || w.public_ip}`); any = true; }
      });
      if (c.backup && (c.backup.failed || 0) > 0 && !has(p.bkKeys, `${c.id}:bk`)) {
        pushPopup("crit", c.name, `BACKUP FALLITO — ${c.backup.failed} VM`); any = true;
      }
      if (c.backup && (c.backup.missing || 0) > 0 && !has(p.bkKeys, `${c.id}:bkmiss`)) {
        pushPopup("warn", c.name, `BACKUP MANCANTE — ${c.backup.missing} job`); any = true;
      }
      if (c.backup && (c.backup.warning || 0) > 0 && !has(p.bkKeys, `${c.id}:bkwarn`)) {
        pushPopup("warn", c.name, `BACKUP WARNING — ${c.backup.warning} job`); any = true;
      }
      if (c.connector_online === false && !has(p.sondaKeys, c.id)) {
        pushPopup("off", c.name, `SONDA OFFLINE — cliente non monitorato`); any = true;
      }
      (c.alerts || []).forEach(a => {
        if (!has(p.alertKeys, a.id)) { pushPopup(a.severity === "critical" ? "crit" : "warn", c.name, `${a.title || "Allarme"}${a.device_name ? " — " + a.device_name : ""}`); any = true; }
      });
    });
    (data.isp_outages || []).forEach(o => {
      if (!has(p.ispKeys, o.id)) { pushPopup("crit", (o.clients || []).slice(0, 3).join(", ") || "Più clienti", `GUASTO OPERATORE — ${o.title}`); any = true; }
    });
    (data.security_incidents || []).forEach(s => {
      if (!has(p.secKeys, s.id)) { pushPopup("crit", s.client_name, `SICUREZZA — ${s.title}`); any = true; }
    });
    (data.new_devices || []).forEach(d => {
      if (!has(p.newDevKeys, d.id)) { pushPopup("new", d.client_name, `NUOVO DISPOSITIVO — ${d.vendor} (${d.mac})`); any = true; }
    });
    if (any && soundOn) { beep(880, 0.28, 3, "sawtooth"); setTimeout(() => beep(620, 0.28, 3, "square"), 200); }
    prevRef.current = { vitalKeys, bkKeys, wanKeys, sondaKeys, alertKeys, ispKeys, secKeys, newDevKeys, primed: true };
  }, [soundOn, beep, pushPopup]);
  useEffect(() => {
    if (popups.length === 0) return;
    const t = setInterval(() => setPopups(prev => prev.filter(p => Date.now() - p.ts < POPUP_TTL_MS)), 1000);
    return () => clearInterval(t);
  }, [popups.length]);
  const testAlarm = useCallback(() => {
    pushPopup("off", "TEST · Cliente Demo", "VITALE DOWN — SRV-DC01");
    if (soundOn) { beep(880, 0.28, 3, "sawtooth"); setTimeout(() => beep(620, 0.28, 3, "square"), 200); }
  }, [pushPopup, soundOn, beep]);
  return { soundOn, init, check, popups, dismiss, testAlarm };
}

/* ---------- Client issue model (SOLO vitali / WAN / backup) ---------- */
function issues(c) {
  const vital = c.vital_down || [];
  const wan = c.wan_targets || [];
  const wanOffline = wan.filter(w => w.status === "offline");
  const wanDegraded = wan.filter(w => w.status === "degraded");
  const bk = c.backup || null;
  const bkFail = bk ? (bk.failed || 0) : 0;
  const bkMiss = bk ? (bk.missing || 0) : 0;
  const bkWarn = bk ? (bk.warning || 0) : 0;
  const alerts = c.alerts || [];
  const alertCrit = alerts.filter(a => a.severity === "critical");
  const alertHigh = alerts.filter(a => a.severity === "high");
  const alertExtra = c.alert_count_extra || alerts.length;
  // ROSSO (down) SOLO con dispositivi vitali offline; tutto il resto è giallo (warning).
  const crit = vital.length > 0;
  const warn = wanOffline.length > 0 || bkFail > 0 || alertCrit.length > 0
    || wanDegraded.length > 0 || bkMiss > 0 || bkWarn > 0 || alertHigh.length > 0;
  const has = crit || warn;
  const score = vital.length * 100 + wanOffline.length * 60 + alertCrit.length * 55
    + bkFail * 40 + bkMiss * 15 + alertHigh.length * 12 + wanDegraded.length * 10 + bkWarn * 5;
  return { vital, wan, wanOffline, wanDegraded, bk, bkFail, bkMiss, bkWarn,
    alerts, alertCrit, alertHigh, alertExtra, crit, warn, has, score };
}

const WAN_COLOR = { online: "#22c55e", filtered: "#eab308", degraded: "#eab308", offline: "#ef4444", unknown: "#6b7280" };
const WAN_LABEL = { online: "OK", filtered: "FILTRATA", degraded: "DEGRADATA", offline: "OFFLINE", unknown: "N/D" };

/* P0.5: chiave dello schermo TV da ?key= (salvata in localStorage e tolta dall'indirizzo) */
const TV_KEY_STORAGE = "argus_tv_key";
function readTvKey() {
  const params = new URLSearchParams(window.location.search);
  const k = params.get("key");
  if (k) {
    localStorage.setItem(TV_KEY_STORAGE, k);
    params.delete("key");
    const qs = params.toString();
    window.history.replaceState(null, "", window.location.pathname + (qs ? `?${qs}` : ""));
    return k;
  }
  return localStorage.getItem(TV_KEY_STORAGE);
}

export default function TvDashboardPage() {
  const tvKey = useMemo(readTvKey, []);
  const [authError, setAuthError] = useState(false);
  const [data, setData] = useState(null);
  const lastFreshRef = useRef({ ts: null, at: 0 });
  const [clock, setClock] = useState(new Date());
  const { soundOn, init, check, popups, dismiss, testAlarm } = useAlarmSystem();

  useEffect(() => {
    load();
    const a = setInterval(load, REFRESH_INTERVAL);
    const b = setInterval(() => setClock(new Date()), 1000);
    return () => { clearInterval(a); clearInterval(b); };
  }, []);
  useEffect(() => { if (data) check(data); }, [data, check]);
  const load = () => axios.get(`${API}/tv/dashboard`, { headers: tvKey ? { "X-TV-Key": tvKey } : {} })
    .then(r => {
      setAuthError(false);
      // P1.22: "aggiornato" solo se il backend ha prodotto dati NUOVI (non la cache di un calcolo fallito)
      if (r.data?.timestamp !== lastFreshRef.current.ts) lastFreshRef.current = { ts: r.data?.timestamp, at: Date.now() };
      setData(r.data);
    })
    .catch(e => { if (e.response?.status === 401) setAuthError(true); });

  const clients = useMemo(() => {
    if (!data?.clients) return [];
    return data.clients.map(c => ({ ...c, _i: issues(c) }))
      .filter(c => c._i.has)
      .sort((a, b) => b._i.score - a._i.score);
  }, [data]);

  const allClients = useMemo(() => {
    if (!data?.clients) return [];
    const rank = { crit: 0, ok: 1 };
    return data.clients.map(c => {
      const i = issues(c);
      const lvl = i.crit ? "crit" : "ok";  // SOLO verde/rosso: rosso = vitale down
      return { ...c, _i: i, _lvl: lvl };
    }).sort((a, b) => (rank[a._lvl] - rank[b._lvl]) || a.name.localeCompare(b.name));
  }, [data]);

  const okClients = useMemo(() => allClients.filter(c => !c._i.has), [allClients]);

  const totals = useMemo(() => {
    let vital = 0, wanOff = 0, bkFail = 0, bkMiss = 0;
    (data?.clients || []).forEach(c => {
      const i = issues(c);
      vital += i.vital.length; wanOff += i.wanOffline.length; bkFail += i.bkFail; bkMiss += i.bkMiss;
    });
    const alertsExtra = (data?.alert_feed || []).length;
    return { vital, wanOff, bkFail, bkMiss, alertsExtra, clientsIssue: clients.length };
  }, [data, clients.length]);

  const hasCrit = clients.some(c => c._i.crit);

  if (authError) return (
    <div className="tv-boot" data-testid="tv-auth-error">
      <p style={{ fontSize: "clamp(24px, 3vw, 56px)", color: "#ef4444", fontWeight: 800 }}>SCHERMO TV NON AUTORIZZATO</p>
      <p style={{ fontSize: "clamp(14px, 1.4vw, 28px)" }}>Chiave mancante o revocata: apri l'indirizzo con la chiave generata in Impostazioni → Schermi TV.</p>
    </div>
  );
  const staleSec = lastFreshRef.current.at ? Math.floor((clock.getTime() - lastFreshRef.current.at) / 1000) : 0;
  const staleBanner = data && staleSec > 30 ? (
    <div data-testid="tv-stale-banner" style={{ position: "fixed", inset: 0, zIndex: 9999, background: "rgba(127,29,29,0.92)",
      display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", color: "#fff", textAlign: "center" }}>
      <div style={{ fontSize: "clamp(32px, 6vw, 120px)", fontWeight: 900 }}>DATI NON AGGIORNATI</div>
      <div style={{ fontSize: "clamp(20px, 3vw, 60px)", fontWeight: 700 }}>
        da {staleSec < 120 ? `${staleSec} s` : `${Math.floor(staleSec / 60)} min`} — ultimo aggiornamento {new Date(lastFreshRef.current.at).toLocaleTimeString("it-IT")}
      </div>
      <div style={{ fontSize: "clamp(14px, 1.5vw, 30px)", opacity: 0.85 }}>Il server ARGUS non risponde: lo stato mostrato potrebbe non essere reale.</div>
    </div>
  ) : null;
  const lastUpdate = lastFreshRef.current.at ? (
    <div data-testid="tv-last-update" style={{ position: "fixed", right: 12, bottom: 8, zIndex: 50, fontSize: "clamp(11px, 0.8vw, 18px)", opacity: 0.7 }}>
      Aggiornato {new Date(lastFreshRef.current.at).toLocaleTimeString("it-IT")}
    </div>
  ) : null;
  if (!data) return <div className="tv-boot" onClick={init}><div className="tv-boot-spin" /><p>CONNESSIONE AD ARGUS…</p></div>;

  return (
    <div className="tvx" data-testid="tv-dashboard" onClick={!soundOn ? init : undefined}>
      {staleBanner}
      {lastUpdate}
      {/* Critical popups */}
      {popups.length > 0 && (
        <div className="tv-popups" data-testid="tv-critical-popups">
          {popups.map(pp => (
            <div key={pp.id} className={`tv-popup tv-popup-${pp.kind}`} data-testid="tv-critical-popup">
              <button className="tv-popup-x" onClick={(e) => { e.stopPropagation(); dismiss(pp.id); }} data-testid="tv-popup-dismiss" aria-label="Chiudi">×</button>
              <div className="tv-popup-badge">{
                pp.title.startsWith("WAN") ? "SEDE / WAN OFFLINE"
                : pp.title.startsWith("BACKUP MANCANTE") ? "BACKUP MANCANTE"
                : pp.title.startsWith("BACKUP WARNING") ? "BACKUP WARNING"
                : pp.title.startsWith("BACKUP") ? "BACKUP FALLITO"
                : pp.title.startsWith("SONDA") ? "SONDA OFFLINE"
                : pp.title.startsWith("GUASTO OPERATORE") ? "GUASTO OPERATORE (ISP)"
                : pp.title.startsWith("SICUREZZA") ? "INCIDENTE SICUREZZA"
                : pp.title.startsWith("VITALE DOWN") ? "DISPOSITIVO VITALE OFFLINE"
                : pp.kind === "crit" ? "ALLARME CRITICO"
                : pp.kind === "new" ? "NUOVO DISPOSITIVO"
                : pp.kind === "warn" ? "ALLARME"
                : "DISPOSITIVO VITALE OFFLINE"
              }</div>
              <div className="tv-popup-client" data-testid="tv-popup-client">{pp.client}</div>
              <div className="tv-popup-title" data-testid="tv-popup-title">{pp.title}</div>
            </div>
          ))}
        </div>
      )}

      {/* Header */}
      <header className="tvx-head">
        <div className="tvx-brand">
          <div className="tvx-logo">A</div>
          <div>
            <div className="tvx-title">ARGUS</div>
            <div className="tvx-sub">NOC · LIVE WALLBOARD</div>
          </div>
        </div>
        <div className="tvx-stats">
          <Stat n={totals.vital} label="VITALI DOWN" tone={totals.vital ? "crit" : "ok"} />
          <Stat n={totals.wanOff} label="WAN OFFLINE" tone={totals.wanOff ? "warn" : "ok"} />
          <Stat n={totals.bkFail} label="BACKUP FALLITI" tone={totals.bkFail ? "warn" : "ok"} />
          <Stat n={totals.bkMiss} label="BACKUP MANCANTI" tone={totals.bkMiss ? "warn" : "ok"} />
          <Stat n={totals.alertsExtra} label="ALTRI ALLARMI" tone={totals.alertsExtra ? "warn" : "ok"} />
          <Stat n={totals.clientsIssue} label="CLIENTI COINVOLTI" tone={totals.clientsIssue ? "warn" : "ok"} />
        </div>
        <div className="tvx-right">
          <span className={`tvx-live ${hasCrit ? "crit" : "ok"}`}>● {hasCrit ? "ATTENZIONE" : "REGOLARE"}</span>
          {data.vital_repoll && data.vital_repoll.count > 0 && data.vital_repoll.last && (
            <div className="tvx-repoll" data-testid="tv-vital-repoll" title={`Re-poll SNMP forzato ogni 2 min su ${data.vital_repoll.count} dispositivi vitali`}>
              <span className="tvx-repoll-dot" />
              <span className="tvx-repoll-lbl">RE-POLL VITALI</span>
              <span className="tvx-repoll-time">
                {new Date(data.vital_repoll.last).toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" })}
                <em> · {data.vital_repoll.time_ago}</em>
              </span>
            </div>
          )}
          <button className="tvx-btn" onClick={(e) => { e.stopPropagation(); init(); }} data-testid="tv-sound-toggle">{soundOn ? "♪ ON" : "♪ OFF"}</button>
          <button className="tvx-btn" onClick={(e) => { e.stopPropagation(); testAlarm(); }} data-testid="tv-test-alarm">TEST</button>
          <div className="tvx-clock">
            <div className="tvx-time">{clock.toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" })}</div>
            <div className="tvx-date">{clock.toLocaleDateString("it-IT", { weekday: "short", day: "2-digit", month: "short" }).toUpperCase()}</div>
          </div>
        </div>
      </header>

      {/* Banner PERSISTENTE outage operatore + sicurezza — ticker a scorrimento (eventi di oggi) */}
      {((data.isp_outages || []).length > 0 || (data.security_incidents || []).length > 0) && (
        <div className="tvx-isp-ticker" data-testid="tv-isp-banner">
          <div className="tvx-ticker-track">
            {[0, 1].map((dup) => (
              <div className="tvx-ticker-seq" key={dup} aria-hidden={dup === 1}>
                {(data.isp_outages || []).map((o) => (
                  <span
                    key={`${o.id}-${dup}`}
                    className="tvx-ticker-item"
                    data-testid={dup === 0 ? "tv-isp-banner-row" : undefined}
                  >
                    <span className="tvx-isp-dot" />
                    <span className="tvx-isp-tag">GUASTO OPERATORE</span>
                    <span className="tvx-isp-name">{o.title}</span>
                    {(o.clients || []).length > 0 && (
                      <span className="tvx-isp-clients">Clienti a rischio: {(o.clients || []).join(", ")}</span>
                    )}
                  </span>
                ))}
                {(data.security_incidents || []).map((s) => (
                  <span
                    key={`${s.id}-${dup}`}
                    className="tvx-ticker-item tvx-sec-row"
                    data-testid={dup === 0 ? "tv-sec-banner-row" : undefined}
                  >
                    <span className="tvx-isp-dot" />
                    <span className="tvx-isp-tag tvx-sec-tag">SICUREZZA</span>
                    <span className="tvx-isp-name">{s.title}</span>
                    <span className="tvx-isp-clients">{s.client_name}</span>
                  </span>
                ))}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Corpo: SINISTRA problemi in corso (solo dati attuali, ordinati per gravità) · DESTRA aziende OK */}
      <div className="tvx-body">
        {/* Striscia aziende OK: chip affiancati che vanno a capo → scala con il numero di clienti */}
        <section className="tvx-okstrip" data-testid="tv-ok-list">
          <div className="tvx-sec-title"><span>AZIENDE OK</span><span className="tvx-sec-count">{okClients.length}/{allClients.length}</span></div>
          <div className="tvx-okchips">
            {okClients.map(c => (
              <span key={c.id} className="tvx-okchip" data-testid="tv-roster-item" title={c.name}>
                <span className="dot" />{c.name}
              </span>
            ))}
            {okClients.length === 0 && <span className="tvx-muted">Nessuna</span>}
          </div>
        </section>

        <section className="tvx-problems" data-testid="tv-problems">
          <div className="tvx-sec-title">
            <span>PROBLEMI IN CORSO</span>
            <span className="tvx-sec-count">{clients.length} {clients.length === 1 ? "azienda" : "aziende"}</span>
          </div>
          {clients.length === 0 ? (
            <div className="tvx-empty" data-testid="tv-all-ok">
              <div className="tvx-empty-icon">✓</div>
              <div>TUTTO REGOLARE</div>
              <small>Nessun vitale offline, WAN attive, backup e allarmi sotto controllo</small>
            </div>
          ) : (
            <div className="tvx-grid" data-testid="tv-client-grid">
              {clients.map(c => <ProblemCard key={c.id} c={c} />)}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

/* Card compatta: SOLO cosa non va adesso (niente righe "tutto ok", niente storico) */
function ProblemCard({ c }) {
  const i = c._i;
  const wanBad = i.wan.filter(w => w.status === "offline" || w.status === "degraded");
  const shown = i.alerts.slice(0, 3);
  return (
    <div className={`tvx-card ${i.crit ? "crit" : "neutral"}`} data-testid="tv-client-card">
      <div className="tvx-card-head">
        <span className="tvx-card-name" data-testid="tv-client-name">{c.name}</span>
        <span className="tvx-card-tags">
          {i.crit && <span className="tvx-badge crit">{i.vital.length} VITAL{i.vital.length === 1 ? "E" : "I"} DOWN</span>}
          {!c.connector_online && <span className="tvx-badge nosonda">NO SONDA</span>}
        </span>
      </div>
      {i.vital.length > 0 && (
        <div className="tvx-list">
          {i.vital.slice(0, 5).map((v, k) => (
            <div key={k} className="tvx-item crit" data-testid="tv-vital-down">
              <span className="dot" /><b>{v.name || v.ip}</b>
              <span className="tvx-when">giù da {v.down_since || "?"}</span>
            </div>
          ))}
          {i.vital.length > 5 && <div className="tvx-more">+{i.vital.length - 5} altri vitali</div>}
        </div>
      )}
      {wanBad.length > 0 && (
        <div className="tvx-wan">
          {wanBad.map((w, k) => (
            <span key={k} className="tvx-wan-pill" data-testid="tv-wan-pill">
              <span className="dot" style={{ background: WAN_COLOR[w.status] }} />
              WAN {w.label || w.device_type || ""}
              <b style={{ color: WAN_COLOR[w.status] }}>{WAN_LABEL[w.status]}</b>
            </span>
          ))}
        </div>
      )}
      {(i.bkFail > 0 || i.bkMiss > 0 || i.bkWarn > 0) && (
        <div className="tvx-bk">
          <span className="tvx-bk-lbl">BACKUP {i.bk?.source === "vm" ? "VM" : "365"}</span>
          {i.bkFail > 0 && <span className="tvx-chip crit" data-testid="tv-backup-fail">{i.bkFail} FALLITI</span>}
          {i.bkMiss > 0 && <span className="tvx-chip warn">{i.bkMiss} MANCANTI</span>}
          {i.bkWarn > 0 && <span className="tvx-chip warn">{i.bkWarn} WARNING</span>}
          <span className="tvx-bk-tot">/ {i.bk?.total}</span>
        </div>
      )}
      {shown.length > 0 && (
        <div className="tvx-list">
          {shown.map((a, k) => (
            <div key={a.id || k} className={`tvx-item ${a.severity === "critical" ? "crit" : "warn"}`} data-testid="tv-alert-row">
              <span className="dot" /><b>{a.title}</b>
              {a.device_name && <span className="tvx-when">{a.device_name}</span>}
            </div>
          ))}
          {i.alertExtra > 3 && <div className="tvx-more">+{i.alertExtra - 3} altri allarmi</div>}
        </div>
      )}
    </div>
  );
}

function Stat({ n, label, tone }) {
  return (
    <div className={`tvx-stat ${tone}`}>
      <div className="tvx-stat-n">{n}</div>
      <div className="tvx-stat-l">{label}</div>
    </div>
  );
}
