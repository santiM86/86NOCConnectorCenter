"""Leader lock MongoDB (P1.9): con piu' worker Gunicorn solo il leader esegue i loop in background.

Lease su db.leader_locks (_id univoco), rinnovato ogni RENEW_SECONDS; se il leader smette di
rinnovare per LEASE_SECONDS un altro worker subentra. Un leader che scopre di aver perso il lock
chiama on_lost (default: esce, Gunicorn/systemd riavvia il worker come follower).
"""
import asyncio
import logging
import os
import socket
import time
import uuid

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger("leader_lock")

LOCK_ID = "background_jobs"
RENEW_SECONDS = 30
LEASE_SECONDS = 90
INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


async def _exit_for_restart():
    logger.critical("[leader] leadership persa (altro worker ha preso il lock): esco per riavvio come follower")
    os._exit(3)


class Leader:
    def __init__(self, db, on_elected, on_lost=_exit_for_restart, instance_id=INSTANCE_ID,
                 lock_id=LOCK_ID, clock=time.time):
        self.db, self.on_elected, self.on_lost = db, on_elected, on_lost
        self.instance_id, self.lock_id, self.clock = instance_id, lock_id, clock
        self.is_leader = False

    async def _try_acquire(self) -> bool:
        now = self.clock()
        try:
            doc = await self.db.leader_locks.find_one_and_update(
                {"_id": self.lock_id, "$or": [{"owner": self.instance_id}, {"expires_at": {"$lt": now}}]},
                {"$set": {"owner": self.instance_id, "expires_at": now + LEASE_SECONDS, "renewed_at": now}},
                upsert=True, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:
            return False  # lock valido di un altro worker
        return bool(doc) and doc.get("owner") == self.instance_id

    async def tick(self) -> None:
        try:
            got = await self._try_acquire()
        except Exception as e:  # noqa: BLE001
            logger.warning("[leader] rinnovo lock fallito (MongoDB?): %s — stato invariato", e)
            return
        if got and not self.is_leader:
            self.is_leader = True
            logger.info("[leader] %s eletto leader: avvio i loop in background", self.instance_id)
            asyncio.create_task(self.on_elected())
        elif not got and self.is_leader:
            self.is_leader = False
            await self.on_lost()

    async def run(self) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(RENEW_SECONDS)

    async def release(self) -> None:
        if not self.is_leader:
            return
        self.is_leader = False
        try:
            await self.db.leader_locks.update_one({"_id": self.lock_id, "owner": self.instance_id},
                                                  {"$set": {"expires_at": 0}})
        except Exception:  # noqa: BLE001
            pass
