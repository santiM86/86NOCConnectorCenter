"""Compatibilita' con il vecchio timer systemd: se il backup e' attivo da Impostazioni > Backup non fa nulla."""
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
    if (await db_backup.load_settings(db)).get("enabled"):
        print("Backup pianificato da ARGUS (Impostazioni > Backup): niente da fare")  # vecchio timer systemd innocuo
        return 0
    r = await db_backup.run_locked(db, "backup")
    if r is None:
        print("Backup gia' in corso")
        return 0
    if r["ok"]:
        print(f"OK {r['file']} {db_backup.human(r['size_bytes'])} in {r['duration_s']} s" + (f" | AVVISO: {r['warning']}" if r["warning"] else ""))
        return 0
    print(f"ERRORE: {r['error']}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
