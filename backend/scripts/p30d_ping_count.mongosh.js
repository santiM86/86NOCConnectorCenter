// P3.0-D SOLA LETTURA: dispositivi i cui ping vengono persi (record scritto da un agent diverso da quello attivo).
// Uso sul server:
//   cd /home/arslan/86NOCConnectorCenter/backend && set -a && . ./.env && set +a && mongosh "$MONGO_URL/$DB_NAME" --quiet --file scripts/p30d_ping_count.mongosh.js
(() => {
  const since = new Date(Date.now() - 10 * 60000).toISOString();
  const alive = {};
  db.managed_agents.find({ last_heartbeat_at: { $gte: since } }, { _id: 0, agent_id: 1, client_id: 1 })
    .forEach(a => (alive[a.client_id] = alive[a.client_id] || new Set()).add(a.agent_id));
  let tot = 0, lost = 0;
  const per = {};
  db.device_poll_status.find({ agent_id: { $exists: true } }, { _id: 0, client_id: 1, agent_id: 1, last_ping_at: 1 }).forEach(d => {
    const a = alive[d.client_id];
    if (!a) return;
    tot++;
    if (!a.has(d.agent_id) && String(d.last_ping_at || "") < since) { lost++; per[d.client_id] = (per[d.client_id] || 0) + 1; }
  });
  print("dispositivi di clienti con agent attivo: " + tot);
  print("con record di un ALTRO agent e ping fermo da >10 min (ping persi, E11000): " + lost);
  const names = {}; db.clients.find({}, { _id: 0, id: 1, name: 1 }).forEach(c => names[c.id] = c.name);
  Object.entries(per).sort((a, b) => b[1] - a[1]).slice(0, 15).forEach(([c, n]) => print(String(n).padStart(6) + "  " + (names[c] || c)));
})();
