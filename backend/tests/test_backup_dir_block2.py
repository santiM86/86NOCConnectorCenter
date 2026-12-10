"""BLOCCO 2 (correzione): cartella backup dalla pagina. chmod solo su cartella nuova; rifiuta percorsi di sistema,
home e progetto (ok <progetto>/backups).
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_backup_dir_block2.py"""
import asyncio
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi import HTTPException  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

from routes import backup_settings as bs  # noqa: E402

ADMIN = {"id": "a", "email": "a@x.it", "role": "admin"}


class Req:
    def __init__(self, b):
        self.b = b

    async def json(self):
        return self.b


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    bs.db = client["argus_bkdir_test"]
    tmp = Path(tempfile.mkdtemp(prefix="argus-bkdir-"))
    ok = 0
    existing = tmp / "esistente"
    existing.mkdir()
    os.chmod(existing, 0o755)
    r = await bs.save_settings(Req({"dir": str(existing)}), ADMIN)
    assert r["dir"] == str(existing) and stat.S_IMODE(existing.stat().st_mode) == 0o755
    ok += 1
    print("1. cartella esistente accettata, permessi NON cambiati (755) OK")
    new = tmp / "nuova" / "bk"
    await bs.save_settings(Req({"dir": str(new)}), ADMIN)
    assert new.is_dir() and stat.S_IMODE(new.stat().st_mode) == 0o700
    ok += 1
    print("2. cartella nuova creata con 700 OK")
    bad = ["/", "/etc", "/home", "/var", "/tmp", str(Path.home()), str(bs.PROJECT_DIR), str(bs.PROJECT_DIR / "backend"),
           str(bs.PROJECT_DIR / "backend" / "x"), str(bs.PROJECT_DIR / "frontend" / "src"), "relativa/bk", "/srv/../etc/x"]
    for d in bad:
        try:
            await bs.save_settings(Req({"dir": d}), ADMIN)
            raise AssertionError(f"accettata: {d}")
        except HTTPException as e:
            assert e.status_code == 422, (d, e.detail)
    ok += 1
    print("3. rifiutati percorsi di sistema, home, progetto e sue sottocartelle di codice OK")
    pb = bs.PROJECT_DIR / "backups"
    existed = pb.exists()
    r = await bs.save_settings(Req({"dir": str(pb)}), ADMIN)
    assert r["dir"] == str(pb)
    if not existed:
        shutil.rmtree(pb)
    ok += 1
    print("4. <progetto>/backups ammessa OK")
    await client.drop_database("argus_bkdir_test")
    shutil.rmtree(tmp)
    print(f"PASS {ok}/4")


asyncio.run(main())
