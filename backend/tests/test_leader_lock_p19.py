import os as _os; _ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # radice del repo
"""P1.9 leader lock: con due istanze solo il leader avvia i loop. Esegui: cd /app/backend && set -a && . ./.env && set +a && python tests/test_leader_lock_p19.py"""
import asyncio
import sys
import time
import uuid

sys.path.insert(0, f"{_ROOT}/backend")
from database import db  # noqa: E402
import leader_lock  # noqa: E402

LOCK = f"test-leader-{uuid.uuid4().hex[:6]}"


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


def worker(name, clock, log):
    async def elected():
        log.append(("start", name))

    async def lost():
        log.append(("lost", name))
    return leader_lock.Leader(db, on_elected=elected, on_lost=lost, instance_id=name, lock_id=LOCK, clock=clock)


async def main():
    clock, log = Clock(), []
    a, b = worker("A", clock, log), worker("B", clock, log)
    ok = 0
    try:
        await a.tick()
        await b.tick()
        await asyncio.sleep(0)
        assert a.is_leader and not b.is_leader and log == [("start", "A")], log
        ok += 1
        print("1. due istanze: solo A diventa leader e avvia i loop OK")

        for _ in range(3):
            clock.t += leader_lock.RENEW_SECONDS
            await a.tick()
            await b.tick()
        await asyncio.sleep(0)
        assert a.is_leader and not b.is_leader and log == [("start", "A")], log
        ok += 1
        print("2. A rinnova ogni 30s: B resta in attesa, loop avviati una sola volta OK")

        clock.t += leader_lock.LEASE_SECONDS + 1  # A bloccato/morto: il lease scade
        await b.tick()
        await asyncio.sleep(0)
        assert b.is_leader and log[-1] == ("start", "B"), log
        await a.tick()
        assert not a.is_leader and log[-1] == ("lost", "A"), log
        ok += 1
        print("3. A smette di rinnovare → B subentra; A se ne accorge e si ferma OK")

        await b.release()
        await a.tick()
        await asyncio.sleep(0)
        assert a.is_leader and not b.is_leader, "lock rilasciato allo shutdown non preso subito"
        ok += 1
        print("4. B rilascia allo spegnimento → A subentra subito OK")

        class DownDB:
            class leader_locks:
                @staticmethod
                async def find_one_and_update(*a, **k):
                    raise ConnectionError("mongo giu'")
        a.db = DownDB()
        await a.tick()
        assert a.is_leader and log[-1] != ("lost", "A"), "un errore Mongo transitorio non deve far perdere la leadership"
        ok += 1
        print("5. MongoDB momentaneamente giu' → nessun cambio di leader OK")
    finally:
        await db.leader_locks.delete_many({"_id": LOCK})
    print(f"PASS {ok}/5")


asyncio.run(main())
