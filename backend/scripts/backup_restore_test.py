"""BLOCCO 0 prova di ripristino (a mano, una volta al mese).
Ripristina l'ultimo backup in argus_restore_test, confronta i conteggi delle collezioni principali con
produzione, poi cancella argus_restore_test. Produzione non viene toccata.
  cd /home/arslan/86NOCConnectorCenter/backend && venv/bin/python scripts/backup_restore_test.py
  ... --tutto            ripristina tutte le collezioni (serve spazio disco quanto il DB)
  ... --file PERCORSO    usa un backup specifico (es. scaricato dalla copia esterna)
"""
import argparse
import asyncio
import os
import sys
from pathlib import Path

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(BACKEND, ".env"))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import db_backup  # noqa: E402


async def main(full: bool, file: str) -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    r = await db_backup.restore_test(client[os.environ["DB_NAME"]], client, full=full, archive=Path(file) if file else None)
    print(f"backup: {r.get('file')}  durata {r['duration_s']} s")
    for row in r.get("rows") or []:
        print(f"  {row['coll']:24} produzione {row['prod']:>10}   backup {row['restored']:>10}")
    for p in r.get("problems") or []:
        print("  PROBLEMA:", p)
    print("RIUSCITA" if r["ok"] else f"FALLITA {r.get('error') or ''}")
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--tutto", action="store_true")
    a.add_argument("--file")
    x = a.parse_args()
    sys.exit(asyncio.run(main(x.tutto, x.file)))
