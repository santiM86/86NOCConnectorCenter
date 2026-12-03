import { useCallback, useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { TreeStructure } from "@phosphor-icons/react";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

const fmt = (iso) => {
  if (!iso) return "—";
  try { return new Date(iso).toLocaleString("it-IT", { dateStyle: "short", timeStyle: "short" }); } catch { return iso; }
};

const IfaceRow = ({ s, i, onPromote, busy }) => (
  <li className="py-1.5 border-b border-white/5 last:border-0 text-[11px]" data-testid={`iface-row-${i}`}>
    <div className="flex items-center gap-2">
      <span className="font-mono text-white" data-testid={`iface-ip-${i}`}>{s.ip}</span>
      <span className="text-[10px] text-[var(--text-muted)] whitespace-nowrap" data-testid={`iface-meta-${i}`}>
        {s.vlan ? `VLAN ${s.vlan}` : s.subnet || ""}{s.mode ? ` · ${s.mode.toUpperCase()}` : ""}
      </span>
      <button
        type="button"
        disabled={busy}
        onClick={() => onPromote(s.ip)}
        className="ml-auto whitespace-nowrap text-[10px] px-2 py-0.5 rounded border border-sky-500/40 text-sky-300 hover:bg-sky-500/10 transition-colors disabled:opacity-40"
        data-testid={`iface-promote-btn-${i}`}
      >
        Rendi principale
      </button>
    </div>
    <div className="text-[10px] text-[var(--text-muted)] mt-0.5" data-testid={`iface-seen-${i}`}>
      dal {fmt(s.first_seen)} · ultimo {fmt(s.last_seen)}
    </div>
  </li>
);

export const SecondaryInterfacesSection = ({ deviceIp, clientId, onChanged }) => {
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(false);
  const [ip, setIp] = useState(deviceIp);
  useEffect(() => setIp(deviceIp), [deviceIp]);

  const load = useCallback(() => {
    if (!ip) return;
    axios.get(`${API}/devices/by-ip/${encodeURIComponent(ip)}/interfaces`, { params: clientId ? { client_id: clientId } : {} })
      .then(({ data: d }) => setData(d)).catch(() => setData(null));
  }, [ip, clientId]);
  useEffect(load, [load]);

  const promote = async (newIp) => {
    if (!window.confirm(`Spostare l'IP monitorato principale da ${data.primary_ip} a ${newIp}? Credenziali, porte e storico verranno spostati.`)) return;
    setBusy(true);
    try {
      await axios.post(`${API}/devices/${data.device_id}/promote-interface`, { ip: newIp });
      toast.success(`IP principale ora ${newIp}`);
      setIp(newIp);
      onChanged?.(newIp);
    } catch (e) {
      const d = e.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Spostamento non riuscito");
    } finally {
      setBusy(false);
    }
  };

  if (!data?.device_id || !(data.secondary_ips || []).length) return null;
  return (
    <div className="rounded-lg border border-[var(--bg-border)] bg-[var(--bg-panel)] p-3" data-testid="secondary-interfaces-section">
      <div className="flex items-center gap-1.5 mb-2">
        <TreeStructure size={13} weight="bold" className="text-violet-300" />
        <h4 className="text-[11px] font-semibold uppercase tracking-wider text-violet-300">
          Interfacce aggiuntive ({data.secondary_ips.length})
        </h4>
        <span className="ml-auto text-[10px] text-[var(--text-muted)]" data-testid="iface-primary-ip">
          principale {data.primary_ip}{data.primary_static ? " · statico" : ""}
        </span>
      </div>
      <ul data-testid="secondary-interfaces-list">
        {data.secondary_ips.map((s, i) => <IfaceRow key={s.ip} s={s} i={i} onPromote={promote} busy={busy} />)}
      </ul>
      <p className="text-[10px] text-[var(--text-muted)] mt-1.5">
        Stesso MAC su più IP (es. VLAN diverse): ARGUS non sposta l'IP monitorato da solo.
      </p>
    </div>
  );
};
