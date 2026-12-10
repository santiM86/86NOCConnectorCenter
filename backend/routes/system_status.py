"""BLOCCO 0 Stato sistema (solo admin): esito backup MongoDB e prova di ripristino."""
from fastapi import APIRouter, Depends, HTTPException

import db_backup
from database import db
from deps import get_current_user

router = APIRouter(prefix="/api/admin/system", tags=["system-status"])


@router.get("/backup")
async def backup_status(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=403, detail="Solo admin")
    return await db_backup.status(db)
