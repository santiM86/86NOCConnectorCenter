// P1.27 conteggio SOLA LETTURA alert backup VM. Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/p127_count.mongosh.js
(() => {
  const ACT = { status: { $in: ["active", "acknowledged"] } };
  const VMA = { ...ACT, source_type: "backup", id: /^vmbackup-/ };
  print("alert attivi totali:            " + db.alerts.countDocuments(ACT));
  print("di cui backup VM:               " + db.alerts.countDocuments(VMA));
  const last = {}, custMax = {};
  db.vmbackup_jobs.aggregate([
    { $match: { source: "hornetsecurity-vm" } },
    { $group: { _id: { c: "$customer_name", h: "$host_name", v: "$vm_name" }, at: { $max: "$captured_at" } } },
  ], { allowDiskUse: true }).forEach(x => {
    last[x._id.c + "|" + (x._id.h || "") + "|" + x._id.v] = x.at;
    if (!custMax[x._id.c] || x.at > custMax[x._id.c]) custMax[x._id.c] = x.at;
  });
  const groups = {};
  let unparsed = 0;
  db.alerts.find(VMA, { _id: 0, client_id: 1, raw_data: 1 }).forEach(a => {
    let r;
    try { r = JSON.parse(a.raw_data || "{}"); } catch (e) { unparsed++; return; }
    const k = r.customer_name + "|" + (r.host_name || "") + "|" + r.vm_name;
    (groups[k + "#" + a.client_id] = groups[k + "#" + a.client_id] || []).push(1);
  });
  let vms = 0, dupVms = 0, maxPer = 0, closeDup = 0, closeGone = 0, closeOk = 0, keep = 0;
  for (const g in groups) {
    const n = groups[g].length, k = g.split("#")[0], cust = k.split("|")[0];
    vms++; if (n > 1) dupVms++; if (n > maxPer) maxPer = n;
    const at = last[k];
    const cut = custMax[cust] ? new Date(new Date(custMax[cust]).getTime() - 30 * 60000).toISOString().slice(0, 19) : "";
    if (!at || at.slice(0, 19) < cut) { closeGone += n; continue; }
    const doc = db.vmbackup_jobs.find({ customer_name: cust, host_name: k.split("|")[1], vm_name: k.split("|")[2], captured_at: at },
      { _id: 0, alert_severity: 1 }).limit(1).toArray()[0] || {};
    if (!doc.alert_severity) { closeOk += n; } else { keep++; closeDup += n - 1; }
  }
  print("VM (per cliente) con alert:     " + vms + "  (con doppioni: " + dupVms + ", max alert per VM: " + maxPer + ")");
  print("chiuderebbe la correzione:      " + (closeDup + closeGone + closeOk));
  print("  - doppioni della stessa VM KO: " + closeDup);
  print("  - VM con ultimo esito OK:      " + closeOk);
  print("  - VM non piu' nel backup:      " + closeGone);
  print("resterebbero attivi (1 per VM KO): " + keep);
  if (unparsed) print("alert con raw_data illeggibile (non contati): " + unparsed);
  print("--- alert attivi per source_type (top 10) ---");
  db.alerts.aggregate([{ $match: ACT }, { $group: { _id: "$source_type", n: { $sum: 1 } } }, { $sort: { n: -1 } }, { $limit: 10 }])
    .forEach(x => print(String(x.n).padStart(7) + "  " + x._id));
  print("vmbackup_jobs documenti: " + db.vmbackup_jobs.estimatedDocumentCount() + "  VM distinte: " + Object.keys(last).length);
})();
