"""Exercise checkpoints against a real, approval-gated workflow and worker."""

import os
from uuid import uuid4

from e2e_support import Services, eventually, require


def main():
    for key in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
        os.environ[key] = "false"
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from agentic.langgraph_adapter import build_graph

    with Services() as services:
        requests = []

        def submit(key):
            requests.append(key)
            return services.submit(
                "Calculate 2+4",
                idempotency_key=key,
                steps=[
                    {
                        "id": "calc",
                        "tool": "math.calculate",
                        "args": {"expression": "2+4"},
                        "approval_required": True,
                    }
                ],
            )

        graph = build_graph(submit, services.state, checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": str(uuid4())}}
        first = graph.invoke({"idempotency_key": "approval"}, config)
        run_id = first["run_id"]
        require(first.get("__interrupt__"), "Unfinished workflows must interrupt")
        eventually(lambda: services.state(run_id)["status"] == "waiting_approval")
        pending = graph.invoke(Command(resume=True), config)
        require(pending["status"] == "waiting_approval", "Resuming must never approve")
        services.request(
            "POST", f"/workflows/{run_id}/approve/calc", token=services.approver, data={"approved": True}
        )
        services.finish(run_id)
        done = graph.invoke(Command(resume=True), config)
        require(
            done["status"] == "completed" and requests == ["approval"], "Duplicate dispatch or wrong state"
        )
        require(set(done) == {"idempotency_key", "run_id", "status"}, "Unexpected persisted fields")
        print("LangGraph approval, resume and single submission passed")


if __name__ == "__main__":
    main()
