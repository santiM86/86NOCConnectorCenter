"""Elenco dispositivi per il connettore (nocui-v5): token agent nell'header, sola lettura, solo il suo cliente."""
import logging
import re
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from database import db
from routes import devices as devices_route

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)
FIELDS = ("ip", "name", "status", "last_poll_at", "latency_ms", "device_type")


async def agent_principal(token: str) -> Optional[dict]:
    """Token agent (agent_tokens non revocato) o api_key del cliente -> principal legato al suo cliente."""
    if not token:
        return None
    doc = await db.agent_tokens.find_one({"token": token, "revoked": {"$ne": True}}, {"_id": 0, "client_id": 1, "agent_id": 1})
    if doc and doc.get("client_id"):
        return {"id": f"agent:{doc.get('agent_id') or '?'}", "role": "agent", "client_id": doc["client_id"]}
    c = await db.clients.find_one({"api_key": token}, {"_id": 0, "client_id": 1, "id": 1})
    cid = c and (c.get("client_id") or c.get("id"))
    return {"id": f"client-key:{cid}", "role": "agent", "client_id": cid} if cid else None


def _minimal(d) -> dict:
    return {"ip": d.ip_address, "name": d.name or d.hostname or "", "status": d.status,
            "last_poll_at": d.last_poll or d.last_seen_at or "", "latency_ms": d.ping_ms,
            "device_type": d.device_type or ""}


@router.get("/agent/devices")
async def agent_devices(request: Request, response: Response, page: int = Query(1, ge=1),
                        size: int = Query(200, ge=1, le=devices_route.DEVICES_PAGE_MAX),
                        x_agent_token: Optional[str] = Header(None)):
    if "token" in request.query_params:
        raise HTTPException(status_code=400, detail="Il token non va nell'indirizzo: usa l'header X-Agent-Token")
    principal = await agent_principal((x_agent_token or "").strip())
    if not principal:
        raise HTTPException(status_code=401, detail="Token agent mancante o revocato")
    rows = await devices_route.get_devices(response, client_id=principal["client_id"], page=page, size=size, q=None,
                                           status=None, device_type=None, vital=None, current_user=principal)
    total = int(response.headers.get("X-Total-Count") or 0)
    return {"items": [_minimal(d) for d in rows], "page": page, "size": size, "total": total,
            "pages": max(1, -(-total // size))}


_TOKEN_RE = re.compile(r"((?:token|api_key|key)=)[^&\s\"]+", re.I)


class MaskTokenFilter(logging.Filter):
    """Nei log di accesso il valore di ?token= / ?api_key= / ?key= diventa ***."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args and isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_RE.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _TOKEN_RE.sub(r"\1***", record.msg)
        return True


def install_log_masking() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, MaskTokenFilter) for f in lg.filters):
            lg.addFilter(MaskTokenFilter())
