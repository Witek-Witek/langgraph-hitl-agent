"""Background runs: graph execution decoupled from HTTP connections.

A run is an asyncio task owned by RunManager. Connections only observe it
through the event log and the live broadcaster.
"""
import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from server.events import Cancelled, Error, Interrupted, Token, _Event
from server.run_log import Broadcaster, RunConflict, RunLog
from server.translate import terminal_event, translate

log = logging.getLogger(__name__)

STATUS_BY_TERMINAL = {
    "done": "done",
    "gate": "waiting_gate",
    "error": "error",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
}

COALESCE_MS = 50
COALESCE_CHARS = 400

@dataclass(eq=False)
class RunHandle:
    run_id: str
    user_id: str
    thread_id: str
    key: str                                   # scoped checkpoint thread key
    seq: int = 0
    task: asyncio.Task | None = None
    stop_reason: str | None = None             # "cancelled" | "interrupted", set before task.cancel()
    text_buf: list[str] = field(default_factory=list)
    buf_since: float = 0.0
    db_ms: float = 0.0                         # time spent in log writes (for T-12)
    history_cutoff: int = 0                    # messages before this index predate the run
    closing: bool = False                      # graph finished or failed: no more cancellation


class RunManager:
    def __init__(self, graph, run_log: RunLog, broadcaster: Broadcaster):
        self._graph = graph
        self._log = run_log
        self._bus = broadcaster
        self._by_key: dict[str, RunHandle] = {}    # also keeps task references alive (GC)
        self._by_id: dict[str, RunHandle] = {}
        self._starting: dict[str, str] = {}        # key -> run_id, claimed while the DB insert is in flight

    # --- lifecycle ---------------------------------------------------------------

    async def start(self, *, user_id, thread_id, kind, graph_input, config, ctx, history_cutoff: int) -> str:
        key = config["configurable"]["thread_id"]
        if (h := self._by_key.get(key)) is not None:            # fast path
            raise RunConflict(h.run_id)
        if (pending := self._starting.get(key)) is not None:    # another request is mid-insert
            raise RunConflict(pending)

        run_id = str(uuid.uuid4())
        self._starting[key] = run_id                            # claim before the first await
        try:
            try:
                await self._log.create_run(run_id, user_id, thread_id, kind)
            except RunConflict as c:
                if c.active_run_id is None or self.is_active(c.active_run_id):
                    raise
                # Single process: a running row no task owns is an orphan.
                log.warning("stale running run %s taken over", c.active_run_id)
                await self._log.interrupt_stale(c.active_run_id)
                await self._log.create_run(run_id, user_id, thread_id, kind)

            handle = RunHandle(run_id=run_id, user_id=user_id, thread_id=thread_id, key=key,
                               history_cutoff=history_cutoff)
            self._by_key[key] = handle
            self._by_id[run_id] = handle
        finally:
            self._starting.pop(key, None)

        config = {**config, "metadata": {**config.get("metadata", {}), "run_id": run_id}}
        handle.task = asyncio.create_task(self._execute(handle, graph_input, config, ctx))
        return run_id

    def is_active(self, run_id: str) -> bool:
        return run_id in self._by_id

    def active_for(self, key: str) -> str | None:
        """run_id of the active run on this scoped thread key, if any."""
        h = self._by_key.get(key)
        return h.run_id if h else None

    def active_info(self, key: str) -> dict | None:
        h = self._by_key.get(key)
        return {"run_id": h.run_id, "history_cutoff": h.history_cutoff} if h else None

    def current_seq(self, run_id: str) -> int | None:
        h = self._by_id.get(run_id)
        return h.seq if h else None

    def cancel(self, run_id: str, user_id: str) -> bool:
        """True if an active run owned by user_id was cancelled."""
        h = self._by_id.get(run_id)
        if h is None or h.user_id != user_id or h.closing or h.task.done():
            return False
        h.stop_reason = "cancelled"
        h.task.cancel()
        return True

    async def shutdown(self) -> None:
        handles = list(self._by_id.values())
        for h in handles:
            if not h.closing:                               # closing runs finish on their own
                h.stop_reason = "interrupted"
                h.task.cancel()
        await asyncio.gather(*(h.task for h in handles), return_exceptions=True)

    # --- execution ---------------------------------------------------------------

    async def _execute(self, h: RunHandle, graph_input, config, ctx) -> None:
        terminal: _Event = Error(error="Unknown")          # fallback for non-Exception BaseException
        try:
            async for mode, payload in self._graph.astream(
                graph_input, config, context=ctx, stream_mode=["messages", "updates"]
            ):
                for event in translate(mode, payload):
                    await self._emit(h, event)
            h.closing = True                                # graph is done: a late cancel must not relabel it
            terminal = terminal_event(await self._graph.aget_state(config))
        except asyncio.CancelledError:
            terminal = Cancelled() if h.stop_reason == "cancelled" else Interrupted()
            raise                                           # finally still runs first
        except Exception as e:
            log.exception("run %s failed", h.run_id)
            terminal = Error(error=type(e).__name__)
        finally:
            await self._close_run(h, terminal)

    async def _close_run(self, h: RunHandle, terminal: _Event) -> None:
        """Flush text, write the terminal event, finalize the run, release readers."""
        h.closing = True                                    # error/cancel paths arrive here without it
        status = "error"
        try:
            status = STATUS_BY_TERMINAL.get(terminal.type, "error")
            await self._flush(h)
            await self._write(h, terminal)
            await asyncio.shield(self._log.finish_run(h.run_id, status, h.seq))
        except Exception:
            log.exception("could not finalize run %s", h.run_id)
        finally:
            self._bus.close(h.run_id)
            self._by_key.pop(h.key, None)
            self._by_id.pop(h.run_id, None)
            log.info("run %s %s: events=%d db_ms=%.0f", h.run_id, status, h.seq, h.db_ms)

    # --- emission ----------------------------------------------------------------

    async def _emit(self, h: RunHandle, event: _Event) -> None:
        """Coalesce tokens; any other event flushes pending text first to keep order."""
        if isinstance(event, Token):
            if not h.text_buf:
                h.buf_since = time.monotonic()
            h.text_buf.append(event.content)
            aged = (time.monotonic() - h.buf_since) * 1000 >= COALESCE_MS
            if aged or sum(map(len, h.text_buf)) >= COALESCE_CHARS:
                await self._flush(h)
            return
        await self._flush(h)
        await self._write(h, event)

    async def _flush(self, h: RunHandle) -> None:
        if h.text_buf:
            text = "".join(h.text_buf)
            h.text_buf = []
            await self._write(h, Token(content=text))

    async def _write(self, h: RunHandle, event: _Event) -> None:
        """Persist first, then publish. A failed write is published live, flagged."""
        h.seq += 1
        t0 = time.monotonic()
        try:
            await asyncio.shield(self._log.append(h.run_id, h.seq, event))
        except asyncio.CancelledError:
            self._bus.publish(h.run_id, h.seq, event)   # shielded write will land; keep live contiguous
            raise
        except Exception:
            log.exception("log write failed: run %s seq %d", h.run_id, h.seq)
            event = event.model_copy(update={"unpersisted": True})
        h.db_ms += (time.monotonic() - t0) * 1000
        self._bus.publish(h.run_id, h.seq, event)