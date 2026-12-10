"""BLOCCO 0 backup notturno MongoDB (lanciato dal timer systemd alle 02:30).
  cd /home/arslan/86NOCConnectorCenter/backend && venv/bin/python scripts/backup_mongo.py
"""
import asyncio
import os
import sys

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(BACKEND, ".env"))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import db_backup  # noqa: E402


async def main() -> int:
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    r = await db_backup.run_backup(db)
    if r["ok"]:
        print(f"OK {r['file']} {db_backup.human(r['size_bytes'])} in {r['duration_s']} s" + (f" | AVVISO: {r['warning']}" if r["warning"] else ""))
        return 0
    print(f"ERRORE: {r['error']}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
