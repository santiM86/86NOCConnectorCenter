import { useState, useEffect } from "react";
import axios from "axios";
import { setIcmpFiltered } from "@/components/IcmpFilteredToggle";
import { API } from "@/App";
import { useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { 
  FunnelSimple, MagnifyingGlass, CaretDown, Check, Trash
} from "@phosphor-icons/react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle
} from "@/components/ui/dialog";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue
} from "@/components/ui/select";
import { ScrollArea } from "@/components/ui/scroll-area";
import { useSortableTable, SortableTh } from "@/utils/tableSort";

const REASON_LABEL = { recovered: "Rientrato", unconfirmed: "Non riconfermato", false_positive: "Falso positivo", expired: "Scaduto", manual: "Manuale" };
const REASON_CLS = {
  recovered: "text-emerald-300 border-emerald-500/40 bg-emerald-500/10",
  unconfirmed: "text-amber-300 border-amber-500/40 bg-amber-500/10",
  false_positive: "text-sky-300 border-sky-500/40 bg-sky-500/10",
  expired: "text-neutral-300 border-neutral-500/40 bg-neutral-500/10",
  manual: "text-indigo-300 border-indigo-500/40 bg-indigo-500/10",
};

export default function AlertsPage() {
  const [alerts, setAlerts] = useState([]);
  const [totalCount, setTotalCount] = useState(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [clients, setClients] = useState([]);
  const [loading, setLoading] = useState(true);
  const [searchParams, setSearchParams] = useSearchParams();
  const [filters, setFilters] = useState({
    status: searchParams.get("status") || "",
    severity: searchParams.get("severity") || "",
    client_id: searchParams.get("client_id") || "",
    device_type: searchParams.get("device_type") || "",
    resolution_reason: searchParams.get("resolution_reason") || "",
    search: "",
  });
  // v2026-02-13: clear-all alerts
  const [confirmClearOpen, setConfirmClearOpen] = useState(false);
  const [clearScope, setClearScope] = useState("active");
  const [clearing, setClearing] = useState(false);
  const navigate = useNavigate();

  // Sync filters -> URL so the state is shareable and the back button works as expected
  useEffect(() => {
    const params = new URLSearchParams();
    if (filters.status) params.set("status", filters.status);
    if (filters.severity) params.set("severity", filters.severity);
    if (filters.client_id) params.set("client_id", filters.client_id);
    if (filters.device_type) params.set("device_type", filters.device_type);
    if (filters.resolution_reason) params.set("resolution_reason", filters.resolution_reason);
    setSearchParams(params, { replace: true });
  }, [filters.status, filters.severity, filters.client_id, filters.device_type, filters.resolution_reason, setSearchParams]);

  useEffect(() => { fetchAlerts(); fetchClients(); }, [filters.status, filters.severity, filters.client_id, filters.device_type, filters.resolution_reason]);

  const alertParams = () => {
    const params = new URLSearchParams();
    if (filters.status) params.append("status", filters.status);
    if (filters.severity) params.append("severity", filters.severity);
    if (filters.client_id) params.append("client_id", filters.client_id);
    if (filters.device_type) params.append("device_type", filters.device_type);
    if (filters.resolution_reason) params.append("resolution_reason", filters.resolution_reason);
    params.append("limit", "500");
    return params;
  };
  const loadMore = async () => {
    setLoadingMore(true);
    try {
      const params = alertParams();
      params.append("skip", String(alerts.length));
      const { data } = await axios.get(`${API}/alerts?${params.toString()}`);
      setAlerts(a => { const seen = new Set(a.map(x => x.id)); return [...a, ...(data || []).filter(x => !seen.has(x.id))]; });
    } catch { toast.error("Errore nel caricamento alert"); } finally { setLoadingMore(false); }
  };

  const fetchAlerts = async () => {
    try {
      const cp = new URLSearchParams();
      if (filters.status) cp.append("status", filters.status);
      if (filters.client_id) cp.append("client_id", filters.client_id);
      axios.get(`${API}/alerts/count?${cp.toString()}`).then(r => setTotalCount(
        filters.severity ? (r.data.by_severity?.[filters.severity] || 0) : r.data.total)).catch(() => setTotalCount(null));
      const params = alertParams();
      const response = await axios.get(`${API}/alerts?${params.toString()}`);
      setAlerts(response.data);
    } catch { toast.error("Errore nel caricamento alert"); }
    finally { setLoading(false); }
  };

  const fetchClients = async () => {
    try { const r = await axios.get(`${API}/clients`); setClients(r.data); } catch {}
  };

  const handleAcknowledge = async (alertId, e) => {
    e.stopPropagation();
    try { await axios.patch(`${API}/alerts/${alertId}`, { status: "acknowledged" }); fetchAlerts(); toast.success("Alert confermato"); }
    catch { toast.error("Errore"); }
  };

  const handleMarkIcmpFiltered = async (alert, e) => {
    e.stopPropagation();
    if (!window.confirm(`Segnare ${alert.device_name || alert.device_ip} come "ICMP sempre filtrato"? Il ping fallito non conterà più come segnale di down e l'alert verrà risolto.`)) return;
    try {
      await setIcmpFiltered(alert.device_ip, alert.client_id, true);
      await axios.patch(`${API}/alerts/${alert.id}`, { status: "resolved" });
      fetchAlerts();
      toast.success("Dispositivo segnato come ICMP filtrato");
    } catch (err) {
      const d = err.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Errore");
    }
  };

  const handleResolve = async (alertId, e) => {
    e.stopPropagation();
    try { await axios.patch(`${API}/alerts/${alertId}`, { status: "resolved" }); fetchAlerts(); toast.success("Alert risolto"); }
    catch { toast.error("Errore"); }
  };

  const doClearAll = async () => {
    setClearing(true);
    try {
      const url = `${API}/alerts/clear-all?scope=${clearScope}` + (filters.client_id ? `&client_id=${filters.client_id}` : "");
      const { data } = await axios.delete(url);
      toast.success(`Eliminati ${data.deleted} alert (${data.scope})`);
      setConfirmClearOpen(false);
      fetchAlerts();
    } catch (e) {
      const detail = e.response?.data?.detail || e.message;
      toast.error(`Errore: ${detail}`, { duration: 7000 });
    } finally {
      setClearing(false);
    }
  };

  const filteredAlerts = alerts.filter(alert => {
    if (!filters.search) return true;
    const s = filters.search.toLowerCase();
    return alert.title?.toLowerCase().includes(s) || alert.message?.toLowerCase().includes(s) ||
      alert.device_name?.toLowerCase().includes(s) || alert.client_name?.toLowerCase().includes(s) ||
      alert.ip_address?.toLowerCase().includes(s);
  });

  // v3.8.31: ordinamento tabella alert (default: data desc)
  const SEV_RANK = { critical: 4, high: 3, medium: 2, low: 1 };
  const STATUS_RANK = { active: 3, acknowledged: 2, resolved: 1 };
  const { sorted: sortedAlerts, sortKey, sortDir, requestSort } = useSortableTable(
    filteredAlerts, "created_at", "desc",
    {
      persistKey: "alerts-page",
      accessors: {
        severity: (a) => SEV_RANK[a?.severity] || 0,
        status: (a) => STATUS_RANK[a?.status] || 0,
        title: (a) => (a?.title || "").toLowerCase(),
        device_name: (a) => (a?.device_name || "").toLowerCase(),
        client_name: (a) => (a?.client_name || "").toLowerCase(),
        ip_address: (a) => {
          const ip = a?.ip_address || "";
          const p = ip.split(".").map(n => parseInt(n, 10));
          if (p.length === 4 && p.every(n => !isNaN(n))) return p[0]*16777216+p[1]*65536+p[2]*256+p[3];
          return ip.toLowerCase();
        },
        source_type: (a) => (a?.source_type || "").toLowerCase(),
        created_at: (a) => a?.created_at ? Date.parse(a.created_at) : 0,
      },
    }
  );

  const sevOpts = [{ value: "", label: "Tutte" }, { value: "critical", label: "Critico" }, { value: "high", label: "Alto" }, { value: "medium", label: "Medio" }, { value: "low", label: "Basso" }];
  const statusOpts = [{ value: "", label: "Tutti" }, { value: "active", label: "Attivo" }, { value: "acknowledged", label: "Confermato" }, { value: "resolved", label: "Risolto" }];
  const reasonOpts = [{ value: "", label: "Tutte" }, { value: "recovered", label: "Rientrato" }, { value: "unconfirmed", label: "Non riconfermato" }, { value: "false_positive", label: "Falso positivo" }, { value: "expired", label: "Scaduto" }, { value: "manual", label: "Manuale" }];
  const typeOpts = [{ value: "", label: "Tutti" }, { value: "backup", label: "Backup" }, { value: "firewall", label: "Firewall" }, { value: "switch", label: "Switch" }, { value: "ilo", label: "ILO/iDRAC" }];

  return (
    <div className="p-4 md:p-5 animate-fade-in" data-testid="alerts-page">
      <div className="mb-4 flex items-start justify-between gap-3">
        <div>
          <h1 className="font-heading text-xl font-bold text-[var(--text-primary)] tracking-tight">Alert</h1>
          <p className="text-[var(--text-muted)] text-xs mt-0.5">Gestione e monitoraggio alert</p>
        </div>
        <Button
          size="sm"
          variant="outline"
          onClick={() => setConfirmClearOpen(true)}
          disabled={alerts.length === 0}
          className="h-8 text-xs border-red-500/40 text-red-300 hover:bg-red-500/10 hover:border-red-500"
          data-testid="alerts-global-clear-all-btn"
          title={alerts.length === 0 ? "Nessun alert da eliminare" : "Elimina tutti gli alert (admin only)"}
        >
          <Trash size={13} className="mr-1.5" /> Elimina tutti
        </Button>
      </div>

      <div className="filter-bar mb-3">
        <div className="flex items-center gap-1.5 text-[var(--text-muted)]">
          <FunnelSimple size={14} />
          <span className="text-[10px] uppercase tracking-widest">Filtri:</span>
        </div>
        <div className="relative flex-1 min-w-[180px]">
          <MagnifyingGlass size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--text-muted)]" />
          <Input placeholder="Cerca..." value={filters.search}
            onChange={(e) => setFilters(f => ({ ...f, search: e.target.value }))}
            className="pl-8 bg-[var(--bg-card)] border-[var(--bg-border)] text-[var(--text-primary)] rounded-md h-8 text-xs"
            data-testid="search-input" />
        </div>
        <FilterDropdown label="Sev." value={filters.severity} options={sevOpts} onChange={v => setFilters(f => ({...f, severity: v}))} testId="filter-severity" />
        <FilterDropdown label="Stato" value={filters.status} options={statusOpts} onChange={v => setFilters(f => ({...f, status: v}))} testId="filter-status" />
        <FilterDropdown label="Tipo" value={filters.device_type} options={typeOpts} onChange={v => setFilters(f => ({...f, device_type: v}))} testId="filter-device-type" />
        <FilterDropdown label="Chiusura" value={filters.resolution_reason} options={reasonOpts} onChange={v => setFilters(f => ({...f, resolution_reason: v, status: v ? "resolved" : f.status}))} testId="filter-resolution-reason" />
        <FilterDropdown label="Cliente" value={filters.client_id}
          options={[{ value: "", label: "Tutti" }, ...clients.map(c => ({ value: c.id, label: c.name }))]}
          onChange={v => setFilters(f => ({...f, client_id: v}))} testId="filter-client" />
      </div>

      <p className="text-[var(--text-muted)] text-[10px] mb-2" data-testid="alerts-count">
        {totalCount != null && !filters.device_type && !filters.resolution_reason ? `${totalCount} alert · caricati ${alerts.length}` : `${filteredAlerts.length} alert`}
      </p>

      <div className="noc-panel overflow-hidden">
        <ScrollArea className="h-[calc(100vh-280px)]">
          <div className="overflow-x-auto">
          <table className="alert-table min-w-[900px]" data-testid="alerts-table">
            <thead>
              <tr>
                <SortableTh field="severity" sortKey={sortKey} sortDir={sortDir} onSort={requestSort} className="w-20">Sev.</SortableTh>
                <SortableTh field="status" sortKey={sortKey} sortDir={sortDir} onSort={requestSort} className="w-20">Stato</SortableTh>
                <SortableTh field="title" sortKey={sortKey} sortDir={sortDir} onSort={requestSort}>Titolo</SortableTh>
                <SortableTh field="device_name" sortKey={sortKey} sortDir={sortDir} onSort={requestSort}>Dispositivo</SortableTh>
                <SortableTh field="client_name" sortKey={sortKey} sortDir={sortDir} onSort={requestSort}>Cliente</SortableTh>
                <SortableTh field="ip_address" sortKey={sortKey} sortDir={sortDir} onSort={requestSort} className="w-24">IP</SortableTh>
                <SortableTh field="source_type" sortKey={sortKey} sortDir={sortDir} onSort={requestSort} className="w-16">Fonte</SortableTh>
                <SortableTh field="created_at" sortKey={sortKey} sortDir={sortDir} onSort={requestSort} className="w-28">Data</SortableTh>
                <th className="w-24"></th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr><td colSpan={9} className="text-center text-[var(--text-muted)] py-6 text-xs">Caricamento...</td></tr>
              ) : sortedAlerts.length === 0 ? (
                <tr><td colSpan={9} className="text-center text-[var(--text-muted)] py-6 text-xs">Nessun alert</td></tr>
              ) : (
                sortedAlerts.map(alert => (
                  <tr key={alert.id} className="cursor-pointer" onClick={() => navigate(`/alerts/${alert.id}`)} data-testid={`alert-row-${alert.id}`}>
                    <td><span className={`severity-badge severity-${alert.severity}`}>{alert.severity}</span></td>
                    <td>
                      <span className={`text-[10px] uppercase tracking-wider status-${alert.status}`}>{alert.status}</span>
                      {alert.status === "resolved" && alert.resolution_reason && (
                        <span className={`block mt-0.5 text-[9px] font-bold uppercase px-1 py-0.5 rounded border w-fit ${REASON_CLS[alert.resolution_reason] || REASON_CLS.manual}`}
                          title={alert.resolution_note || ""} data-testid={`alert-reason-${alert.id}`}>{REASON_LABEL[alert.resolution_reason] || alert.resolution_reason}</span>
                      )}
                    </td>
                    <td className="text-[var(--text-secondary)] hover:text-[var(--text-primary)] transition-colors">
                      {alert.source_type === "osint_c2" && (
                        <span className="text-[9px] font-bold uppercase mr-1.5 px-1.5 py-0.5 rounded bg-red-500/20 text-red-300 border border-red-500/40" data-testid={`alert-badge-c2-${alert.id}`}>C2 / OSINT</span>
                      )}
                      {alert.source_type === "osint" && (
                        <span className="text-[9px] font-bold uppercase mr-1.5 px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 border border-amber-500/40" data-testid={`alert-badge-osint-${alert.id}`}>OSINT</span>
                      )}
                      {alert.source_type === "rogue_device" && (
                        <span className="text-[9px] font-bold uppercase mr-1.5 px-1.5 py-0.5 rounded bg-orange-500/20 text-orange-300 border border-orange-500/40" data-testid={`alert-badge-rogue-${alert.id}`}>ROGUE</span>
                      )}
                      {alert.source_type === "traffic_anomaly" && (
                        <span className="text-[9px] font-bold uppercase mr-1.5 px-1.5 py-0.5 rounded bg-purple-500/20 text-purple-300 border border-purple-500/40" data-testid={`alert-badge-traffic-${alert.id}`}>TRAFFICO</span>
                      )}
                      {alert.title}
                    </td>
                    <td className="font-mono text-[var(--text-muted)] text-xs">{alert.device_name}</td>
                    <td className="text-[var(--text-secondary)] text-xs">{alert.client_name}</td>
                    <td className="font-mono text-[var(--medium)] text-xs">{alert.ip_address}</td>
                    <td className="text-[10px] uppercase text-[var(--text-muted)]">
                      {alert.source_type === "osint_c2" ? "C2 / OSINT"
                        : alert.source_type === "osint" ? "OSINT"
                        : alert.source_type === "rogue_device" ? "Rogue Device"
                        : alert.source_type === "traffic_anomaly" ? "Anomalia Traffico"
                        : alert.source_type}
                    </td>
                    <td className="font-mono text-[var(--text-muted)] text-[10px]">
                      {new Date(alert.created_at).toLocaleString("it-IT",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"})}
                    </td>
                    <td onClick={e => e.stopPropagation()}>
                      <div className="flex gap-1">
                        {alert.status === "active" && (
                          <Button size="sm" variant="outline" onClick={e => handleAcknowledge(alert.id, e)}
                            className="rounded-md text-[10px] h-6 px-2 border-[var(--bg-border)] hover:bg-[var(--bg-hover)]"
                            data-testid={`ack-btn-${alert.id}`}>ACK</Button>
                        )}
                        {alert.status !== "resolved" && (alert.source_type || "").startsWith("corr_icmp_filtered") && alert.device_ip && (
                          <Button size="sm" variant="outline" onClick={e => handleMarkIcmpFiltered(alert, e)}
                            className="rounded-md text-[10px] h-6 px-2 border-amber-500/40 text-amber-300 hover:bg-amber-500/10"
                            data-testid={`mark-icmp-filtered-btn-${alert.id}`}>Segna come ICMP filtrato</Button>
                        )}
                        {alert.status !== "resolved" && (
                          <Button size="sm" variant="outline" onClick={e => handleResolve(alert.id, e)}
                            className="rounded-md text-[10px] h-6 px-1.5 border-[var(--bg-border)] hover:bg-[var(--low-bg)] hover:text-[var(--low)] hover:border-[var(--low-border)]"
                            data-testid={`resolve-btn-${alert.id}`}><Check size={12} /></Button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
          </div>
        </ScrollArea>
        {alerts.length >= 500 && alerts.length % 500 === 0 && (totalCount == null || totalCount > alerts.length) && (
          <div className="flex justify-center py-3">
            <Button size="sm" variant="outline" onClick={loadMore} disabled={loadingMore} data-testid="alerts-load-more">
              {loadingMore ? "Caricamento…" : "Carica altri 500"}
            </Button>
          </div>
        )}
      </div>

      <Dialog open={confirmClearOpen} onOpenChange={setConfirmClearOpen}>
        <DialogContent className="bg-[var(--bg-card)] border-[var(--bg-border)]" data-testid="alerts-global-clear-dialog">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-red-300">
              <Trash size={18} /> Elimina alert
            </DialogTitle>
            <DialogDescription className="text-[var(--text-muted)] text-xs">
              L'eliminazione è <strong className="text-red-400">definitiva</strong> (hard delete su MongoDB).
              Per ripristinare serve un backup. L'operazione viene loggata in audit.
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-3 py-2">
            <Label className="text-xs">Quali alert eliminare?</Label>
            <Select value={clearScope} onValueChange={setClearScope}>
              <SelectTrigger data-testid="global-clear-scope-select"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="active">Solo attivi (raccomandato)</SelectItem>
                <SelectItem value="resolved">Solo risolti/acknowledged (storico)</SelectItem>
                <SelectItem value="all">Tutti (attivi + storico) ⚠️</SelectItem>
              </SelectContent>
            </Select>
            <div className="text-[10px] text-amber-300/80 bg-amber-500/10 border border-amber-500/30 rounded p-2">
              {filters.client_id
                ? `Scope limitato al cliente selezionato nei filtri. Gli alert degli altri clienti NON saranno toccati.`
                : "ATTENZIONE: nessun filtro cliente attivo — gli alert di TUTTI i clienti saranno coinvolti."}
            </div>
          </div>

          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmClearOpen(false)} disabled={clearing} data-testid="global-clear-cancel-btn">
              Annulla
            </Button>
            <Button
              onClick={doClearAll}
              disabled={clearing}
              className="bg-red-600 hover:bg-red-700 text-white"
              data-testid="global-clear-confirm-btn"
            >
              {clearing ? "Eliminazione..." : `Elimina ${clearScope === "all" ? "tutti" : clearScope === "active" ? "attivi" : "storici"}`}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function FilterDropdown({ label, value, options, onChange, testId }) {
  const selectedLabel = options.find(o => o.value === value)?.label || label;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="sm"
          className="rounded-md h-8 border-[var(--bg-border)] bg-[var(--bg-card)] hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] gap-1 text-xs"
          data-testid={testId}>
          <span className="text-[var(--text-muted)] text-[10px]">{label}:</span>
          <span>{selectedLabel}</span>
          <CaretDown size={12} className="text-[var(--text-muted)]" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="bg-[var(--bg-panel)] border-[var(--bg-border)] rounded-lg min-w-[130px]">
        {options.map(opt => (
          <DropdownMenuItem key={opt.value} onClick={() => onChange(opt.value)}
            className={`rounded-md text-xs ${value === opt.value ? "bg-[var(--bg-hover)] text-[var(--text-primary)]" : "text-[var(--text-secondary)]"}`}>
            {opt.label}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
