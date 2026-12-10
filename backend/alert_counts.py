"""BLOCCO 1d: UNA sola funzione di conteggio alert per Panoramica, pagina cliente, TV e Telegram.
Regole: stato esatto (default 'active'; 'acknowledged' e 'resolved' non contano), un alert = un id
(documenti con lo stesso id contati una volta; senza id contati per _id), severita' in minuscolo
(sconosciute/null -> 'low'), nessun filtro vitale/dispositivo."""
from typing import Iterable, Optional

SEVERITIES = ("critical", "high", "medium", "low")


def empty() -> dict:
    return {"critical": 0, "high": 0, "medium": 0, "low": 0, "total": 0}


async def counts_by_client(db, client_ids: Optional[Iterable[str]] = None, status: str = "active") -> dict:
    """{client_id: {critical, high, medium, low, total}}."""
    match: dict = {"status": status}
    if client_ids is not None:
        match["client_id"] = {"$in": list(client_ids)}
    sev = {"$toLower": {"$ifNull": ["$severity", "low"]}}
    out: dict = {}
    async for r in db.alerts.aggregate([
        {"$match": match},
        {"$group": {"_id": {"c": "$client_id", "k": {"$ifNull": ["$id", "$_id"]}}, "s": {"$first": sev}}},
        {"$group": {"_id": {"c": "$_id.c", "s": "$s"}, "n": {"$sum": 1}}},
    ], allowDiskUse=True):
        c = out.setdefault(r["_id"].get("c"), empty())
        s = r["_id"].get("s")
        c[s if s in SEVERITIES else "low"] += r["n"]
        c["total"] += r["n"]
    return out


async def counts_for_client(db, client_id: str, status: str = "active") -> dict:
    return (await counts_by_client(db, [client_id], status)).get(client_id, empty())


def totals(by_client: dict) -> dict:
    t = empty()
    for v in by_client.values():
        for k in t:
            t[k] += v.get(k, 0)
    return t
