import { WarningOctagon, Broadcast, Question, Database, Plug, Warning } from "@phosphor-icons/react";

const ICONS = { down: WarningOctagon, wan: Broadcast, nodata: Question, backup: Database, sonda: Plug, alert: Warning };

/* P1.23 — Wallboard TV leggibile a 3-4 m (55"): barra stato, 4 numeri, card problemi, striscia OK, ticker info */
const INFO_RE = /(mac_follow|ip_change|ip_update|new_interface|new_device|rogue_device|recovery|auto_promoted|port_device_change|wan_public_ip_change)/i;
const INFO_TITLE_RE = /(ip cambiato|nuovo dispositivo|ripristinat|online \()/i;
export const isInfoAlert = (a) => INFO_RE.test(a?.source_type || "") || INFO_TITLE_RE.test(a?.title || "");

const RANK = { crit: 3, nodata: 2, warn: 1, ok: 0 };
const since = (s) => (s ? `da ${String(s).replace(/ fa$/, "")}` : "");
export const cleanName = (name, ip) => (!name || /^hardware manufacturer\//i.test(name) ? (ip || name || "nodata") : name);

/* Righe problema di un cliente, ordinate per gravità */
export function issueRows(c) {
  const rows = [];
  const add = (lvl, icon, text, when) => rows.push({ lvl, icon, text, when });
  (c.vital_down || []).forEach(v => add("crit", "down", `${cleanName(v.name, v.ip)} GIÙ`, since(v.down_since)));
  (c.wan_targets || []).filter(w => w.status === "offline").forEach(w => add("crit", "wan", `SEDE OFFLINE · WAN ${w.label || w.public_ip || ""}`, ""));
  const alerts = (c.alerts || []).filter(a => !isInfoAlert(a));
  alerts.filter(a => a.severity === "critical").forEach(a => add("crit", "alert", `${a.title}${a.device_name ? " · " + cleanName(a.device_name, a.device_ip) : ""}`, since(a.time_ago)));
  (c.vital_nodata || []).forEach(v => add("nodata", "nodata", `${cleanName(v.name, v.ip)} SENZA DATI`, since(v.since)));
  (c.wan_targets || []).filter(w => w.status === "degraded").forEach(w => add("warn", "wan", `WAN ${w.label || ""} DEGRADATA`, ""));
  const bk = c.backup || {};
  if (bk.failed) add("warn", "backup", `BACKUP KO · ${bk.failed} su ${bk.total}`, "");
  if (bk.missing) add("warn", "backup", `BACKUP MANCANTI · ${bk.missing}`, "");
  if (c.connector_online === false) add("warn", "sonda", "SONDA OFFLINE · dati non aggiornati", "");
  alerts.filter(a => a.severity === "high").forEach(a => add("warn", "alert", `${a.title}${a.device_name ? " · " + cleanName(a.device_name, a.device_ip) : ""}`, since(a.time_ago)));
  rows.sort((a, b) => RANK[b.lvl] - RANK[a.lvl]);
  const lvl = rows.length ? rows[0].lvl : "ok";
  const score = rows.reduce((s, r) => s + (r.lvl === "crit" ? 100 : r.lvl === "nodata" ? 30 : 10), 0);
  const info = (c.alerts || []).filter(isInfoAlert);
  return { rows, lvl, score, info };
}

const BAR = { crit: ["GUASTO", "tvb-bar-crit"], warn: ["ATTENZIONE", "tvb-bar-warn"], ok: ["TUTTO OK", "tvb-bar-ok"] };

export function TvTopBar({ level, lastUpdate, clock, soundOn, onSound, onTest }) {
  const [word, cls] = BAR[level];
  return (
    <header className={`tvb-bar ${cls}`} data-testid="tv-status-bar">
      <span className="tvb-bar-word" data-testid="tv-status-word">{word}</span>
      <span className="tvb-bar-right">
        <span className="tvb-bar-upd" data-testid="tv-last-update">agg. {lastUpdate ? new Date(lastUpdate).toLocaleTimeString("it-IT") : "—"}</span>
        <button className="tvb-btn" onClick={(e) => { e.stopPropagation(); onSound(); }} data-testid="tv-sound-toggle">{soundOn ? "♪ ON" : "♪ OFF"}</button>
        <button className="tvb-btn" onClick={(e) => { e.stopPropagation(); onTest(); }} data-testid="tv-test-alarm">TEST</button>
        <span className="tvb-clock">{clock.toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" })}</span>
      </span>
    </header>
  );
}

export function TvNumbers({ g }) {
  const items = [
    ["VITALI GIÙ", g.vital_down || 0, "crit", "tv-num-vital-down"],
    ["SEDI OFFLINE", g.sites_offline || 0, "crit", "tv-num-sites-offline"],
    ["SENZA DATI", g.vital_nodata || 0, "nodata", "tv-num-nodata"],
    ["CLIENTI CON BACKUP KO", g.clients_backup_ko || 0, "warn", "tv-num-backup-ko"],
  ];
  return (
    <div className="tvb-nums">
      {items.map(([label, n, tone, tid]) => (
        <div key={label} className={`tvb-num ${n ? tone : "zero"}`} data-testid={tid}>
          <div className="tvb-num-n">{n}</div>
          <div className="tvb-num-l">{label}</div>
        </div>
      ))}
    </div>
  );
}

export function TvProblemCard({ c, maxRows = 4 }) {
  const { rows, lvl } = c._p;
  const shown = rows.slice(0, maxRows);
  return (
    <div className={`tvb-card ${lvl}`} data-testid="tv-client-card">
      <div className="tvb-card-name" data-testid="tv-client-name">{c.name}</div>
      <div className="tvb-rows">
        {shown.map((r, k) => (
          <div key={k} className={`tvb-row ${r.lvl}`} data-testid={`tv-row-${r.lvl}`}>
            <span className="tvb-row-ico">{(() => { const I = ICONS[r.icon]; return <I weight="fill" />; })()}</span>
            <span className="tvb-row-txt">{r.text}</span>
            {r.when && <span className="tvb-row-when">{r.when}</span>}
          </div>
        ))}
      </div>
      {rows.length > maxRows && <div className="tvb-more" data-testid="tv-card-more">+{rows.length - maxRows} altri</div>}
    </div>
  );
}

const scale = (n) => (n <= 2 ? 1.4 : n <= 4 ? 1.25 : n <= 8 ? 1.15 : n <= 12 ? 1.0 : 0.8);
const cols = (n) => (n <= 1 ? 1 : n <= 4 ? 2 : n <= 6 ? 3 : n <= 12 ? 4 : n <= 15 ? 5 : 6);
const rowsFor = (n) => (n <= 8 ? 4 : n <= 12 ? 3 : 2);
export const isDense = (n) => n > 12;

export function TvBoard({ problems, okClients, total, info }) {
  return (
    <>
      <section className="tvb-problems" data-testid="tv-problems">
        {problems.length === 0 ? (
          <div className="tvb-allok" data-testid="tv-all-ok">✓ NESSUN PROBLEMA IN CORSO</div>
        ) : (
          <div className="tvb-grid" data-testid="tv-client-grid"
            style={{ gridTemplateColumns: `repeat(${cols(problems.length)}, 1fr)`, "--s": scale(problems.length) }}>
            {problems.map(c => <TvProblemCard key={c.id} c={c} maxRows={rowsFor(problems.length)} />)}
          </div>
        )}
      </section>
      <section className="tvb-okstrip" data-testid="tv-ok-list">
        <span className="tvb-ok-lbl">OK {okClients.length}/{total}</span>
        {okClients.map(c => <span key={c.id} className="tvb-okchip" data-testid="tv-roster-item">{c.name}</span>)}
      </section>
      {info.length > 0 && (
        <div className="tvb-ticker" data-testid="tv-info-ticker">
          <div className="tvb-ticker-track">
            {info.map((t, k) => <span key={k} className="tvb-ticker-item">{t}</span>)}
          </div>
        </div>
      )}
    </>
  );
}
