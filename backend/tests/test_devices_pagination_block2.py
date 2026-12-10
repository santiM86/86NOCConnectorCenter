"""BLOCCO 2c: /api/devices paginato (default 100, max 500), filtri lato server, totale negli header.
Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_devices_pagination_block2.py"""
import asyncio
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from starlette.responses import Response  # noqa: E402

TDB = "argus_devices_page_test"
N = 230


async def call(fn, **kw):
    params = inspect.signature(fn).parameters
    args = {k: (v.default.default if hasattr(v.default, "default") else v.default)
            for k, v in params.items() if k not in ("response", "current_user")}
    args.update(kw)
    resp = Response()
    out = await fn(response=resp, current_user={"id": "u", "role": "admin"}, **args)
    return out, resp.headers


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    await client.drop_database(TDB)
    db = client[TDB]
    from routes import devices as rd
    rd.db = db
    await db.clients.insert_one({"id": "cp", "name": "Cliente Pagine"})
    await db.devices.insert_many([{
        "id": f"d{i:03d}", "client_id": "cp", "name": f"{'SRV' if i % 10 == 0 else 'PC'}-{i:03d}",
        "device_type": "server" if i % 10 == 0 else "workstation", "ip_address": f"10.1.{i // 250}.{i % 250 + 1}",
        "hostname": "", "location": "", "status": "active", "is_vital": i % 10 == 0, "created_at": "2026-12-01T00:00:00+00:00"} for i in range(N)])
    ok = 0
    items, h = await call(rd.get_devices, client_id="cp")
    assert len(items) == 100 and h["x-total-count"] == str(N) and h["x-total-pages"] == "3" and h["x-page-size"] == "100"
    names = [getattr(d, "name", None) or d["name"] for d in items]
    assert names == sorted(names, key=str.lower)
    ok += 1
    print("1. default 100 per pagina, totale e pagine negli header, ordine per nome OK")
    last, h = await call(rd.get_devices, client_id="cp", page=3)
    seen = set()
    for p in (1, 2, 3):
        its, _ = await call(rd.get_devices, client_id="cp", page=p)
        seen |= {getattr(d, "id", None) or d["id"] for d in its}
    assert len(last) == 30 and len(seen) == N
    big, h = await call(rd.get_devices, client_id="cp", size=500)
    assert len(big) == N and h["x-total-pages"] == "1"
    size_param = inspect.signature(rd.get_devices).parameters["size"].default
    assert any(getattr(m, "le", None) == 500 for m in size_param.metadata), "max 500"
    ok += 1
    print("2. pagine senza buchi né doppioni; size=500 ammesso, oltre 500 rifiutato (422) OK")
    srv, h = await call(rd.get_devices, client_id="cp", device_type="server", size=500)
    vit, _ = await call(rd.get_devices, client_id="cp", vital=True, size=500)
    qq, _ = await call(rd.get_devices, client_id="cp", q="srv-01", size=500)
    assert len(srv) == 23 and h["x-total-count"] == "23" and len(vit) == 23
    assert {getattr(d, "name", None) or d["name"] for d in qq} == {"SRV-010"} | {f"SRV-{i:03d}" for i in range(100, 200, 10) if "srv-01" in f"srv-{i:03d}"}
    ok += 1
    print("3. filtri lato server (tipo, vitali, ricerca) prima della pagina, totale coerente OK")
    await client.drop_database(TDB)
    print(f"PASS {ok}/3")


asyncio.run(main())
