import { useState, useEffect, useRef, useCallback, useMemo } from "react";
import axios from "axios";
import "./TvDashboard.css";
import "@/components/tv/TvBoard.css";
import { TvTopBar, TvNumbers, TvBoard, issueRows, isInfoAlert, isDense, usePages } from "@/components/tv/TvBoard";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
// Soglie da Impostazioni › Schermi TV (arrivano con /tv/dashboard)
const TV_CFG = { refresh_sec: 5, popup_sec: 30, stale_banner_sec: 30 };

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
      const fresh = prev.filter(p => Date.now() - p.ts < TV_CFG.popup_sec * 1000);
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
      (c.vital_nodata || []).forEach(v => vitalKeys.add(`${c.id}:${v.ip}:nd`));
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
      (c.vital_nodata || []).forEach(v => {
        if (!has(p.vitalKeys, `${c.id}:${v.ip}:nd`)) { pushPopup("warn", c.name, `VITALE SENZA DATI — ${v.name || v.ip}`); any = true; }
      });
      (c.alerts || []).filter(a => !isInfoAlert(a)).forEach(a => {
        if (!has(p.alertKeys, a.id)) { pushPopup(a.severity === "critical" ? "crit" : "warn", c.name, `${a.title || "Allarme"}${a.device_name ? " — " + a.device_name : ""}`); any = true; }
      });
    });
    (data.isp_outages || []).forEach(o => {
      if (!has(p.ispKeys, o.id)) { pushPopup("crit", (o.clients || []).slice(0, 3).join(", ") || "Più clienti", `GUASTO OPERATORE — ${o.title}`); any = true; }
    });
    (data.security_incidents || []).forEach(s => {
      if (!has(p.secKeys, s.id)) { pushPopup("crit", s.client_name, `SICUREZZA — ${s.title}`); any = true; }
    });
    if (any && soundOn) { beep(880, 0.28, 3, "sawtooth"); setTimeout(() => beep(620, 0.28, 3, "square"), 200); }
    prevRef.current = { vitalKeys, bkKeys, wanKeys, sondaKeys, alertKeys, ispKeys, secKeys, newDevKeys, primed: true };
  }, [soundOn, beep, pushPopup]);
  useEffect(() => {
    if (popups.length === 0) return;
    const t = setInterval(() => setPopups(prev => prev.filter(p => Date.now() - p.ts < TV_CFG.popup_sec * 1000)), 1000);
    return () => clearInterval(t);
  }, [popups.length]);
  const testAlarm = useCallback(() => {
    pushPopup("off", "TEST · Cliente Demo", "VITALE DOWN — SRV-DC01");
    if (soundOn) { beep(880, 0.28, 3, "sawtooth"); setTimeout(() => beep(620, 0.28, 3, "square"), 200); }
  }, [pushPopup, soundOn, beep]);
  return { soundOn, init, check, popups, dismiss, testAlarm };
}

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

  const [refreshSec, setRefreshSec] = useState(TV_CFG.refresh_sec);
  useEffect(() => {
    load();
    const a = setInterval(load, refreshSec * 1000);
    const b = setInterval(() => setClock(new Date()), 1000);
    return () => { clearInterval(a); clearInterval(b); };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshSec]);
  useEffect(() => { if (data) check(data); }, [data, check]);
  const load = () => axios.get(`${API}/tv/dashboard`, { headers: tvKey ? { "X-TV-Key": tvKey } : {} })
    .then(r => {
      setAuthError(false);
      if (r.data?.tv_settings) { Object.assign(TV_CFG, r.data.tv_settings); setRefreshSec(TV_CFG.refresh_sec); }
      // P1.22: "aggiornato" solo se il backend ha prodotto dati NUOVI (non la cache di un calcolo fallito)
      if (r.data?.timestamp !== lastFreshRef.current.ts) lastFreshRef.current = { ts: r.data?.timestamp, at: Date.now() };
      setData(r.data);
    })
    .catch(e => { if (e.response?.status === 401) setAuthError(true); });

  const { problems, okList, barLevel, infoTicker } = useMemo(() => {
    const all = (data?.clients || []).map(c => ({ ...c, _p: issueRows(c) }));
    const problems = all.filter(c => c._p.rows.length).sort((a, b) => b._p.score - a._p.score || a.name.localeCompare(b.name));
    const okList = all.filter(c => !c._p.rows.length).sort((a, b) => a.name.localeCompare(b.name));
    const barLevel = problems.some(c => c._p.lvl === "crit") ? "crit" : problems.length ? "warn" : "ok";
    const infoTicker = [
      ...all.flatMap(c => c._p.info.map(a => `${c.name} · ${a.title}${a.device_name ? " · " + a.device_name : ""}`)),
      ...(data?.new_devices || []).map(d => `${d.client_name} · NUOVO DISPOSITIVO ${d.vendor} (${d.mac})`),
    ];
    return { problems, okList, barLevel, infoTicker };
  }, [data]);
  const { page, pageNo, pageCount } = usePages(problems);

  if (authError) return (
    <div className="tv-boot" data-testid="tv-auth-error">
      <p style={{ fontSize: "clamp(24px, 3vw, 56px)", color: "#ef4444", fontWeight: 800 }}>SCHERMO TV NON AUTORIZZATO</p>
      <p style={{ fontSize: "clamp(14px, 1.4vw, 28px)" }}>Chiave mancante o revocata: apri l'indirizzo con la chiave generata in Impostazioni → Schermi TV.</p>
    </div>
  );
  const staleSec = lastFreshRef.current.at ? Math.floor((clock.getTime() - lastFreshRef.current.at) / 1000) : 0;
  const staleBanner = data && staleSec > TV_CFG.stale_banner_sec ? (
    <div data-testid="tv-stale-banner" style={{ position: "fixed", inset: 0, zIndex: 9999, background: "rgba(127,29,29,0.92)",
      display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", color: "#fff", textAlign: "center" }}>
      <div style={{ fontSize: "clamp(32px, 6vw, 120px)", fontWeight: 900 }}>DATI NON AGGIORNATI</div>
      <div style={{ fontSize: "clamp(20px, 3vw, 60px)", fontWeight: 700 }}>
        da {staleSec < 120 ? `${staleSec} s` : `${Math.floor(staleSec / 60)} min`} — ultimo aggiornamento {new Date(lastFreshRef.current.at).toLocaleTimeString("it-IT")}
      </div>
      <div style={{ fontSize: "clamp(14px, 1.5vw, 30px)", opacity: 0.85 }}>Il server ARGUS non risponde: lo stato mostrato potrebbe non essere reale.</div>
    </div>
  ) : null;
  if (!data) return <div className="tv-boot" onClick={init}><div className="tv-boot-spin" /><p>CONNESSIONE AD ARGUS…</p></div>;

  return (
    <div className="tvx" data-testid="tv-dashboard" onClick={!soundOn ? init : undefined}>
      {staleBanner}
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

      <div className={`tvb-wrap${isDense(problems.length) ? " dense" : ""}`} data-testid="tv-board">
        <TvTopBar level={barLevel} lastUpdate={lastFreshRef.current.at} clock={clock} soundOn={soundOn} onSound={init} onTest={testAlarm} pageNo={pageNo} pageCount={pageCount} />
        {!soundOn && (
          <button className="tvb-audio-off" onClick={(e) => { e.stopPropagation(); init(); }} data-testid="tv-audio-off-banner">
            AUDIO DISATTIVATO — tocca per attivare
          </button>
        )}
        {((data.isp_outages || []).length > 0 || (data.security_incidents || []).length > 0) && (
          <div className="tvb-ticker" style={{ color: "#fca5a5", fontWeight: 800 }} data-testid="tv-isp-banner">
            <div className="tvb-ticker-track">
              {(data.isp_outages || []).map(o => <span key={o.id} className="tvb-ticker-item" data-testid="tv-isp-banner-row">GUASTO OPERATORE · {o.title}{(o.clients || []).length ? ` · ${(o.clients || []).join(", ")}` : ""}</span>)}
              {(data.security_incidents || []).map(x => <span key={x.id} className="tvb-ticker-item" data-testid="tv-sec-banner-row">SICUREZZA · {x.title} · {x.client_name}</span>)}
            </div>
          </div>
        )}
        <TvNumbers g={data.global_stats || {}} />
        <TvBoard problems={problems} page={page} okClients={okList} total={(data.clients || []).length} info={infoTicker} />
      </div>
    </div>
  );
}
