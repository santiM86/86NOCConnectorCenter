// P1.13 + P1.14 SOLA LETTURA. Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/p113_p114_count.mongosh.js
(() => {
  const ACT = { $in: ["active", "acknowledged"] };
  const clients = new Set(db.clients.distinct("id"));
  const v4 = new Set(db.managed_agents.distinct("client_id", { last_heartbeat_at: { $ne: null }, uninstall_status: { $ne: "completed" } }));
  print("=== P1.13 alert sonda ===");
  const probe = db.alerts.find({ status: ACT, source_type: { $in: ["agent_watchdog", "connector_watchdog"] } },
    { _id: 0, client_id: 1, source_type: 1 }).toArray();
  let gone = 0, superseded = 0;
  const per = {};
  probe.forEach(a => {
    if (!clients.has(a.client_id)) { gone++; return; }
    if (a.source_type === "connector_watchdog" && v4.has(a.client_id)) { superseded++; return; }
    per[a.client_id] = (per[a.client_id] || 0) + 1;
  });
  print("alert sonda attivi:                       " + probe.length);
  print("  chiusi: cliente cancellato             " + gone);
  print("  chiusi: CONNETTORE v3 con Agent v4     " + superseded);
  print("  restano (1 per cliente):               " + Object.keys(per).length +
        (Object.values(per).some(n => n > 1) ? "  ATTENZIONE: clienti con piu' alert sonda" : ""));
  print("alert attivi (non sonda) di clienti oggi senza sonda attiva:");
  const since = new Date(Date.now() - 5 * 60000).toISOString();
  const alive = new Set(db.managed_agents.distinct("client_id", { last_heartbeat_at: { $gte: since } }));
  db.alerts.aggregate([
    { $match: { status: ACT, source_type: { $nin: ["agent_watchdog", "connector_watchdog"] } } },
    { $group: { _id: { c: "$client_id", s: "$source_type" }, n: { $sum: 1 } } },
  ]).toArray().filter(x => clients.has(x._id.c) && !alive.has(x._id.c))
    .sort((a, b) => b.n - a.n).slice(0, 15)
    .forEach(x => print(String(x.n).padStart(7) + "  " + x._id.s + "  cliente " + x._id.c));

  print("=== P1.14 alert chiusi entro 10 min (ultime 24h) per source_type ===");
  const d24 = new Date(Date.now() - 24 * 3600000).toISOString();
  db.alerts.aggregate([
    { $match: { created_at: { $gte: d24 }, status: "resolved", resolved_at: { $type: "string" } } },
    { $project: { s: "$source_type", r: "$resolution_reason",
      min: { $divide: [{ $subtract: [{ $toDate: "$resolved_at" }, { $toDate: "$created_at" }] }, 60000] } } },
    { $group: { _id: "$s", tot: { $sum: 1 }, fast: { $sum: { $cond: [{ $lt: ["$min", 10] }, 1, 0] } },
      reasons: { $addToSet: "$r" } } },
    { $sort: { fast: -1 } }, { $limit: 20 },
  ]).forEach(x => print(String(x.fast).padStart(7) + " / " + String(x.tot).padEnd(7) + x._id + "  motivi: " + x.reasons.filter(Boolean).slice(0, 4).join(",")));
  print("=== alert creati ultime 24h per source_type (top 15) ===");
  db.alerts.aggregate([{ $match: { created_at: { $gte: d24 } } }, { $group: { _id: "$source_type", n: { $sum: 1 } } },
    { $sort: { n: -1 } }, { $limit: 15 }]).forEach(x => print(String(x.n).padStart(7) + "  " + x._id));
})();
