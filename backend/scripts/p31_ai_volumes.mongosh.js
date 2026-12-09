// P3.1 SOLA LETTURA: volumi AI reali degli ultimi 30 giorni, per stimare il costo prima/dopo.
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/p31_ai_volumes.mongosh.js
(() => {
  const since = new Date(Date.now() - 30 * 86400000).toISOString();
  const per = (n) => (n / 30).toFixed(1) + "/giorno";
  const inc = db.incidents.aggregate([
    { $match: { "ai_investigation.at": { $gte: since } } },
    { $group: { _id: { p: "$priority", by: "$ai_investigation.by" }, n: { $sum: 1 }, alerts: { $avg: "$ai_investigation.alerts_analyzed" } } },
  ]).toArray();
  print("INCIDENTI con indagine AI (30 gg):");
  inc.forEach(g => print("  priorita' " + g._id.p + "  da " + g._id.by + ": " + g.n + " (" + per(g.n) + "), alert medi " + (g.alerts || 0).toFixed(0)));
  const incAll = db.incidents.aggregate([{ $match: { created_at: { $gte: since } } }, { $group: { _id: "$priority", n: { $sum: 1 } } }]).toArray();
  print("  incidenti creati per priorita': " + JSON.stringify(incAll));
  const ilo = db.ilo_ai_analyses.aggregate([
    { $match: { created_at: { $gte: since } } },
    { $group: { _id: "$trigger", n: { $sum: 1 }, ev: { $avg: "$events_count" }, servers: { $addToSet: "$device_ip" }, risk: { $push: "$risk_level" } } },
  ]).toArray();
  print("iLO AI (30 gg):");
  ilo.forEach(g => {
    const r = {}; g.risk.forEach(x => r[x] = (r[x] || 0) + 1);
    print("  " + g._id + ": " + g.n + " (" + per(g.n) + "), server distinti " + g.servers.length + ", eventi medi " + (g.ev || 0).toFixed(0) + ", rischio " + JSON.stringify(r));
  });
  const dupIlo = db.ilo_ai_analyses.aggregate([
    { $match: { created_at: { $gte: since } } },
    { $group: { _id: { ip: "$device_ip", h: "$events_hash" }, n: { $sum: 1 } } }, { $match: { n: { $gt: 1 } } },
    { $group: { _id: null, repl: { $sum: { $subtract: ["$n", 1] } } } },
  ]).toArray();
  print("  analisi iLO ripetute con gli stessi eventi (evitabili con cache): " + (dupIlo[0] ? dupIlo[0].repl : 0));
  const port = db.port_ai_analyses.aggregate([{ $match: { created_at: { $gte: since } } }, { $group: { _id: "$kind", n: { $sum: 1 }, ports: { $avg: "$ports_analyzed" } } }]).toArray();
  print("AI porte (30 gg): " + JSON.stringify(port));
  const soc = db.ai_analyses.countDocuments({ $or: [{ created_at: { $gte: since } }, { timestamp: { $gte: since } }] });
  print("SOC AI (30 gg): " + soc + " (" + per(soc) + ")");
  print("feedback AI: " + db.ai_feedback.countDocuments({}) + " (utili " + db.ai_feedback.countDocuments({ correct: true }) + ")");
  const u = db.llm_usage.aggregate([
    { $group: { _id: { f: "$feature", m: "$model" }, n: { $sum: 1 }, tin: { $avg: "$input_tokens" }, tout: { $avg: "$output_tokens" }, err: { $sum: { $cond: ["$ok", 0, 1] } } } },
  ]).toArray();
  print("llm_usage (da A2, token medi per chiamata):");
  u.forEach(g => print("  " + g._id.f + " " + g._id.m + ": " + g.n + " chiamate, in " + (g.tin || 0).toFixed(0) + " / out " + (g.tout || 0).toFixed(0) + ", errori " + g.err));
})();
