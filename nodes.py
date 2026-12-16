import json

from langgraph.types import interrupt
from langchain_core.messages import SystemMessage, AIMessage, ToolMessage
from langgraph.runtime import Runtime

from state import AgentState, RouteLabel
from llm import get_profile_llm, get_role_llm
from tools import TOOLS, SENSITIVE
from context import RunContext
from prompts import compose_system, today


_LABELS = ("simple", "complex")
_DEFAULT_LABEL = "complex"


def _coerce_decision(decision) -> dict:
    """The resume value may be a dict (API), a JSON string (Studio) or a bare action."""
    if isinstance(decision, dict):
        return decision
    if isinstance(decision, str):
        try:
            parsed = json.loads(decision)
        except (json.JSONDecodeError, ValueError):
            return {"action": decision.strip()}        # also accept a bare "approve"
        return parsed if isinstance(parsed, dict) else {"action": str(parsed)}
    return {}                                           # None/other → reject (fail-safe)


def _normalize(text: str) -> RouteLabel:
    label = text.strip().lower().strip(".,:;!?\"'`*")
    return label if label in _LABELS else _DEFAULT_LABEL


def _describe_calls(tool_calls) -> list[dict]:
    """Human-readable description of the batch — no side effects."""
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "args": c.get("args", {}),
            "sensitive": c["name"] in SENSITIVE,
        }
        for c in tool_calls
    ]


CLASSIFY_SYSTEM = (
    "Classify the user's question. Reply with EXACTLY one word:\n"
    "simple  — a simple factual question that can be answered in 1-2 sentences "
    "and needs no data beyond the model's own knowledge\n"
    "complex — needs explanation, comparison, several steps or structure, "
    "or needs data beyond the model's knowledge (current time, saving, files)\n"
    "No other text."
)


async def classify(state: AgentState) -> dict:
    """No run context — the classifier is the operator's choice, not the user's."""
    last = state["messages"][-1]
    raw = await get_role_llm("classifier").ainvoke(
        [SystemMessage(content=CLASSIFY_SYSTEM), last]
    )
    return {"route": _normalize(str(raw.content)), "tool_iterations": 0}   # new turn: reset the counter


async def assistant(state: AgentState, runtime: Runtime[RunContext]) -> dict:
    ctx = runtime.context
    system = compose_system(ctx.persona, {"date": today()})
    model = get_profile_llm(ctx.profile).bind_tools(TOOLS)   # option: bind_tools(TOOLS, strict=True)
    response = await model.ainvoke(
        [SystemMessage(content=system), *state["messages"]]
    )
    return {
        "messages": [response],
        "tool_iterations": state.get("tool_iterations", 0) + 1,
    }


def tool_gate(state: AgentState) -> dict:
    # ⚠ NO side effects before interrupt() — on resume the node runs again FROM THE START
    calls = state["messages"][-1].tool_calls
    payload = {
        "question": "Approve these tool calls with side effects?",
        "calls": _describe_calls(calls),
    }
    decision = interrupt(payload)
    data = _coerce_decision(decision)          # normalize the resume value type
    return {"gate_decision": "approve" if data.get("action") == "approve" else "reject"}


def deny(state: AgentState, reason: str = "policy") -> dict:
    """Close every tool call with a synthetic ToolMessage — history must stay valid."""
    last = state["messages"][-1]
    note = {
        "policy": "Rejected by the user — the tool was not called.",
        "cap": "Tool iteration limit reached.",
    }[reason]
    denials = [
        ToolMessage(content=note, tool_call_id=c["id"], name=c["name"], status="error")
        for c in last.tool_calls
    ]
    return {"messages": denials + [AIMessage(content=note)]}


async def respond_simple(state: AgentState, runtime: Runtime[RunContext]) -> dict:
    ctx = runtime.context
    system = compose_system(ctx.persona, {"date": today()})
    response = await get_profile_llm(ctx.profile).ainvoke(
        [SystemMessage(content=system), *state["messages"]]
    )
    return {"messages": [response]}
