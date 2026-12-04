import { useEffect, useMemo, useState } from "react";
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
  const add = (lvl, icon, text, when, short) => rows.push({ lvl, icon, text, when, short });
  (c.vital_down || []).forEach(v => add("crit", "down", `GIÙ · ${cleanName(v.name, v.ip)}`, since(v.down_since)));
  (c.wan_targets || []).filter(w => w.status === "offline").forEach(w => add("crit", "wan", `SEDE OFFLINE · ${w.label || w.public_ip || "WAN"}`, "", `SEDE GIÙ · ${w.label || w.public_ip || "WAN"}`));
  const alerts = (c.alerts || []).filter(a => !isInfoAlert(a));
  alerts.filter(a => a.severity === "critical").forEach(a => add("crit", "alert", `${a.title}${a.device_name ? " · " + cleanName(a.device_name, a.device_ip) : ""}`, since(a.time_ago)));
  (c.vital_nodata || []).forEach(v => add("nodata", "nodata", `SENZA DATI · ${cleanName(v.name, v.ip)}`, since(v.since)));
  (c.wan_targets || []).filter(w => w.status === "degraded").forEach(w => add("warn", "wan", `WAN DEGRADATA · ${w.label || ""}`, ""));
  const bk = c.backup || {};
  if (bk.failed) add("warn", "backup", `BACKUP KO · ${bk.failed} su ${bk.total}`, "");
  if (bk.missing) add("warn", "backup", `BACKUP MANCANTI · ${bk.missing}`, "");
  if (c.connector_online === false) add("nodata", "sonda", "SONDA OFFLINE", "");
  alerts.filter(a => a.severity === "high").forEach(a => add("warn", "alert", `${a.title}${a.device_name ? " · " + cleanName(a.device_name, a.device_ip) : ""}`, since(a.time_ago)));
  rows.sort((a, b) => RANK[b.lvl] - RANK[a.lvl]);
  const lvl = rows.length ? rows[0].lvl : "ok";
  const score = rows.reduce((s, r) => s + (r.lvl === "crit" ? 100 : r.lvl === "nodata" ? 30 : 10), 0);
  const info = (c.alerts || []).filter(isInfoAlert);
  return { rows, lvl, score, info };
}

const BAR = { crit: ["GUASTO", "tvb-bar-crit"], warn: ["ATTENZIONE", "tvb-bar-warn"], ok: ["TUTTO OK", "tvb-bar-ok"] };

export function TvTopBar({ level, lastUpdate, clock, soundOn, onSound, onTest, pageNo, pageCount }) {
  const [word, cls] = BAR[level];
  return (
    <header className={`tvb-bar ${cls}`} data-testid="tv-status-bar">
      <span className="tvb-bar-word" data-testid="tv-status-word">{word}</span>
      {pageCount > 1 && <span className="tvb-bar-page" data-testid="tv-page-indicator">Pagina {pageNo} di {pageCount}</span>}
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

export function TvProblemCard({ c, maxRows = 4, compact = false }) {
  const { rows, lvl } = c._p;
  const shown = rows.slice(0, maxRows);
  const more = rows.length - shown.length;
  const foot = compact ? [rows[0]?.when, more > 0 ? `+${more} altri` : ""].filter(Boolean).join(" · ") : (more > 0 ? `+${more} altri` : "");
  return (
    <div className={`tvb-card ${lvl}`} data-testid="tv-client-card">
      <div className="tvb-card-name" data-testid="tv-client-name">{c.name}</div>
      <div className="tvb-rows">
        {shown.map((r, k) => (
          <div key={k} className={`tvb-row ${r.lvl}`} data-testid={`tv-row-${r.lvl}`}>
            <span className="tvb-row-ico">{(() => { const I = ICONS[r.icon]; return <I weight="fill" />; })()}</span>
            <span className="tvb-row-txt">{compact && r.short ? r.short : r.text}</span>
            {!compact && r.when && <span className="tvb-row-when">{r.when}</span>}
          </div>
        ))}
      </div>
      {foot && <div className="tvb-more" data-testid="tv-card-more">{foot}</div>}
    </div>
  );
}

/* Regola P1.23 per molti clienti: colonne/righe in base a quanti clienti hanno problemi */
const PAGE_SIZE = 24; // 6 colonne x 4 file di card compatte
export const layoutFor = (n) => (n <= 6 ? { cols: 3, rows: 4, dense: false, s: 1.15 }
  : n <= 12 ? { cols: 4, rows: 3, dense: false, s: 0.88 }
  : { cols: 6, rows: 1, dense: true, s: 0.85 });
export const isDense = (n) => layoutFor(n).dense;

/* Pagine: i ROSSI sempre in prima pagina; se da soli superano una pagina, la prima e' solo rossi */
export function paginate(problems) {
  if (problems.length <= PAGE_SIZE) return [problems];
  const reds = problems.filter(c => c._p.lvl === "crit");
  const rest = problems.filter(c => c._p.lvl !== "crit");
  const pages = [];
  if (reds.length >= PAGE_SIZE) {
    pages.push(reds.slice(0, PAGE_SIZE));
    const tail = [...reds.slice(PAGE_SIZE), ...rest];
    for (let k = 0; k < tail.length; k += PAGE_SIZE) pages.push(tail.slice(k, k + PAGE_SIZE));
  } else {
    const first = [...reds, ...rest.slice(0, PAGE_SIZE - reds.length)];
    pages.push(first);
    const tail = rest.slice(PAGE_SIZE - reds.length);
    for (let k = 0; k < tail.length; k += PAGE_SIZE) pages.push(tail.slice(k, k + PAGE_SIZE));
  }
  return pages;
}

export function usePages(problems) {
  const pages = useMemo(() => paginate(problems), [problems]);
  const [idx, setIdx] = useState(0);
  useEffect(() => {
    if (pages.length <= 1) { setIdx(0); return undefined; }
    const t = setInterval(() => setIdx(i => (i + 1) % pages.length), 15000);
    return () => clearInterval(t);
  }, [pages.length]);
  const cur = Math.min(idx, pages.length - 1);
  return { page: pages[cur] || [], pageNo: cur + 1, pageCount: pages.length };
}

const OK_CHIPS_MAX = 20;

export function TvBoard({ problems, page, okClients, total, info }) {
  const L = layoutFor(problems.length);
  return (
    <>
      <section className="tvb-problems" data-testid="tv-problems">
        {problems.length === 0 ? (
          <div className="tvb-allok" data-testid="tv-all-ok">✓ NESSUN PROBLEMA IN CORSO</div>
        ) : (
          <div className={`tvb-grid${L.dense ? " compact" : ""}`} data-testid="tv-client-grid"
            style={{ gridTemplateColumns: `repeat(${L.cols}, minmax(0, 1fr))`, "--s": L.s,
                     gridTemplateRows: L.dense ? `repeat(${Math.ceil((problems.length > PAGE_SIZE ? PAGE_SIZE : page.length) / L.cols)}, minmax(0, 1fr))` : undefined }}>
            {page.map(c => <TvProblemCard key={c.id} c={c} maxRows={L.rows} compact={L.dense} />)}
          </div>
        )}
      </section>
      <section className="tvb-okstrip" data-testid="tv-ok-list">
        <span className="tvb-ok-lbl" data-testid="tv-ok-count">AZIENDE OK {okClients.length}/{total}</span>
        {okClients.length <= OK_CHIPS_MAX && okClients.map(c => <span key={c.id} className="tvb-okchip" data-testid="tv-roster-item">{c.name}</span>)}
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
