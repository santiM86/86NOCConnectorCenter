import { useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { ShieldSlash } from "@phosphor-icons/react";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

export const setIcmpFiltered = (deviceIp, clientId, value) =>
  axios.put(`${API}/devices/by-ip/${encodeURIComponent(deviceIp)}/icmp-filtered`, { value, client_id: clientId || undefined });

export const IcmpFilteredToggle = ({ deviceIp, clientId }) => {
  const [on, setOn] = useState(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!deviceIp) return;
    axios.get(`${API}/devices/by-ip/${encodeURIComponent(deviceIp)}/icmp-filtered`, { params: clientId ? { client_id: clientId } : {} })
      .then(({ data }) => setOn(data.found ? data.icmp_always_filtered : null)).catch(() => setOn(null));
  }, [deviceIp, clientId]);

  if (on === null) return null;
  const toggle = async () => {
    setBusy(true);
    try {
      await setIcmpFiltered(deviceIp, clientId, !on);
      setOn(!on);
      toast.success(!on ? "ICMP sempre filtrato: il ping fallito non conta più" : "Ping di nuovo considerato");
    } catch (e) {
      const d = e.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Impostazione non salvata");
    } finally {
      setBusy(false);
    }
  };
  return (
    <label className="flex items-center gap-2 text-[11px] text-[var(--text-secondary)] cursor-pointer" data-testid="icmp-filtered-toggle">
      <input type="checkbox" checked={on} disabled={busy} onChange={toggle} data-testid="icmp-filtered-checkbox" />
      <ShieldSlash size={12} className="text-amber-300" />
      ICMP sempre filtrato <span className="text-[var(--text-muted)]">(il ping fallito non è un segnale di down)</span>
    </label>
  );
};
