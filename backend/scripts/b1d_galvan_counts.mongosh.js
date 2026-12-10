// BLOCCO 1d SOLA LETTURA: perche' Galvan mostra 97 alert attivi e non 94. Tutti i numeri nello stesso istante.
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/b1d_galvan_counts.mongosh.js
(() => {
  const g = db.clients.findOne({ name: /galvan/i }, { id: 1, name: 1 });
  if (!g) { print("cliente Galvan non trovato"); return; }
  const q = { client_id: g.id, status: "active" };
  const docs = db.alerts.countDocuments(q);
  const ids = db.alerts.aggregate([{ $match: q }, { $group: { _id: { $ifNull: ["$id", "$_id"] }, n: { $sum: 1 } } }]).toArray();
  const dups = ids.filter(x => x.n > 1);
  print(g.name + " (" + g.id + ")");
  print("  documenti attivi (vecchia pagina cliente / TV): " + docs);
  print("  alert attivi distinti per id (nuovo conteggio unico): " + ids.length);
  print("  id duplicati: " + dups.length + " id, " + dups.reduce((t, x) => t + x.n - 1, 0) + " documenti in piu'");
  dups.slice(0, 10).forEach(x => {
    const d = db.alerts.find({ id: x._id }, { _id: 0, source_type: 1, title: 1, created_at: 1 }).toArray();
    print("    " + x._id + " x" + x.n + "  " + (d[0] || {}).source_type + "  " + ((d[0] || {}).title || "").slice(0, 60));
  });
  print("  senza id: " + db.alerts.countDocuments({ ...q, $or: [{ id: null }, { id: { $exists: false } }] }));
  print("  severita': " + JSON.stringify(db.alerts.aggregate([{ $match: q }, { $group: { _id: "$severity", n: { $sum: 1 } } }]).toArray().map(x => [x._id, x.n])));
  print("  presi in carico (acknowledged, non contati): " + db.alerts.countDocuments({ client_id: g.id, status: "acknowledged" }));
  const vit = new Set(db.managed_devices.find({ client_id: g.id, is_vital: true }, { name: 1 }).toArray().map(m => (m.name || "").trim().toLowerCase()));
  let vitalOnly = 0;
  db.alerts.find(q, { device_name: 1 }).forEach(a => { const d = (a.device_name || "").trim().toLowerCase(); if (!d || vit.has(d)) vitalOnly++; });
  print("  vecchia Panoramica (solo dispositivi vitali): " + vitalOnly);
})();
