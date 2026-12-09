// P3.0-C SOLA LETTURA: alert attivi con campi di tipo inatteso (tutti i 19 campi della lista), per cliente.
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/p30c_alert_types.mongosh.js
(() => {
  const F = ["id", "client_id", "device_id", "device_name", "device_type", "device_ip", "ip_address", "severity", "source_type",
    "title", "message", "raw_data", "status", "acknowledged_by", "acknowledged_at", "resolved_at", "resolution_reason",
    "resolution_note", "created_at"];
  const REQ = new Set(["id", "severity", "source_type", "title", "message", "created_at"]);
  const names = {}; db.clients.find({}, { _id: 0, id: 1, name: 1 }).forEach(c => names[c.id] = c.name);
  const per = {};
  db.alerts.find({ status: { $in: ["active", "acknowledged"] }, $or: F.map(f => ({ [f]: { $exists: true, $nin: [null], $not: { $type: "string" } } }))
    .concat([...REQ].map(f => ({ [f]: { $in: [null] } }))) }, Object.fromEntries(F.map(f => [f, 1]))).forEach(a => {
    const bad = F.filter(f => (a[f] !== undefined && a[f] !== null && typeof a[f] !== "string") || (REQ.has(f) && (a[f] === undefined || a[f] === null)))
      .map(f => f + ":" + (a[f] === undefined || a[f] === null ? "mancante" : (a[f] instanceof Date ? "Date" : typeof a[f])));
    const k = (names[a.client_id] || a.client_id) + "  " + bad.join(",");
    per[k] = (per[k] || 0) + 1;
  });
  print("alert attivi con campi non testo (la lista li scartava, il conteggio no):");
  Object.entries(per).sort((a, b) => b[1] - a[1]).forEach(([k, n]) => print(String(n).padStart(6) + "  " + k));
  const g = db.clients.findOne({ name: /galvan/i }, { id: 1, name: 1 });
  if (g) {
    print("Galvan " + g.name + ": active=" + db.alerts.countDocuments({ client_id: g.id, status: "active" }) +
      " acknowledged=" + db.alerts.countDocuments({ client_id: g.id, status: "acknowledged" }));
  }
})();
