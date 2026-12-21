"""Optional LangGraph bridge. The host binds authorized callbacks and a tenant-scoped checkpointer."""

import re
from collections.abc import Callable, Mapping
from typing import TypedDict
from uuid import UUID


class Ticket(TypedDict):
    idempotency_key: str


class RunState(Ticket, total=False):
    run_id: str
    status: str


TERMINAL = {"completed", "failed", "cancelled"}


def build_graph(submit: Callable[[str], str], read: Callable[[str], Mapping], *, checkpointer):
    """Bind one immutable workflow and one principal. Resume only requests a fresh status read."""
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import interrupt

    if checkpointer is None or isinstance(checkpointer, bool):
        raise ValueError("An explicit scoped checkpointer is required")

    def dispatch(state: Ticket):
        key = state["idempotency_key"]
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,100}", key):
            raise ValueError("A stable idempotency key is required")
        return {"run_id": str(UUID(submit(key)))}

    def inspect_run(state: RunState):
        row = read(state["run_id"])
        if row["id"] != state["run_id"] or row["status"] not in TERMINAL | {
            "queued",
            "running",
            "waiting_approval",
        }:
            raise ValueError("Invalid workflow response")
        return {"status": row["status"]}

    def wait(state: RunState):
        interrupt({"run_id": state["run_id"], "status": state["status"]})
        return {}

    graph = StateGraph(RunState, input_schema=Ticket)
    graph.add_node("submit", dispatch)
    graph.add_node("inspect", inspect_run)
    graph.add_node("wait", wait)
    graph.add_edge(START, "submit")
    graph.add_edge("submit", "inspect")
    graph.add_conditional_edges("inspect", lambda s: END if s["status"] in TERMINAL else "wait")
    graph.add_edge("wait", "inspect")
    return graph.compile(checkpointer=checkpointer)
