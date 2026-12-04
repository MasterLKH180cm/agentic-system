"""Queue metrics and event pages must preserve scope and bounded instrumentation."""
import json
from unittest.mock import Mock

import pytest

from agentic.queue_stream import read_stream_page
from agentic.schemas import WorkflowIn
from agentic.store import Store
from agentic.telemetry import Telemetry


@pytest.mark.unit
def test_queue_metric_attributes_are_bounded(monkeypatch):
    monkeypatch.delenv("AGENT_TELEMETRY_ENABLED", raising=False)
    telemetry = Telemetry(allowed=False)
    telemetry.queue_first_dispatch("batch", 2.5)
    telemetry.queue_admission("accepted")
    telemetry.enabled = True
    telemetry.queue_submissions = Mock()
    telemetry.queue_wait = Mock()
    for value in ("accepted", "duplicate", "full", "private-tenant"):
        telemetry.queue_admission(value)
    assert [call.args for call in telemetry.queue_submissions.add.call_args_list] == [
        (1, {"outcome": outcome}) for outcome in ("accepted", "duplicate", "full")
    ]
    for workload, duration in (("batch", 0.75), ("private-tenant", 5), ("interactive", None),
                               ("interactive", -1), ("batch", float("nan"))):
        telemetry.queue_first_dispatch(workload, duration)
    telemetry.queue_wait.record.assert_called_once_with(0.75, {"queue.class": "batch"})


@pytest.mark.integration
def test_stream_snapshot_is_scoped_paged_and_does_not_read_full_step_payloads(tmp_path):
    store = Store(str(tmp_path / "queue.db"))
    payload = WorkflowIn(goal="arithmetic fixture", steps=[{
        "id": "calc", "tool": "math.calculate", "args": {"expression": "74 + 8"},
    }])
    run_id = store.submit("owner", payload)["id"]
    with store.connect() as db:
        for i in range(205):
            store.event(db, "owner", run_id, "calc", "test", {"index": i})
    assert read_stream_page(store, "unrelated", run_id, 0) is None
    events, run = read_stream_page(store, "owner", run_id, 0)
    assert len(events) == 201 and events[0]["type"] == "created"
    assert run["steps"] == [{"id": "calc", "status": "pending"}]
    assert "74 + 8" not in json.dumps(run) and "specification" not in run
    last_events, _ = read_stream_page(store, "owner", run_id, events[199]["id"])
    assert [e["payload"]["index"] for e in last_events] == list(range(199, 205))
