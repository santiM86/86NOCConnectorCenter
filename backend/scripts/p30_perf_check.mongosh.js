// P3.0 SOLA LETTURA: collezioni piu' grandi, indici, query lente (profiler), alert non validi (bug C Galvan).
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/p30_perf_check.mongosh.js
(() => {
  print("=== collezioni piu' grandi ===");
  db.getCollectionNames().map(c => { const s = db[c].stats(); return { c, n: s.count, mb: s.size / 1e6, idx: s.totalIndexSize / 1e6 }; })
    .sort((a, b) => b.mb - a.mb).slice(0, 15)
    .forEach(x => print(x.mb.toFixed(0).padStart(7) + " MB dati " + x.idx.toFixed(0).padStart(5) + " MB indici " + String(x.n).padStart(10) + " doc  " + x.c));
  print("=== indici delle collezioni principali ===");
  ["alerts", "device_poll_status", "managed_devices", "managed_agents", "vmbackup_jobs", "backup_job_status", "wan_probe_results", "vital_offline_state"]
    .forEach(c => { print(c + ":"); db[c].getIndexes().forEach(i => print("   " + JSON.stringify(i.key) + (i.unique ? " UNIQUE" : ""))); });
  print("=== profiler ===");
  const ps = db.getProfilingStatus(); print(JSON.stringify(ps));
  if (ps.was > 0 && db.system.profile.estimatedDocumentCount() > 0) {
    db.system.profile.aggregate([{ $match: { millis: { $gte: 100 } } },
      { $group: { _id: { ns: "$ns", op: "$op", plan: "$planSummary" }, n: { $sum: 1 }, avg: { $avg: "$millis" }, max: { $max: "$millis" } } },
      { $sort: { n: -1 } }, { $limit: 15 }])
      .forEach(x => print(String(x.n).padStart(6) + "x  avg " + Math.round(x.avg) + " ms  max " + x.max + " ms  " + x._id.ns + " " + x._id.op + " " + x._id.plan));
  } else {
    print("profiler spento: nessuna query lenta registrata (attivarlo e' una scrittura, non lo fa questo script)");
  }
  print("=== bug C: alert attivi con campi non validi per la lista (per cliente) ===");
  db.alerts.aggregate([
    { $match: { status: { $in: ["active", "acknowledged"] }, $or: [
      { raw_data: { $exists: true, $nin: [null], $not: { $type: "string" } } },
      { message: { $not: { $type: "string" } } }, { title: { $not: { $type: "string" } } },
      { severity: { $not: { $type: "string" } } }, { source_type: { $not: { $type: "string" } } },
      { created_at: { $not: { $type: "string" } } }, { id: { $not: { $type: "string" } } }] } },
    { $project: { client_id: 1, source_type: 1, t: { raw_data: { $type: "$raw_data" }, message: { $type: "$message" },
      title: { $type: "$title" }, severity: { $type: "$severity" }, created_at: { $type: "$created_at" }, id: { $type: "$id" } } } },
    { $group: { _id: { c: "$client_id", s: "$source_type", t: "$t" }, n: { $sum: 1 } } },
    { $sort: { n: -1 } }, { $limit: 20 }])
    .forEach(x => print(String(x.n).padStart(6) + "  cliente " + x._id.c + "  " + x._id.s + "  " + Object.entries(x._id.t).filter(([k, v]) => v !== "string" && !(k === "raw_data" && v === "null")).map(([k, v]) => k + ":" + v).join(" ")));
  const g = db.clients.findOne({ name: /galvan/i }, { id: 1, name: 1 });
  if (g) print("Galvan = " + g.name + " id " + g.id + "  alert attivi: " + db.alerts.countDocuments({ client_id: g.id, status: "active" }));
})();
