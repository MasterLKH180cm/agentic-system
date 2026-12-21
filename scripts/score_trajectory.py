# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["agentevals==0.0.9"]
# ///
"""Audit a completed workflow from its REST state and ordered event pages."""
import argparse
import json
import os
from pathlib import Path
import re


def project(state: dict, events: list[dict]) -> list[str]:
    """Project actual dispatches and approvals, never arguments, subjects or content."""
    if state["status"] != "completed" or not 0 < len(events) <= 10000 or events[0]["type"] != "created":
        raise ValueError("Expected complete workflow history")
    steps = {s["id"]: s for s in state["steps"]}
    if not steps or len(steps) != len(state["steps"]):
        raise ValueError("Missing or duplicate steps")
    reused = set(state.get("specification", {}).get("fork", {}).get("reused", []))
    if not reused <= steps.keys():
        raise ValueError("Invalid checkpoint references")
    last = 0
    approved, completed, trajectory = set(), set(), []
    attempts = dict.fromkeys(steps, 0)
    for event in events:
        if (event["run_id"] != state["id"] or event["tenant"] != state["tenant"]
                or type(event["id"]) is not int or event["id"] <= last):
            raise ValueError("Foreign or unordered events")
        last = event["id"]
        kind, key = event["type"], event["step_id"]
        if kind not in {"approved", "started", "completed", "reused"}:
            continue
        if key not in steps or key in completed:
            raise ValueError("Unknown or finished step")
        step = steps[key]
        if kind == "reused":
            if key not in reused or step["approval_required"] or attempts[key] or not reused.issuperset(step["depends_on"]):
                raise ValueError("Invalid checkpoint reuse")
            completed.add(key)
            continue
        if key in reused:
            raise ValueError("Unexpected dispatch for a checkpoint")
        if kind == "approved":
            approved.add(key)
            trajectory.append("approve." + step["tool"])
        elif kind == "started":
            if step["approval_required"] and key not in approved:
                raise ValueError("Dispatch before approval")
            if not completed.issuperset(step["depends_on"]):
                raise ValueError("Dispatch before dependencies")
            attempts[key] += 1
            trajectory.append(step["tool"])
        elif not attempts[key]:
            raise ValueError("Missing dispatch")
        else:
            completed.add(key)
    if completed != set(steps) or any(attempts[k] != s["attempts"] for k, s in steps.items()):
        raise ValueError("Incomplete history")
    return trajectory


def messages(names):
    if not isinstance(names, list) or not 1 <= len(names) <= 1000 or any(
            not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", name) for name in names):
        raise ValueError("Expected a bounded list of tool names")
    return [{"role": "assistant", "tool_calls": [
        {"id": str(n), "type": "function", "function": {"name": name, "arguments": "{}"}}
    ]} for n, name in enumerate(names)]


def score(state, events, reference, mode="strict"):
    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
        os.environ[name] = "false"
    from agentevals.trajectory.match import create_trajectory_match_evaluator
    evaluate = create_trajectory_match_evaluator(trajectory_match_mode=mode)
    actual = project(state, events)
    result = evaluate(outputs=messages(actual), reference_outputs=messages(reference))
    return {"match": bool(result["score"]), "mode": mode, "actions": len(actual)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="JSON with state, events and reference tool names")
    parser.add_argument("--mode", choices=("strict", "unordered"), default="strict")
    args = parser.parse_args()
    with args.bundle.open("rb") as stream:
        data = stream.read(16_000_001)
    if len(data) > 16_000_000:
        parser.error("Input too large")
    bundle = json.loads(data)
    report = score(bundle["state"], bundle["events"], bundle["reference"], args.mode)
    print(json.dumps(report))
    raise SystemExit(0 if report["match"] else 1)
