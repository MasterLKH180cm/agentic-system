"""Queue status, replay, and cancellations through the public HTTP surface."""
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from agentic.api import create_app
from agentic.queue_view import queue_summary

A = {"Authorization": "Bearer first"}
B = {"Authorization": "Bearer second"}
APPROVER = {"Authorization": "Bearer reviewer"}
MATH = {"goal": "Calculate 42", "steps": [{"id": "calc", "tool": "math.calculate", "args": {"expression": "40+2"}}],
        "idempotency_key": "same-operation"}


@pytest.fixture
def system(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_DATABASE_URL", raising=False)
    for key, value in {"AGENT_ENV": "test", "AGENT_DB_PATH": str(tmp_path / "runs.db"),
                       "AGENT_ARTIFACT_DIR": str(tmp_path / "artifacts"), "AGENT_MODEL_PROVIDER": "offline",
                       "AGENT_MAX_GLOBAL_QUEUED_RUNS": "1", "AGENT_KEYS_JSON": '{"first":"a","second":"b"}',
                       "AGENT_RAG_KEYS_JSON": '{"a":"rag-a","b":"rag-b"}',
                       "AGENT_APPROVER_KEYS_JSON": '{"reviewer":"a"}'}.items():
        monkeypatch.setenv(key, value)
    app = create_app()
    with TestClient(app) as client:
        yield client, app.state.store


@pytest.mark.integration
def test_duplicate_capacity_cancel_and_terminal_queue_snapshot(system):
    client, _ = system
    submitted = client.post("/workflows", json=MATH, headers=A)
    run = submitted.json()["id"]
    path = submitted.headers["Location"]
    assert submitted.status_code == 202 and path == f"/workflows/{run}"
    denied = client.post("/workflows", json=MATH, headers=B)
    assert denied.status_code == 429 and int(denied.headers["Retry-After"]) > 0
    again = client.post("/workflows", json=MATH, headers=A)
    assert again.json() == {"id": run, "duplicate": True} and again.headers["Location"] == path

    waiting = client.get(path, headers=A).json()["queue"]
    assert waiting["stage"] == "queued" and waiting["class"] == "interactive"
    assert waiting["can_cancel"] and waiting["active_steps"] == []
    assert waiting["wait_seconds"] >= 0 and waiting["first_dispatched_at"] is None
    assert client.get(path, headers=B).status_code == 404
    assert client.get(path, headers=APPROVER).json()["queue"]["can_cancel"] is False
    assert client.post(path + "/cancel", headers=APPROVER).status_code == 403
    assert client.post(path + "/cancel", headers=A).status_code == 200
    done = client.get(path, headers=A).json()["queue"]
    assert done["stage"] == "cancelled" and done["wait_seconds"] >= waiting["wait_seconds"]
    assert not done["can_cancel"] and done["first_dispatched_at"] is None
    events = client.get(path + "/events", headers=A).json()
    stream = client.get(path + "/events/stream", headers={**A, "Last-Event-ID": str(events[-1]["id"])})
    assert "event: workflow\n" not in stream.text and "event: done\n" in stream.text
    block, = [block for block in stream.text.split("\n\n") if block.startswith("event: queue\n")]
    assert json.loads(block.split("data: ", 1)[1]) == done
    assert client.post("/workflows", json=MATH, headers=B).status_code == 202


@pytest.mark.integration
def test_initial_wait_freezes_on_first_dispatch_and_steps_are_current(system):
    client, store = system
    path = client.post("/workflows", json=MATH, headers=A).headers["Location"]
    job = store.claim()
    queue = client.get(path, headers=A).json()["queue"]
    assert queue["stage"] == "running" and queue["active_steps"] == ["calc"]
    assert queue["first_dispatched_at"] == queue["first_claimed_at"]
    expected = (datetime.fromisoformat(queue["first_dispatched_at"]) - datetime.fromisoformat(queue["entered_at"])).total_seconds()
    assert queue["wait_seconds"] == expected
    assert store.complete(job, {"value": 42}) is True
    terminal = client.get(path, headers=A).json()["queue"]
    assert terminal["stage"] == "completed" and terminal["wait_seconds"] == expected
    assert not terminal["can_cancel"] and terminal["active_steps"] == []


@pytest.mark.unit
def test_approval_wait_excludes_time_spent_waiting_for_reviewer():
    base = {"created_at": "2026-01-01T00:00:01+00:00", "updated_at": "2026-01-01T00:00:04+00:00",
            "queue_class": "batch", "first_dispatched_at": "2026-01-01T00:00:04+00:00", "first_claimed_at": None,
            "status": "waiting_approval", "steps": [{"id": "release", "status": "waiting_approval"}]}
    later = datetime(2026, 1, 2, tzinfo=UTC)
    result = queue_summary(base, now=later, can_write=True)
    assert result["wait_seconds"] == 3 and result["stage"] == "waiting_approval"
    legacy = queue_summary({**base, "first_dispatched_at": None}, can_write=True)
    assert legacy["wait_seconds"] is None


@pytest.mark.integration
def test_concurrent_replay_checks_persisted_namespace(system, monkeypatch):
    client, store = system
    original = client.post("/workflows", json=MATH, headers=A)
    path = original.headers["Location"]
    app = client.app
    # Simulate a resolved definition whose current namespace differs from the
    # immutable work originally committed by another client of this tenant.
    current = app.state.authenticator.authenticate("Bearer first")
    restricted = type(current)(current.tenant, current.subject, current.roles, current.scopes,
                               {"memory_namespaces": ["default"]})
    monkeypatch.setattr(app.state.authenticator, "authenticate", lambda _: restricted)
    run = store.get("a", original.json()["id"])
    snapshot = dict(run["specification"], memory_namespace="private")
    with store.connect() as conn:
        conn.execute("UPDATE runs SET specification=? WHERE id=?", (json.dumps(snapshot), run["id"]))
    assert client.get(path, headers=A).status_code == 403
    monkeypatch.setattr(store, "duplicate", lambda *_: None)
    denied = client.post("/workflows", json=MATH, headers=A)
    assert denied.status_code == 403 and "Location" not in denied.headers
    assert len(store.list("a")) == 1


@pytest.mark.integration
@pytest.mark.parametrize("stamp", ["2020", "2020-01-01T01:00:00"])
def test_historical_missing_offset_never_breaks_detail_or_stream(system, stamp):
    client, store = system
    run = client.post("/workflows", json=MATH, headers=A).json()["id"]
    with store.connect() as db:
        db.execute("UPDATE runs SET created_at=?,specification='{}' WHERE id=?", (stamp, run))
    assert client.get(f"/workflows/{run}", headers=A).json()["queue"]["wait_seconds"] is None
    assert client.post(f"/workflows/{run}/cancel", headers=A).status_code == 200
    response = client.get(f"/workflows/{run}/events/stream", headers=A)
    assert response.status_code == 200 and '"wait_seconds": null' in response.text
