"""P3.0-B0 applicazione graduale della conservazione. Da lanciare A MANO, in orario serale.

Senza --apply conta e basta. Ordine: collezioni piccole prima, grandi dopo (o una sola con --solo).
Per ogni collezione: 1) toglie il TTL inattivo (campo testo) e crea il TTL su expire_at
2) cancella a lotti i documenti vecchi senza expire_at. Alla fine: alert risolti oltre 12 mesi.

Uso sul server:
  cd /home/arslan/86NOCConnectorCenter/backend
  venv/bin/python scripts/b0_retention_apply.py                       # prova
  venv/bin/python scripts/b0_retention_apply.py --solo audit_logs --apply
  venv/bin/python scripts/b0_retention_apply.py --solo sys_metrics_history --apply --max 2000000
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import retention  # noqa: E402


async def _mb(db, coll):
    s = await db.command("collStats", coll)
    return s.get("count", 0), (s.get("size", 0) + s.get("totalIndexSize", 0)) / 1e6, s.get("freeStorageSize", 0) / 1e6


async def run(db, colls, apply, max_docs, batch, pause, alerts):
    tot = 0.0
    todo = [(c, retention.legacy_query(c)) for c in colls]
    if alerts:
        todo.append(("alerts", retention.resolved_alerts_query()))
    print(f"{'collezione':22} {'doc':>11} {'da cancellare':>14} {'~MB':>8}  azioni indici")
    for c, q in todo:
        count, mb, _ = await _mb(db, c)
        n = await db[c].count_documents(q)
        est = n / count * mb if count else 0
        acts = await retention.fix_indexes(db, c, apply) if c in retention.RETENTION_DAYS else []
        print(f"{c:22} {count:>11} {n:>14} {est:>8.0f}  {', '.join(acts) or '-'}")
        tot += est
        if apply and n:
            deleted = await retention.purge_batches(db, c, q, batch=batch, max_docs=max_docs, pause=pause)
            count2, mb2, free2 = await _mb(db, c)
            print(f"   cancellati {deleted}; ora {count2} doc, {mb2:.0f} MB; spazio riutilizzabile {free2:.0f} MB")
    print(f"TOTALE stimato liberabile: {tot:.0f} MB" + ("" if apply else "  (PROVA: nulla e' stato modificato)"))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true")
    p.add_argument("--solo", choices=list(retention.RETENTION_DAYS) + ["alerts"])
    p.add_argument("--max", type=int, default=500_000, help="massimo documenti cancellati per collezione")
    p.add_argument("--batch", type=int, default=5000)
    p.add_argument("--pausa", type=float, default=0.5)
    a = p.parse_args()
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    colls = [a.solo] if a.solo in retention.RETENTION_DAYS else ([] if a.solo else list(retention.RETENTION_DAYS))
    asyncio.run(run(db, colls, a.apply, a.max, a.batch, a.pausa, alerts=a.solo in (None, "alerts")))


if __name__ == "__main__":
    main()
