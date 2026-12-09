// P3.0-B3 SOLA LETTURA: duplicati di alerts.id (l'indice univoco fallirebbe se ce ne sono).
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/b3_alerts_id_dups.mongosh.js
(() => {
  const noId = db.alerts.countDocuments({ $or: [{ id: { $exists: false } }, { id: null }, { id: "" }] });
  print("alert senza id (null/mancante/vuoto): " + noId);
  const groups = db.alerts.aggregate([
    { $match: { id: { $type: "string", $ne: "" } } },
    { $group: { _id: "$id", n: { $sum: 1 }, st: { $addToSet: "$status" }, src: { $first: "$source_type" }, cli: { $first: "$client_id" } } },
    { $match: { n: { $gt: 1 } } },
    { $sort: { n: -1 } },
  ], { allowDiskUse: true }).toArray();
  const extra = groups.reduce((t, g) => t + g.n - 1, 0);
  print("id duplicati: " + groups.length + " id, " + extra + " documenti in piu'");
  const bySrc = {};
  groups.forEach(g => { bySrc[g.src || "-"] = (bySrc[g.src || "-"] || 0) + 1; });
  print("per tipo: " + JSON.stringify(bySrc));
  groups.slice(0, 15).forEach(g => print("  " + g._id + "  x" + g.n + "  " + (g.src || "") + "  stati=" + g.st.join(",") + "  cliente=" + g.cli));
})();
