import { useEffect, useState, useCallback } from "react";
import axios from "axios";
import { useNavigate } from "react-router-dom";
import { ArrowLeft, ArrowClockwise, Database } from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { SystemHealthBox } from "@/components/SystemHealthBox";
import { SystemChecksBox } from "@/components/SystemChecksBox";
import { useAuth } from "@/App";

const API = `${process.env.REACT_APP_BACKEND_URL}/api/admin/system`;
const fmt = (v) => (v ? new Date(v).toLocaleString("it-IT") : "—");
const size = (b) => (b == null ? "" : b > 1e9 ? `${(b / 1e9).toFixed(2)} GB` : `${(b / 1e6).toFixed(1)} MB`);

const Row = ({ label, children, tid }) => (
  <div className="flex justify-between gap-4 py-1.5 border-b border-[var(--bg-border)] text-xs">
    <span className="text-[var(--text-muted)]">{label}</span>
    <span className="text-[var(--text-primary)] text-right" data-testid={tid}>{children}</span>
  </div>
);

const RunLine = ({ r, i }) => (
  <div className="flex gap-3 text-[11px] py-1 border-b border-[var(--bg-border)]" data-testid={`backup-run-${i}`}>
    <span className="w-36 text-[var(--text-muted)]">{fmt(r.at)}</span>
    <span className="w-24">{r.kind === "restore_test" ? "prova ripristino" : "backup"}</span>
    <span className={r.ok ? (r.warning ? "text-orange-300" : "text-emerald-400") : "text-red-400"}>{r.ok ? (r.warning ? "con avviso" : "riuscito") : "fallito"}</span>
    <span className="text-[var(--text-secondary)] flex-1 truncate">{[r.file, size(r.size_bytes), r.duration_s != null ? `${r.duration_s} s` : "", r.error || r.warning || ""].filter(Boolean).join(" · ")}</span>
  </div>
);

export default function SystemStatusPage() {
  const navigate = useNavigate();
  const { user } = useAuth() || {};
  const [st, setSt] = useState(null);
  const load = useCallback(() => {
    axios.get(`${API}/backup`).then((r) => setSt(r.data)).catch(() => setSt({ error: true }));
  }, []);
  useEffect(() => { load(); }, [load]);
  if (!st) return <div className="p-6 text-xs text-[var(--text-muted)]">Caricamento…</div>;
  if (st.error) return <div className="p-6 text-xs text-red-400" data-testid="system-status-error">Impossibile leggere lo stato del sistema.</div>;
  const lo = st.last_ok;
  return (
    <div className="p-6 max-w-3xl space-y-4" data-testid="system-status-page">
      <button onClick={() => navigate("/settings")} className="flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text-primary)]" data-testid="system-status-back">
        <ArrowLeft size={12} /> Impostazioni
      </button>
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold text-[var(--text-primary)]">Stato sistema</h1>
        <Button size="sm" variant="outline" onClick={load} className="h-7 gap-1" data-testid="system-status-refresh"><ArrowClockwise size={12} /> Aggiorna</Button>
      </div>
      <SystemHealthBox />
      <div className="noc-panel p-4" data-testid="backup-panel">
        <div className="font-semibold text-xs text-[var(--text-primary)] mb-2 flex items-center gap-1"><Database size={13} /> Backup MongoDB</div>
        {st.stale && <div className="text-red-300 text-xs mb-2" data-testid="backup-stale">Nessun backup riuscito nelle ultime 26 ore: controllare Impostazioni › Backup.</div>}
        {!st.remote_configured && <div className="text-orange-300 text-xs mb-2" data-testid="backup-no-remote">Copia fuori dal server non configurata (Impostazioni › Backup): i backup sono solo sul server.</div>}
        <Row label="Ultimo backup riuscito" tid="backup-last-ok">{lo ? `${fmt(lo.at)} · ${size(lo.size_bytes)} · ${lo.duration_s} s (${st.last_ok_age_h} h fa)` : "mai"}</Row>
        <Row label="Copia esterna" tid="backup-remote">{st.remote || "non configurata"}{lo && lo.remote_ok === false ? " · ultima copia fallita" : ""}</Row>
        <Row label="Rotazione" tid="backup-rotation">{st.keep_daily} giornalieri + {st.keep_weekly} settimanali · {st.dir}</Row>
        <Row label="Ultima prova di ripristino" tid="backup-restore-test">{st.last_restore_test ? `${fmt(st.last_restore_test.at)} · ${st.last_restore_test.ok ? "riuscita" : "fallita"}` : "mai eseguita"}</Row>
        <Row label="Collezioni escluse" tid="backup-excluded"><span className="text-[10px] text-[var(--text-secondary)]">{(st.excluded || []).join(", ")}</span></Row>
        <div className="mt-3 text-[11px] text-[var(--text-muted)]">Ultimi esiti</div>
        {(st.runs || []).map((r, i) => <RunLine key={`${r.at}-${i}`} r={r} i={i} />)}
        {!st.runs?.length && <div className="text-[11px] text-[var(--text-muted)]" data-testid="backup-no-runs">Nessun backup registrato.</div>}
        <Button size="sm" variant="outline" className="h-7 mt-3" onClick={() => navigate("/settings/backup")} data-testid="open-backup-settings">Impostazioni backup</Button>
      </div>
      <SystemChecksBox isSuper={user?.role === "superadmin"} />
    </div>
  );
}
