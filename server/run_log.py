"""Persistent run registry, event log and in-process live fan-out.

This module is the only writer of the `runs` and `run_events` tables.
"""
import asyncio
from collections import defaultdict
from dataclasses import dataclass, field

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from server.events import EventAdapter, _Event, to_payload

REPLAY_BATCH = 500
QUEUE_MAX = 1000

OVERFLOW = object()   # sentinel: subscriber was too slow and has been dropped
CLOSED = object()     # sentinel: run finished, no more live events


class RunConflict(Exception):
    """A run is already active for this thread."""

    def __init__(self, active_run_id: str | None):
        super().__init__(active_run_id)
        self.active_run_id = active_run_id


# --- Persistence ----------------------------------------------------------------

class RunLog:
    def __init__(self, pool):
        self._pool = pool

    async def create_run(self, run_id: str, user_id: str, thread_id: str, kind: str) -> None:
        """Insert a running run. The partial unique index enforces one running run per thread."""
        try:
            async with self._pool.connection() as conn:
                await conn.execute(
                    "insert into runs (run_id, user_id, thread_id, kind) values (%s, %s, %s, %s)",
                    (run_id, user_id, thread_id, kind),
                )
        except UniqueViolation:
            active = await self.active_run(user_id, thread_id)
            raise RunConflict(str(active["run_id"]) if active else None) from None

    async def append(self, run_id: str, seq: int, event: _Event) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "insert into run_events (run_id, seq, event_type, payload) values (%s, %s, %s, %s)",
                (run_id, seq, event.type, Jsonb(to_payload(event))),
            )

    async def finish_run(self, run_id: str, status: str, last_seq: int) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "update runs set status = %s, last_seq = %s, finished_at = now() where run_id = %s",
                (status, last_seq, run_id),
            )

    async def get_run(self, run_id: str, user_id: str) -> dict | None:
        """Ownership-filtered lookup: another user's run is indistinguishable from a missing one."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select run_id, thread_id, kind, status, last_seq from runs "
                "where run_id = %s and user_id = %s",
                (run_id, user_id),
            )
            return await cur.fetchone()

    async def active_run(self, user_id: str, thread_id: str) -> dict | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select run_id, status, last_seq from runs "
                "where user_id = %s and thread_id = %s and status = 'running'",
                (user_id, thread_id),
            )
            return await cur.fetchone()

    async def latest_run(self, user_id: str, thread_id: str) -> dict | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select run_id, status, last_seq from runs "
                "where user_id = %s and thread_id = %s order by created_at desc limit 1",
                (user_id, thread_id),
            )
            return await cur.fetchone()

    async def read_after(self, run_id: str, after: int):
        """Yield (seq, event) with seq > after, in order, in batches. Validates stored payloads."""
        while True:
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    "select seq, event_type, payload from run_events "
                    "where run_id = %s and seq > %s order by seq limit %s",
                    (run_id, after, REPLAY_BATCH),
                )
                rows = await cur.fetchall()
            for row in rows:
                yield row["seq"], EventAdapter.validate_python({"type": row["event_type"], **row["payload"]})
                after = row["seq"]
            if len(rows) < REPLAY_BATCH:
                return

    async def interrupt_stale(self, run_id: str) -> bool:
        """Close a run that no task owns. No-op (False) if it is no longer `running`."""
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "select coalesce(max(seq), 0) + 1 as next from run_events where run_id = %s", (run_id,)
            )
            nxt = (await cur.fetchone())["next"]
            cur = await conn.execute(
                "update runs set status = 'interrupted', last_seq = %s, finished_at = now() "
                "where run_id = %s and status = 'running' returning run_id",
                (nxt, run_id),
            )
            if await cur.fetchone() is None:
                return False                                # already finalized: leave the log alone
            await conn.execute(
                "insert into run_events (run_id, seq, event_type, payload) values (%s, %s, %s, %s) "
                "on conflict do nothing",
                (run_id, nxt, "interrupted", Jsonb({})),
            )
            return True

    async def recover_interrupted(self) -> list[str]:
        """At startup no task owns any run: close every run still marked running."""
        async with self._pool.connection() as conn:
            cur = await conn.execute("select run_id from runs where status = 'running'")
            stale = [str(r["run_id"]) for r in await cur.fetchall()]
        for run_id in stale:
            await self.interrupt_stale(run_id)
        return stale


# --- Live fan-out ---------------------------------------------------------------

@dataclass(eq=False)
class Subscriber:
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=QUEUE_MAX))


class Broadcaster:
    """In-process fan-out of (seq, event) to live readers of a run. Never blocks the producer."""

    def __init__(self):
        self._subs: dict[str, set[Subscriber]] = defaultdict(set)

    def subscribe(self, run_id: str) -> Subscriber:
        sub = Subscriber()
        self._subs[run_id].add(sub)
        return sub

    def unsubscribe(self, run_id: str, sub: Subscriber) -> None:
        subs = self._subs.get(run_id)
        if subs is not None:
            subs.discard(sub)
            if not subs:
                del self._subs[run_id]

    def publish(self, run_id: str, seq: int, event: _Event) -> None:
        for sub in list(self._subs.get(run_id, ())):
            self._offer(run_id, sub, (seq, event))

    def close(self, run_id: str) -> None:
        for sub in list(self._subs.get(run_id, ())):
            self._offer(run_id, sub, CLOSED)
        self._subs.pop(run_id, None)

    def _offer(self, run_id: str, sub: Subscriber, item) -> None:
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            # Slow reader: drop its backlog, signal overflow, detach. It will rejoin
            # with Last-Event-ID and replay the gap from the database.
            while not sub.queue.empty():
                sub.queue.get_nowait()
            sub.queue.put_nowait(OVERFLOW)
            self.unsubscribe(run_id, sub)