import asyncio

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from context import RunContext


def _extract_gate_payload(snap) -> dict:
    interrupts = getattr(snap, "interrupts", ())
    if interrupts:
        return interrupts[0].value          # StateSnapshot.interrupts[].value (verified in the API reference)
    return {}


def _format_calls(payload: dict) -> str:
    lines = []
    for c in payload.get("calls", []):
        mark = "⚠" if c.get("sensitive") else " "
        lines.append(f"  {mark} {c['name']}({_short_args(c.get('args', {}))})")
    return "\n".join(lines)


def _short_args(args: dict, limit: int = 120) -> str:
    parts = []
    for k, v in args.items():
        text = str(v)
        if len(text) > limit:
            text = text[:limit] + f"… (+{len(str(v)) - limit} chars)"
        parts.append(f"{k}={text!r}")
    return ", ".join(parts)


async def _drain_gate(graph, config, ctx: RunContext) -> None:
    """While the graph is paused at the gate, ask for a decision and resume until the turn ends."""
    while True:
        snap = await graph.aget_state(config)
        if not snap.next:                       # nothing pending → turn finished
            return
        if not getattr(snap, "interrupts", ()):
            print(f"\n[interrupted run] pending: {list(snap.next)} — rerun the thread to finish it.")
            return

        payload = _extract_gate_payload(snap)
        print(f"\n[GATE] {payload.get('question', 'Decision required')}")
        print(_format_calls(payload))

        choice = input("  [a]pprove / [r]eject: ").strip().lower()
        decision = {"action": "approve"} if choice == "a" else {"action": "reject"}

        try:
            result = await graph.ainvoke(Command(resume=decision), config, context=ctx)
        except Exception as e:
            print(f"Resume error: {type(e).__name__}: {e}")
            return

        print(f"[gate={result.get('gate_decision')}] "
              f"[iter={result.get('tool_iterations')}]")
        print(result["messages"][-1].content)


async def repl(graph, config, ctx: RunContext) -> None:
    thread_id = config["configurable"]["thread_id"]
    print(f"Thread: {thread_id}. Type a message; exit/quit/empty line ends.")

    while True:
        try:
            text = input("> ").strip()
        except (KeyboardInterrupt, EOFError):
            print()
            break

        if text in ("", "exit", "quit"):
            break

        try:
            result = await graph.ainvoke({"messages": [HumanMessage(content=text)]}, config, context=ctx)
        except Exception as e:
            print(f"Turn error: {type(e).__name__}: {e}")
            continue

        print(f"[route={result['route']}]")
        print(result["messages"][-1].content)

        await _drain_gate(graph, config, ctx)
    try:
        snap = await graph.aget_state(config)
        msgs = snap.values.get("messages", [])
        turns = sum(1 for m in msgs if m.type == "human")
        print(f"\nThread {thread_id}: {len(msgs)} messages, {turns} turns.")
    except (asyncio.CancelledError, KeyboardInterrupt):
        print("\nInterrupted.")