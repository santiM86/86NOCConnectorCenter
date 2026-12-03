import { useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { Wrench, ArrowRight } from "@phosphor-icons/react";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
const CRV = { client_name: "CRV Service", client_id: "", mac: "D0:BF:9C:D5:AF:C0", primary_ip: "10.10.10.13", secondary_ip: "192.168.24.109", secondary_vlan: "1", secondary_mode: "dhcp" };

const Field = ({ k, form, setForm }) => (
  <label className="flex flex-col text-[10px] uppercase tracking-wider text-[var(--text-muted)] gap-1">
    {k.replace(/_/g, " ")}
    {k === "secondary_mode" ? (
      <select
        value={form[k] || ""}
        onChange={(e) => setForm({ ...form, [k]: e.target.value })}
        className="bg-black/30 border border-[var(--bg-border)] rounded px-2 py-1 text-xs text-white normal-case"
        data-testid="repair-input-secondary_mode"
      >
        <option value="dhcp">DHCP</option>
        <option value="static">Statico</option>
        <option value="">Non noto</option>
      </select>
    ) : (
      <input
        value={form[k] || ""}
        onChange={(e) => setForm({ ...form, [k]: e.target.value })}
        className="bg-black/30 border border-[var(--bg-border)] rounded px-2 py-1 text-xs text-white font-mono normal-case"
        data-testid={`repair-input-${k}`}
      />
    )}
  </label>
);

const PlanView = ({ plan }) => (
  <div className="mt-4 rounded-lg border border-amber-500/30 bg-amber-500/5 p-4 text-xs" data-testid="repair-plan">
    <div className="font-semibold text-amber-300 mb-2" data-testid="repair-plan-title">
      {plan.applied ? "Correzione APPLICATA" : "Dry-run: nessuna modifica eseguita"}
    </div>
    <div className="text-white mb-1">{plan.client} · {plan.device_name} · {plan.mac}</div>
    <div className="flex items-center gap-2 font-mono text-white mb-2" data-testid="repair-plan-ips">
      {plan.current_primary_ip} <ArrowRight size={12} /> {plan.new_primary_ip} (statico)
    </div>
    {plan.secondary_to_register && (
      <div className="text-[var(--text-secondary)] mb-2">Interfaccia aggiuntiva: {plan.secondary_to_register.ip} VLAN {plan.secondary_to_register.vlan} {plan.secondary_to_register.mode?.toUpperCase()}</div>
    )}
    {plan.conflict_other_device && <div className="text-red-400 mb-2">Conflitto: IP usato da {plan.conflict_other_device}</div>}
    <table className="w-full text-[11px]">
      <thead><tr className="text-[var(--text-muted)] text-left"><th>Dati</th><th>su IP errato</th><th>su IP corretto</th><th>azione</th></tr></thead>
      <tbody>
        {plan.rekey_plan.map((r) => (
          <tr key={r.collection} className="border-t border-white/5"><td className="font-mono">{r.collection}</td><td>{r.on_wrong_ip}</td><td>{r.on_correct_ip}</td><td>{r.action}</td></tr>
        ))}
      </tbody>
    </table>
    <div className="mt-2 text-[var(--text-secondary)]">Avvisi falsi da chiudere: {plan.false_alerts_to_close}</div>
  </div>
);

const MovesTable = ({ moves }) => (
  <table className="w-full text-[11px] mt-3" data-testid="auto-moves-table">
    <thead><tr className="text-left text-[var(--text-muted)]"><th>Cliente</th><th>Dispositivo</th><th>Da → A</th><th>Quando</th><th>Sospetto</th></tr></thead>
    <tbody>
      {moves.items.map((m, i) => (
        <tr key={`${m.device_id}-${m.at}`} className="border-t border-white/5" data-testid={`auto-move-row-${i}`}>
          <td>{m.client}</td>
          <td>{m.device_name} <span className="text-[var(--text-muted)]">{m.device_type}</span></td>
          <td className="font-mono">{m.from_ip} → {m.to_ip}</td>
          <td>{new Date(m.at).toLocaleString("it-IT")}</td>
          <td className={m.suspect ? "text-amber-300" : "text-[var(--text-muted)]"}>{m.suspect_flags.join(", ") || "—"}</td>
        </tr>
      ))}
    </tbody>
  </table>
);

export default function IpRepairPage() {
  const [form, setForm] = useState(CRV);
  const [plan, setPlan] = useState(null);
  const [moves, setMoves] = useState(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    axios.get(`${API}/admin/ip-repair/auto-moves`, { params: { days: 30 } }).then(({ data }) => setMoves(data)).catch(() => setMoves({ items: [], count: 0 }));
  }, []);

  const run = async (dry) => {
    if (!dry && !window.confirm("Applicare la correzione mostrata nel dry-run?")) return;
    setBusy(true);
    try {
      const payload = Object.fromEntries(Object.entries({ ...form, dry_run: dry }).filter(([, v]) => v !== ""));
      const { data } = await axios.post(`${API}/admin/ip-repair`, payload);
      setPlan(data);
      if (!dry) toast.success("Correzione applicata");
    } catch (e) {
      const d = e.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Dati non validi");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="p-6 max-w-5xl space-y-6" data-testid="ip-repair-page">
      <div className="flex items-center gap-2">
        <Wrench size={22} className="text-amber-300" />
        <h1 className="text-2xl font-semibold text-white">Riparazione IP spostati</h1>
      </div>
      <section className="rounded-xl border border-[var(--bg-border)] bg-[var(--bg-panel)] p-5">
        <h2 className="text-sm font-semibold text-white mb-3">Ripristina IP principale</h2>
        <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
          {Object.keys(CRV).map((k) => <Field key={k} k={k} form={form} setForm={(f) => { setForm(f); setPlan(null); }} />)}
        </div>
        <div className="flex gap-2 mt-4">
          <button disabled={busy} onClick={() => run(true)} className="px-3 py-1.5 rounded bg-sky-600 text-white text-xs hover:bg-sky-500 transition-colors disabled:opacity-40" data-testid="repair-dry-run-btn">Dry-run</button>
          <button disabled={busy || !plan || plan.applied || plan.conflict_other_device} onClick={() => run(false)} className="px-3 py-1.5 rounded bg-amber-600 text-white text-xs hover:bg-amber-500 transition-colors disabled:opacity-40" data-testid="repair-apply-btn">Applica correzione</button>
        </div>
        {plan && <PlanView plan={plan} />}
      </section>
      <section className="rounded-xl border border-[var(--bg-border)] bg-[var(--bg-panel)] p-5">
        <h2 className="text-sm font-semibold text-white" data-testid="auto-moves-title">
          Spostamenti automatici ultimi 30 giorni {moves ? `(${moves.count}, sospetti ${moves.suspect_count || 0})` : ""}
        </h2>
        <p className="text-[11px] text-[var(--text-muted)]">Solo elenco: nessuna correzione automatica.</p>
        {moves && (moves.items.length ? <MovesTable moves={moves} /> : <p className="text-xs text-[var(--text-muted)] mt-3" data-testid="auto-moves-empty">Nessuno spostamento.</p>)}
      </section>
    </div>
  );
}
