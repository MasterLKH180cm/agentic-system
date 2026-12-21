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


@pytest.mark.integration
def test_private_parent_survives_reopen_and_idempotent_submission(tmp_path):
    path = str(tmp_path / "queue.db")
    store = Store(path)
    spec = {"_traceparent": f"00-{'1'*32}-{'2'*16}-01"}
    data = WorkflowIn(goal="arithmetic", idempotency_key="deduplicate-trace", steps=[
        {"id": "calc", "tool": "math.calculate", "args": {"expression": "10 + 1"}}])
    run = store.submit("owner", data, specification=spec)
    assert store.submit("owner", data, specification={"_traceparent": "other"})["duplicate"]
    restored = Store(path)
    assert restored.get("owner", run["id"])["specification"] == {}
    assert "_traceparent" not in json.dumps(restored.events("owner", run["id"]))
    assert restored.claim()["specification"] == spec


@pytest.mark.unit
def test_context_is_single_header_and_preserves_sampling():
    from opentelemetry import trace
    from agentic.telemetry import parent_context, trace_headers
    assert trace_headers(False) == {}
    for flags in ("00", "01"):
        value = f"00-{'a'*32}-{'b'*16}-{flags}"
        with trace.use_span(trace.get_current_span(parent_context(value))):
            assert trace_headers(True) == {"traceparent": value}
    for value in (42, "invalid", f"00-{'0'*32}-{'b'*16}-01"):
        assert not trace.get_current_span(parent_context(value)).get_span_context().is_valid
