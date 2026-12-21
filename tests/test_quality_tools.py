"""Check offline evaluation inputs without importing the optional tools."""
import pytest

from scripts.optimize_routing import validate
from scripts.score_trajectory import messages, project

pytestmark = pytest.mark.unit


def fixture():
    state = {"id": "one", "tenant": "t", "status": "completed",
             "steps": [{"id": "write", "tool": "artifact.publish", "approval_required": True,
                        "attempts": 1, "depends_on": [], "args": {"text": "confidential"}}]}
    events = [{"id": i, "tenant": "t", "run_id": "one", "step_id": "write" if i > 1 else None,
               "type": name} for i, name in enumerate(["created", "approved", "started", "completed"], 1)]
    return state, events


def test_trajectory_projects_only_actions():
    state, events = fixture()
    names = project(state, events)
    assert names == ["approve.artifact.publish", "artifact.publish"]
    assert "confidential" not in str(messages(names))


@pytest.mark.parametrize("key,value", [("id", 1), ("tenant", "elsewhere"), ("run_id", "two"),
                                       ("type", "rejected"), ("step_id", "unknown")])
def test_reject_foreign_unordered_or_missing_approval(key, value):
    state, events = fixture()
    events[1][key] = value
    with pytest.raises(ValueError):
        project(state, events)


def test_reject_incomplete_and_out_of_dependency_order():
    state, events = fixture()
    with pytest.raises(ValueError):
        project(state, events[:-1])
    state["steps"][0]["depends_on"] = ["read"]
    with pytest.raises(ValueError):
        project(state, events)


def test_routing_holdout_cannot_leak_into_training():
    examples = {"train": [("read invoice", "rag.search")], "validation": [("2+3", "math.calculate")],
                "holdout": [(" READ   invoice ", "rag.search")]}
    with pytest.raises(ValueError):
        validate(examples)
    examples["holdout"] = [("approve", "artifact.publish")]
    with pytest.raises(ValueError):
        validate(examples)
    examples["holdout"] = [("approve", "abstain")]
    validate(examples)


@pytest.mark.parametrize("tool", ["artifact.publish", "memory.search", "mcp.call", "agent.run", "workflow.plan"])
def test_fork_rejects_effects_and_stateful_steps(tool):
    from agentic.composition import ForkRequest, prepare_fork

    state, _ = fixture()
    state["specification"] = {"runtime_mode": "dag"}
    state["steps"][0].update(tool=tool, approval_required=False, status="completed")
    with pytest.raises(ValueError, match="read-only"):
        prepare_fork(state, ForkRequest(from_step="write", idempotency_key="fork"))


def test_trajectory_rejects_an_undeclared_reused_step():
    state, events = fixture()
    events[1]["type"] = "reused"
    with pytest.raises(ValueError, match="checkpoint"):
        project(state, events)
