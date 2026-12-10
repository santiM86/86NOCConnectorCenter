import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.26 riquadro CONNETTORE = stesso stato sonda di Panoramica/TV. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_connector_tile_p126.py"""
import asyncio
import sys

sys.path.insert(0, f"{_ROOT}/backend")

ADMIN = {"id": "t", "email": "t@x", "role": "admin"}


async def main():
    from routes import overview as ov
    ov._overview_cache["data"] = None
    data = await ov.overview_data()
    diffs, n = [], 0
    for c in data.get("clients", []):
        v = await ov.get_client_vitals(c["id"], current_user=ADMIN)
        assert "connector_online" in v, "la pagina cliente non riceve lo stato sonda della Panoramica"
        if v["connector_online"] != c.get("connector_online"):
            diffs.append((c.get("name"), v["connector_online"], c.get("connector_online")))
        n += 1
    assert not diffs, diffs
    print(f"1. {n} clienti: stato sonda pagina cliente = Panoramica OK")
    print("PASS 1/1")


asyncio.run(main())
