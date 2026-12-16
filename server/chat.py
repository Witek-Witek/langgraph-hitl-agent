import os
import asyncio
import logging
import uuid

from fastapi import APIRouter, HTTPException, Request, Depends, Header
from fastapi.responses import JSONResponse
from langgraph.types import Command
from langchain_core.messages import HumanMessage, ToolMessage
from sse_starlette.sse import EventSourceResponse

from server.schemas import ChatRequest, ResumeRequest, FinishRequest
from context import RunContext
from llm import resolve_profile, public_profiles
from prompts import resolve_persona, public_personas
from auth import get_current_user
from server.scoping import scoped_thread_id
from server.events import CONTRACT_VERSION, TERMINAL_TYPES, Cancelled, Done, Error, Heartbeat, Hello, Interrupted, to_sse, to_payload
from server.translate import pending_kind, terminal_event, text_of
from server.run_log import CLOSED, OVERFLOW, RunConflict


log = logging.getLogger(__name__)
router = APIRouter()

SIDE_EFFECT_NODES = {"tools"}          # nodes that may perform side effects
HEARTBEAT_SEC = 15
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_NOT_FOUND = HTTPException(404, "Not found")
_BUSY = "Thread has an unfinished run. Use POST /threads/<thread_id>/finish or a new thread_id."
_TERMINAL_BY_STATUS = {
    "done": Done, "cancelled": Cancelled, "interrupted": Interrupted,
    "error": lambda: Error(error="Unknown"),
}


def _ctx(profile: str = "", persona: str = "") -> RunContext:
    return RunContext(profile=profile, persona=persona)


async def _thread_config(request: Request, user_id: str, thread_id: str,
                         ctx: RunContext | None = None) -> dict:
    """Identity → ownership → config. Only after this may the checkpoint be read."""
    if not await request.app.state.threads.owns(user_id, thread_id):
        raise _NOT_FOUND
    meta = {"user_id": user_id}
    if ctx is not None:
        meta |= {
            "profile": resolve_profile(ctx.profile),
            "persona": resolve_persona(ctx.persona),
            "profile_requested": ctx.profile or None,
        }
    return {
        "configurable": {"thread_id": scoped_thread_id(user_id, thread_id)},
        "metadata": meta,
    }


def _parse_last_event_id(raw: str | None) -> int:
    """SSE semantics: replay strictly after this id. Missing or invalid → from the start."""
    try:
        return max(int(raw), 0) if raw is not None else 0
    except ValueError:
        return 0


def _conflict(active_run_id: str | None) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": "A run is already active on this thread.", "active_run_id": active_run_id},
    )


def _active_run(request: Request, config: dict) -> str | None:
    return request.app.state.runs.active_for(config["configurable"]["thread_id"])


async def _stale(request: Request, user_id: str, thread_id: str, expected: str | None) -> JSONResponse | None:
    last = await request.app.state.run_log.latest_run(user_id, thread_id)
    latest_id = str(last["run_id"]) if last else None
    if expected != latest_id:
        return JSONResponse(status_code=409, content={
            "detail": "Thread changed since it was loaded.", "stale": True, "latest_run_id": latest_id,
        })
    return None


async def _start(request: Request, *, user_id: str, thread_id: str, kind: str,
                 graph_input, config: dict, ctx: RunContext, history_cutoff: int) -> JSONResponse:
    await request.app.state.threads.touch(user_id, thread_id)
    try:
        run_id = await request.app.state.runs.start(
            user_id=user_id, thread_id=thread_id, kind=kind,
            graph_input=graph_input, config=config, ctx=ctx, 
            history_cutoff=history_cutoff,
        )
    except RunConflict as c:
        return _conflict(c.active_run_id)
    return JSONResponse(status_code=202, content={"run_id": run_id})


async def _read_run(request: Request, run_id: str, run_row: dict, after: int):
    runs, bus, run_log = request.app.state.runs, request.app.state.broadcaster, request.app.state.run_log

    # 1. Subscribe FIRST (synchronous: no await between the check and the subscription).
    sub = bus.subscribe(run_id) if runs.is_active(run_id) else None
    next_item = None
    try:
        status = "running" if sub else run_row["status"]
        last_seq = runs.current_seq(run_id) if sub else run_row["last_seq"]
        yield to_sse(Hello(run_id=run_id, status=status, last_seq=last_seq or 0))

        # 2. Replay from the log.
        last = after
        async for seq, event in run_log.read_after(run_id, after):
            if await request.is_disconnected():
                return
            yield to_sse(event, seq)
            last = seq
            if event.type in TERMINAL_TYPES:
                return

        if sub is None:
            if run_row["status"] == "running":
                # Orphan: no task owns it, but the DB says running. Close it, then deliver that terminal.
                await run_log.interrupt_stale(run_id)
                async for seq, event in run_log.read_after(run_id, last):
                    yield to_sse(event, seq)
                    last = seq
                    if event.type in TERMINAL_TYPES:
                        return
            # Finished run whose terminal is missing from the log: close the stream anyway.
            factory = _TERMINAL_BY_STATUS.get(run_row["status"])
            if factory:
                yield to_sse(factory())                    # no id: not part of the log
            return

        # 3. Live, dropping anything the replay already delivered.
        next_item = asyncio.create_task(sub.queue.get())
        while True:
            done, _ = await asyncio.wait({next_item}, timeout=HEARTBEAT_SEC)
            if await request.is_disconnected():
                return
            if not done:
                yield to_sse(Heartbeat())
                continue
            item = next_item.result()
            if item is OVERFLOW or item is CLOSED:
                return                                     # client rejoins with Last-Event-ID
            next_item = asyncio.create_task(sub.queue.get())
            seq, event = item
            if seq <= last:
                continue
            yield to_sse(event, seq)
            last = seq
            if event.type in TERMINAL_TYPES:
                return
    finally:
        if next_item is not None:
            next_item.cancel()
        if sub is not None:
            bus.unsubscribe(run_id, sub)


@router.get("/runs/{run_id}/stream")
async def run_stream(
    request: Request,
    run_id: str,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    user_id: str = Depends(get_current_user),
) -> EventSourceResponse:
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise _NOT_FOUND
    run_row = await request.app.state.run_log.get_run(run_id, user_id)
    if run_row is None:
        raise _NOT_FOUND
    return EventSourceResponse(
        _read_run(request, run_id, run_row, _parse_last_event_id(last_event_id)),
        headers=SSE_HEADERS,
    )


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str, user_id: str = Depends(get_current_user)) -> JSONResponse:
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise _NOT_FOUND
    if request.app.state.runs.cancel(run_id, user_id):
        return JSONResponse(status_code=202, content={"run_id": run_id})
    row = await request.app.state.run_log.get_run(run_id, user_id)
    if row is None:
        raise _NOT_FOUND
    return JSONResponse(status_code=409, content={"detail": "Run already finished.", "status": row["status"]})


@router.post("/chat")
async def chat(request: Request, body: ChatRequest, user_id: str = Depends(get_current_user)) -> JSONResponse:
    ctx = _ctx(body.profile, body.persona)
    config = await _thread_config(request, user_id, body.thread_id, ctx)
    if (active := _active_run(request, config)) is not None:
        return _conflict(active)
    if (resp := await _stale(request, user_id, body.thread_id, body.expected_last_run_id)) is not None:
        return resp
    
    snap = await request.app.state.graph.aget_state(config)
    kind = pending_kind(snap)
    if kind == "gate":
        raise HTTPException(409, "Thread is waiting for a decision — use /resume.")
    if kind == "execution":
        raise HTTPException(409, _BUSY)
    
    cutoff = len(snap.values.get("messages", [])) + 1        # +1: the user's message is shown from history
    return await _start(request, user_id=user_id, thread_id=body.thread_id, kind="message",
                        graph_input={"messages": [HumanMessage(content=body.message)]},
                        config=config, ctx=ctx, history_cutoff=cutoff)


@router.post("/threads/{thread_id}/resume")
async def resume(request: Request, thread_id: str, body: ResumeRequest,
                 user_id: str = Depends(get_current_user)) -> JSONResponse:
    ctx = _ctx(body.profile, body.persona)
    config = await _thread_config(request, user_id, thread_id, ctx)

    if (active := _active_run(request, config)) is not None:
        return _conflict(active)
    if (resp := await _stale(request, user_id, thread_id, body.expected_last_run_id)) is not None:
        return resp
    
    snap = await request.app.state.graph.aget_state(config)
    if pending_kind(snap) != "gate":
        raise HTTPException(409, "Thread is not waiting for a decision.")

    cutoff = len(snap.values.get("messages", []))
    return await _start(request, user_id=user_id, thread_id=thread_id, kind="resume",
                        graph_input=Command(resume={"action": body.action, "note": body.note}),
                        config=config, ctx=ctx, history_cutoff=cutoff)


@router.post("/threads/{thread_id}/finish")
async def finish(request: Request, thread_id: str, body: FinishRequest,
                 user_id: str = Depends(get_current_user)) -> JSONResponse:
    ctx = _ctx(body.profile, body.persona)
    config = await _thread_config(request, user_id, thread_id, ctx)
    
    if (active := _active_run(request, config)) is not None:
        return _conflict(active)
    if (resp := await _stale(request, user_id, thread_id, body.expected_last_run_id)) is not None:
        return resp
    
    snap = await request.app.state.graph.aget_state(config)
    if pending_kind(snap) != "execution":
        raise HTTPException(409, "Thread has no interrupted run to finish.")

    cutoff = len(snap.values.get("messages", []))
    return await _start(request, user_id=user_id, thread_id=thread_id, kind="finish",
                        graph_input=None, config=config, ctx=ctx, history_cutoff=cutoff)


@router.get("/threads/{thread_id}/state")
async def get_thread_state(request: Request, thread_id: str, user_id: str = Depends(get_current_user)):
    config = await _thread_config(request, user_id, thread_id)
    snap = await request.app.state.graph.aget_state(config)
    kind = pending_kind(snap)
    pending = list(snap.next)
    last = await request.app.state.run_log.latest_run(user_id, thread_id)   
    info = request.app.state.runs.active_info(config["configurable"]["thread_id"]) 
    return {
        "thread_id": thread_id,
        "pending_kind": kind,                                    # None | "gate" | "execution"
        "pending_node": pending[0] if pending else None, 
        "side_effects_possible": bool(set(pending) & SIDE_EFFECT_NODES),
        "next": pending,
        "gate": to_payload(terminal_event(snap)) if kind == "gate" else None,
        "active_run_id": info["run_id"] if info else None,
        "history_cutoff": info["history_cutoff"] if info else None,
        "last_run": {"run_id": str(last["run_id"]), "status": last["status"]} if last else None,
    }


@router.get("/threads/{thread_id}/history")
async def get_history(request: Request, thread_id: str, user_id: str = Depends(get_current_user)):
    config = await _thread_config(request, user_id, thread_id)
    snap = await request.app.state.graph.aget_state(config)
    messages = snap.values.get("messages", [])

    # Args live in AIMessage.tool_calls, results in ToolMessage — parse them by id.
    call_args = {
        call["id"]: call.get("args", {})
        for m in messages
        for call in (getattr(m, "tool_calls", None) or [])
    }

    out = []
    for m in messages:
        item = {"msg_id": m.id, "role": m.type, "content": text_of(m.content)}
        if isinstance(m, ToolMessage):
            item |= {
                "id": m.tool_call_id,
                "name": m.name,
                "status": getattr(m, "status", None),
                "args": call_args.get(m.tool_call_id, {}),
            }
        out.append(item)

    return {"thread_id": thread_id, "messages": out}


@router.get("/config/options")
async def config_options(user_id: str = Depends(get_current_user)):
    """Choices available to the client + contract version."""
    return {
        "contract_version": CONTRACT_VERSION,
        "profiles": public_profiles(),
        "personas": public_personas(),
        "defaults": {
            "profile": os.environ.get("LLM_DEFAULT_PROFILE", ""),
            "persona": os.environ.get("LLM_DEFAULT_PERSONA", ""),
        },
    }