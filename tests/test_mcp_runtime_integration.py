"""Real stdio MCP discovery and dispatch through authenticated durable workflows."""
import asyncio
import json
import os
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentic.api import create_app
from agentic.config import Settings
from agentic.mcp_management import MCPConfigurationError, MCPContractError
from agentic.schemas import WorkflowIn
from agentic.store import Store
from agentic.worker import Worker

pytestmark = pytest.mark.integration
A = {"Authorization": "Bearer requester-a"}
B = {"Authorization": "Bearer requester-b"}
ADMIN = {"Authorization": "Bearer admin-a"}
APPROVER = {"Authorization": "Bearer approver-a"}


@pytest.fixture
def managed_system(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("AGENT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AGENT_ENV", "test")
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "workflow.db"))
    monkeypatch.setenv("AGENT_RATE_DB_PATH", str(tmp_path / "limits.db"))
    monkeypatch.setenv("AGENT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("AGENT_KEYS_JSON", json.dumps({"requester-a": "a", "requester-b": "b"}))
    monkeypatch.setenv("AGENT_RAG_KEYS_JSON", json.dumps({"a": "rag-a", "b": "rag-b"}))
    monkeypatch.setenv("AGENT_APPROVER_KEYS_JSON", json.dumps({"approver-a": "a"}))
    monkeypatch.setenv("AGENT_MCP_ADMIN_KEYS_JSON", json.dumps({"admin-a": "a"}))
    published = tmp_path / "published.txt"
    monkeypatch.setenv("AGENT_MCP_TARGETS_JSON", json.dumps({"fixture": {
        "transport": "stdio", "command": sys.executable,
        "args": [str(Path(__file__).parent / "fixtures" / "mcp_runtime_server.py")],
        "env": {"FIXTURE_PUBLISH_PATH": str(published)}, "allowed_tenants": ["a", "b"],
        "timeout_seconds": 10.0,
        "tools": {"lookup_policy": {"read_only": True, "idempotent": True},
                  "lookup_unicode_policy": {"read_only": True, "idempotent": True},
                  "publish_note": {"read_only": False, "idempotent": True},
                  "reject_call": {"read_only": True, "idempotent": True}},
    }}))
    app = create_app(Settings.from_env())
    with TestClient(app) as client:
        definition = {"label": "Knowledge fixture", "target_id": "fixture", "enabled": False,
                      "allowed_subjects": ["*"], "tools": {}}
        created = client.post("/mcp/connections", headers=ADMIN,
                              json={"id": "knowledge", "definition": definition})
        assert created.status_code == 201, created.text
        discovered = client.post("/mcp/connections/knowledge/discover", headers=ADMIN,
                                 json={"expected_revision": created.json()["revision"]})
        assert discovered.status_code == 200, discovered.text
        definition["enabled"] = True
        definition["tools"] = {name: {"enabled": True, "allowed_subjects": ["*"], "require_approval": False}
                               for name in ("lookup_policy", "lookup_unicode_policy", "publish_note", "reject_call")}
        updated = client.put("/mcp/connections/knowledge", headers=ADMIN,
                             json={"expected_revision": discovered.json()["revision"], "definition": definition})
        assert updated.status_code == 200, updated.text
        yield client, app, Worker(app.state.store, app.state.tools), published


def remote_step(tool="lookup_policy", arguments=None):
    return {"id": "remote", "tool": "mcp.call", "args": {
        "connection_id": "knowledge", "tool": tool,
        "arguments": {"query": "Session timeout"} if arguments is None else arguments,
    }}


def submit(client, steps, **extra):
    response = client.post("/workflows", headers=A, json={"goal": "Session timeout", "steps": steps, **extra})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def test_real_mcp_dispatch_feeds_unassessed_cited_synthesis_and_tenant_isolation(managed_system):
    client, app, worker, _ = managed_system
    run_id = submit(client, [remote_step(), {"id": "answer", "tool": "model.summarize", "depends_on": ["remote"]}])
    run = app.state.store.get("a", run_id)
    assert run["specification"]["requester_subject"] == app.state.authenticator.authenticate(A["Authorization"]).subject
    assert run["specification"]["mcp_bindings"][0]["revision"] == 3
    assert asyncio.run(worker.once()) == 1
    assert asyncio.run(worker.once()) == 1
    finished = client.get("/workflows/" + run_id, headers=A).json()
    assert finished["status"] == "completed"
    remote, answer = [step["result"] for step in finished["steps"]]
    assert remote["mcp"]["content"][0]["text"] == "Session timeout is 30 minutes."
    assert remote["citations"][0]["chunk_id"].startswith("mcp:")
    assert "30 minutes" in answer["answer"]
    assert next(iter(answer["source_admissions"].values()))["admission"]["decision"] == "unassessed"
    assert client.get("/workflows/" + run_id, headers=B).status_code == 404
    denied = client.post("/workflows", headers=B, json={"goal": "Session timeout", "steps": [remote_step()]})
    assert denied.status_code == 403


def test_large_schema_validated_unicode_result_survives_runtime_and_downstream_input_limits(managed_system):
    client, app, worker, _ = managed_system
    run_id = submit(client, [remote_step("lookup_unicode_policy"),
                             {"id": "answer", "tool": "model.summarize", "depends_on": ["remote"]}])
    run = app.state.store.get("a", run_id)
    binding = next(item for item in run["specification"]["mcp_bindings"] if item["tool"] == "lookup_unicode_policy")
    assert binding["output_schema"]["properties"]["text"]["type"] == "string"
    assert asyncio.run(worker.once()) == 1
    remote = app.state.store.get("a", run_id)["steps"][0]
    assert remote["status"] == "completed" and remote["attempts"] == 1
    assert remote["result"]["mcp"]["structured_content"] == {"text": "中" * 20000}
    wire_bytes = len(json.dumps(remote["result"]["mcp"], ensure_ascii=False).encode("utf-8"))
    assert 16384 < wire_bytes < 65536
    # ASCII escaping substantially inflates this valid bounded Unicode payload.
    assert len(json.dumps(remote["result"])) > 100000
    assert len(json.dumps(remote["result"], ensure_ascii=False).encode("utf-8")) < 100000
    event = next(event for event in app.state.store.events("a", run_id)
                 if event["type"] == "completed" and event["step_id"] == "remote")
    assert event["payload"]["result_bytes"] == len(json.dumps(remote["result"], ensure_ascii=False).encode("utf-8"))
    assert asyncio.run(worker.once()) == 1
    completed = client.get("/workflows/" + run_id, headers=A).json()
    assert completed["status"] == "completed"
    answer = completed["steps"][1]
    assert answer["attempts"] == 1 and "中" in answer["result"]["answer"]
    assert answer["result"]["citations"][0]["chunk_id"].startswith("mcp:")


def test_effect_waits_for_distinct_approver_and_duplicate_payload_remains_identical(managed_system):
    client, app, worker, published = managed_system
    effect = remote_step("publish_note", {"message": "Approved note"})
    payload = {"goal": "Publish note", "steps": [effect], "idempotency_key": "mcp-approved-effect"}
    original = deepcopy(payload)
    first = client.post("/workflows", headers=A, json=payload)
    assert first.status_code == 202, first.text
    run_id = first.json()["id"]
    duplicate = client.post("/workflows", headers=A, json=payload)
    assert duplicate.status_code == 202 and duplicate.json()["id"] == run_id
    assert payload == original
    assert app.state.store.get("a", run_id)["steps"][0]["approval_required"]
    assert asyncio.run(worker.once()) == 0
    assert not published.exists()
    assert client.get("/workflows/" + run_id, headers=A).json()["status"] == "waiting_approval"
    approval = f"/workflows/{run_id}/approve/remote"
    assert client.post(approval, headers=A, json={"approved": True}).status_code == 403
    assert client.post(approval, headers=ADMIN, json={"approved": True}).status_code == 403
    assert client.post(approval, headers=APPROVER, json={"approved": True}).status_code == 200
    assert asyncio.run(worker.once()) == 1
    assert published.read_text() == "Approved note"
    result = app.state.store.get("a", run_id)["steps"][0]["result"]
    assert "mcp" in result and "citations" not in result and "answer" not in result


@pytest.mark.parametrize(("approved", "event_type"), [(True, "approved"), (False, "rejected")])
def test_approval_event_identifies_the_authenticated_decision_maker(managed_system, approved, event_type):
    client, _app, worker, _published = managed_system
    run_id = submit(client, [remote_step("publish_note", {"message": "Delivery note"})])
    asyncio.run(worker.once())
    subject = client.get("/mcp/capabilities", headers=APPROVER).json()["subject"]
    path = f"/workflows/{run_id}/approve/remote"
    decision = {"approved": approved, "reason": "Reviewed quarterly order"}
    assert client.post(path, headers=A, json=decision).status_code == 403
    assert client.post(path, headers=APPROVER, json=decision).status_code == 200
    assert client.post(path, headers=APPROVER, json=decision).status_code == 409
    events = client.get(f"/workflows/{run_id}/events", headers=A).json()
    decisions = [(event["type"], event["payload"]) for event in events if event["type"] in {"approved", "rejected"}]
    assert decisions == [(event_type, {"approver_subject": subject, "reason_provided": True})]


def test_hot_disable_blocks_queued_call_and_reenable_does_not_revive_old_snapshot(managed_system):
    client, app, worker, published = managed_system
    run_id = submit(client, [remote_step()])
    row = client.get("/mcp/connections/knowledge", headers=ADMIN).json()
    definition = deepcopy(row["definition"])
    definition["enabled"] = False
    changed = client.put("/mcp/connections/knowledge", headers=ADMIN,
                         json={"expected_revision": row["revision"], "definition": definition})
    assert changed.status_code == 200
    definition["enabled"] = True
    restored = client.put("/mcp/connections/knowledge", headers=ADMIN,
                          json={"expected_revision": changed.json()["revision"], "definition": definition})
    assert restored.status_code == 200
    assert asyncio.run(worker.once()) == 1
    run = app.state.store.get("a", run_id)
    assert run["status"] == "failed" and run["steps"][0]["result"]["outcome"] == "policy_denied"
    assert not published.exists()
    fresh_id = submit(client, [remote_step()])
    assert asyncio.run(worker.once()) == 1
    assert app.state.store.get("a", fresh_id)["status"] == "completed"


def test_remote_business_failure_is_terminal_and_has_no_private_diagnostic(managed_system):
    client, app, worker, _ = managed_system
    run_id = submit(client, [remote_step("reject_call")])
    assert asyncio.run(worker.once()) == 1
    assert asyncio.run(worker.once()) == 0
    run = app.state.store.get("a", run_id)
    assert run["status"] == "failed" and run["steps"][0]["attempts"] == 1
    assert "private remote diagnostic" not in json.dumps(run)
    assert "MCPToolError" in run["steps"][0]["error"]


def test_effect_resolution_does_not_mutate_fingerprint_input_and_loops_exclude_effects(managed_system):
    _, app, _, _ = managed_system
    subject = app.state.authenticator.authenticate(A["Authorization"]).subject
    snapshot = app.state.mcp_manager.snapshot("a", subject)
    payload = WorkflowIn(goal="Publish note", steps=[remote_step("publish_note", {"message": "note"})])
    before = app.state.store.fingerprint(payload)
    compiled, spec = app.state.control.resolve("a", payload, mcp_snapshot=snapshot)
    assert compiled.steps[0].approval_required and not payload.steps[0].approval_required
    assert app.state.store.fingerprint(payload) == before
    compiled, spec = app.state.control.resolve("a", WorkflowIn(goal="Session timeout", runtime_mode="agent_loop"),
                                               mcp_snapshot=snapshot)
    assert spec["mcp_bindings"] and all(binding["read_only"] for binding in spec["mcp_bindings"])
    assert "publish_note" not in {binding["tool"] for binding in spec["mcp_bindings"]}


def test_real_read_only_mcp_call_completes_a_checkpointed_loop_with_fixture_planner(managed_system, monkeypatch):
    client, app, worker, _ = managed_system
    response = client.post("/workflows", headers=A, json={"goal": "Session timeout", "runtime_mode": "agent_loop"})
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    planned = []

    async def fixture_plan(system, message, **kwargs):
        planned.append(json.loads(message))
        return json.dumps({"steps": [remote_step()]})

    # The model plan is deterministic test input; MCP still performs an actual
    # SDK handshake, fresh schema discovery, remote call and durable checkpoint.
    model = app.state.tools.model
    model.config = replace(model.config, provider="openai", openai_key="fixture-not-used")
    monkeypatch.setattr(model, "complete", fixture_plan)
    assert asyncio.run(worker.once()) == 1
    run = app.state.store.get("a", run_id)
    assert run["status"] == "completed"
    result = run["steps"][0]["result"]
    assert result["outcome"] == "success" and result["rounds"] == 1
    assert "30 minutes" in result["answer"]
    assert result["citations"][0]["chunk_id"].startswith("mcp:")
    assert len(planned) == 1 and "publish_note" not in {item["tool"] for item in planned[0]["mcp_tools"]}
    assert any(event["type"] == "tool_observed" for event in app.state.store.events("a", run_id))


def test_large_unicode_mcp_observations_keep_checkpoint_limits_in_utf8_bytes(managed_system, monkeypatch):
    client, app, worker, _ = managed_system
    response = client.post("/workflows", headers=A, json={"goal": "Session timeout", "runtime_mode": "agent_loop"})
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]

    async def fixture_plan(system, message, **kwargs):
        return json.dumps({"steps": [
            *[{**remote_step("lookup_unicode_policy"), "id": "unicode" + str(index)} for index in range(3)],
            remote_step(),
        ]})

    model = app.state.tools.model
    model.config = replace(model.config, provider="openai", openai_key="fixture-not-used")
    monkeypatch.setattr(model, "complete", fixture_plan)
    assert asyncio.run(worker.once()) == 1
    run = app.state.store.get("a", run_id)
    assert run["status"] == "completed" and run["steps"][0]["attempts"] == 1
    state = run["steps"][0]["checkpoint"]
    assert state["finished"] and len(state["observations"]) == 4
    assert len(json.dumps(state)) > 350000
    assert len(json.dumps(state, ensure_ascii=False).encode("utf-8")) < 350000
    assert run["steps"][0]["result"]["outcome"] == "success"
    assert "30 minutes" in run["steps"][0]["result"]["answer"]


@pytest.mark.parametrize("operation,limit", [("complete", 100000), ("checkpoint", 350000)])
def test_runtime_persistence_keeps_byte_limits_and_rejects_nonfinite_or_invalid_json(tmp_path, operation, limit):
    store = Store(str(tmp_path / "bounds.db"))
    run_id = store.submit("a", WorkflowIn(goal="Calculate a value", steps=[
        {"id": "calculate", "tool": "math.calculate", "args": {"expression": "1+1"}},
    ]))["id"]
    job = store.claim()
    for invalid in ({"text": "x" * (limit + 1)}, {"text": "😀" * (limit // 4 + 1)},
                    {"number": float("nan")}, {"text": "\ud800"}, {"value": object()}, []):
        with pytest.raises(ValueError):
            getattr(store, operation)(job, invalid)
    unchanged = store.get("a", run_id)["steps"][0]
    assert unchanged["status"] == "leased" and unchanged["result"] is None and unchanged["checkpoint"] == {}
    assert not any(event["type"] == "completed" for event in store.events("a", run_id))


@pytest.mark.parametrize("failure", [MCPConfigurationError, MCPContractError])
def test_deterministic_mcp_failures_are_terminal_and_redacted(managed_system, monkeypatch, failure):
    client, app, worker, _ = managed_system
    calls = []

    async def reject(*args, **kwargs):
        calls.append(True)
        raise failure("private credential or invalid upstream content")

    monkeypatch.setattr(app.state.tools.mcp, "invoke", reject)
    run_id = submit(client, [remote_step()])
    assert asyncio.run(worker.once()) == 1
    assert asyncio.run(worker.once()) == 0
    run = app.state.store.get("a", run_id)
    assert run["status"] == "failed" and run["steps"][0]["attempts"] == 1
    assert calls == [True]
    assert run["steps"][0]["error"] == failure.__name__ + ": MCP operation rejected"
    assert "private credential" not in json.dumps(run)
