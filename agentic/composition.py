"""Compile bounded read-only subgraphs and immutable DAG forks before queueing."""

from hashlib import sha256
import json

from pydantic import Field

from agentic.schemas import READ_ONLY_TOOLS, Step, StrictModel, WorkflowIn


class ForkRequest(StrictModel):
    from_step: str = Field(min_length=1, max_length=60, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$")
    idempotency_key: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_.:-]+$")
    args: dict | None = None


def prepare_fork(source, request):
    """Reuse completed independent steps, recompute the selected node and its descendants."""
    spec = source["specification"]
    if source["status"] != "completed" or spec.get("runtime_mode") != "dag" or spec.get("team"):
        raise ValueError("Forks require a completed explicit DAG")
    steps, reused = [], {}
    for row in source["steps"]:
        if (
            row["tool"] not in {"rag.search", "math.calculate", "data.merge", "model.summarize"}
            or row["approval_required"]
            or row["status"] != "completed"
        ):
            raise ValueError("Only completed read-only steps may be forked")
        args = request.args if row["id"] == request.from_step and request.args is not None else row["args"]
        steps.append(Step(id=row["id"], tool=row["tool"], depends_on=row["depends_on"], args=args))
        reused[row["id"]] = row["result"]
    if request.from_step not in reused:
        raise ValueError("Unknown checkpoint")
    rerun = {request.from_step}
    while children := {s.id for s in steps if s.id not in rerun and rerun.intersection(s.depends_on)}:
        rerun.update(children)
    for key in rerun:
        del reused[key]
    lineage = {"run_id": source["id"], "from_step": request.from_step, "reused": sorted(reused)}
    key = sha256(json.dumps([source["id"], request.from_step, request.idempotency_key]).encode()).hexdigest()
    settings = {}
    for kind in ("policy", "agent"):
        definition = spec.get("definitions", {}).get(kind)
        if definition:
            settings[kind + "_id"] = definition["name"]
            settings[kind + "_version"] = definition["version"]
    return (
        WorkflowIn(
            goal=source["goal"],
            steps=steps,
            idempotency_key="fork:" + key,
            memory_namespace=spec["memory_namespace"],
            max_model_tokens=spec["max_model_tokens"],
            max_cost_usd=spec.get("max_cost_usd"),
            **settings,
        ),
        lineage,
        reused,
    )


def compile_team(control, tenant, request, spec):
    """Expand a runtime list of tasks into independent checkpointed agents and a join."""
    allowed = set(spec["allowed_tools"])
    if not {"agent.run", "data.merge"} <= allowed or len(request.team) + 1 > spec["max_steps"]:
        raise PermissionError("Team exceeds policy")
    members = {}
    steps = []
    for index, item in enumerate(request.team):
        key = f"member{index + 1}"
        child = WorkflowIn(
            goal=item.goal,
            runtime_mode="agent_loop",
            agent_id=item.agent_id,
            agent_version=item.agent_version,
            memory_namespace=spec["memory_namespace"],
            policy_id=request.policy_id,
            policy_version=(spec["definitions"]["policy"]["version"] if request.policy_id else None),
        )
        _, resolved = control.resolve(tenant, child)
        permitted = set(resolved["allowed_tools"]) & allowed & READ_ONLY_TOOLS
        if not permitted:
            raise PermissionError("Team member has no permitted read-only tools")
        members[key] = {
            "goal": item.goal,
            "definition": resolved["definitions"]["agent"],
            "allowed_tools": sorted(permitted),
            "max_rounds": min(spec["max_rounds"], resolved["max_rounds"]),
        }
        steps.append(Step(id=key, tool="agent.run"))
    spec["team"] = members
    steps.append(Step(id="join", tool="data.merge", depends_on=list(members)))
    control.validate_steps(
        steps, spec, features=control.settings.features, online=control.settings.provider != "offline"
    )
    return steps


def member_job(job):
    spec = job.get("specification", {})
    if not spec.get("team"):
        return job
    member = spec["team"][job["id"]]
    definition = member["definition"]
    allowed = set(member["allowed_tools"]).intersection(spec["allowed_tools"])
    child = dict(
        spec,
        runtime_mode="agent_loop",
        mcp_bindings=[],
        allowed_tools=sorted(allowed),
        evaluator=definition["evaluator"],
        instructions=definition["instructions"],
        max_rounds=member["max_rounds"],
        definitions={**spec["definitions"], "agent": definition},
    )
    child.pop("team")
    return {**job, "goal": member["goal"], "specification": child}
