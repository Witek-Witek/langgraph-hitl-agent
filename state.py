from typing import Annotated, Literal, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

RouteLabel = Literal["simple", "complex"]
GateDecision = Literal["approve", "reject"]

class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    route: RouteLabel | None             # set by classify, read by route_after_classify
    gate_decision: GateDecision | None   # set by tool_gate, read by route_after_gate
    tool_iterations: int                 # ReAct loop iteration counter

