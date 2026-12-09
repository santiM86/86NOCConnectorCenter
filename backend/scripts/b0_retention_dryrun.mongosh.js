// B0 SOLA LETTURA: quanto verrebbe cancellato con la conservazione proposta e lo spazio che si libera.
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/b0_retention_dryrun.mongosh.js
(() => {
  const DAY = 86400000, now = Date.now();
  const plan = [
    // [collezione, campo data, giorni da tenere, filtro extra]
    ["sys_metrics_history", "sampled_at", 14, {}],
    ["device_ping_history", "ts", 14, {}],
    ["agent_logs", "ts", 14, {}],
    ["wan_probe_history", "timestamp", 35, {}],
    ["metric_history", "ts", 30, {}],
    ["audit_logs", "timestamp", 365, {}],
    ["alerts", "resolved_at", 365, { status: "resolved" }],
  ];
  let totMb = 0;
  print("collezione            tenere  doc totali   da cancellare   ~MB liberati  tipo campo  TTL attuale");
  for (const [c, f, days, extra] of plan) {
    const st = db[c].stats();
    const sample = db[c].findOne({ [f]: { $type: ["date", "string"] } }, { [f]: 1 });
    const isDate = sample && sample[f] instanceof Date;
    const cut = new Date(now - days * DAY);
    const q = Object.assign({}, extra, { [f]: isDate ? { $lt: cut } : { $lt: cut.toISOString(), $type: "string" } });
    const n = db[c].countDocuments(q);
    const mb = st.count ? (n / st.count) * (st.size + st.totalIndexSize) / 1e6 : 0;
    totMb += mb;
    const ttl = db[c].getIndexes().filter(i => i.expireAfterSeconds !== undefined)
      .map(i => Object.keys(i.key)[0] + "=" + Math.round(i.expireAfterSeconds / 86400) + "gg").join(",") || "nessuno";
    print(c.padEnd(22) + String(days + "gg").padStart(6) + String(st.count).padStart(12) + String(n).padStart(16) +
      mb.toFixed(0).padStart(15) + "  " + (sample ? (isDate ? "Date" : typeof sample[f]) : "-").padEnd(10) + "  " + ttl +
      (ttl !== "nessuno" && sample && !isDate ? "  <- TTL INATTIVO (campo non Date)" : ""));
  }
  const vm = db.vmbackup_jobs.stats();
  print("vmbackup_jobs: " + vm.count + " doc, " + ((vm.size + vm.totalIndexSize) / 1e6).toFixed(0) + " MB -> pulizia P1.27 (cleanup_vmbackup_p127.py)");
  print("TOTALE stimato liberato (dati + indici, escluso vmbackup_jobs): " + totMb.toFixed(0) + " MB");
})();
