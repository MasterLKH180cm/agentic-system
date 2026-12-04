"""Multi-connection queue contracts shared by SQLite and the real PostgreSQL backend."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
import threading
from datetime import datetime

import pytest

from agentic.config import Settings
from agentic.schemas import Step, WorkflowIn
from agentic.store import QueueFull, SCHEMA, Store
from test_postgres_concurrency import database as database


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=[pytest.mark.external, pytest.mark.postgres])])
def endpoint(request, tmp_path):
    if request.param == "postgres":
        return request.getfixturevalue("database")
    return str(tmp_path / "queue.db")


def payload(*, batch=False, key=None, approved=False):
    steps = [Step(id="a", tool="math.calculate", args={"expression": "6*7"}, approval_required=approved)]
    if batch:
        steps.append(Step(id="b", tool="math.calculate", args={"expression": "1+1"}, depends_on=["a"]))
    return WorkflowIn(goal="Calculate a verified total", steps=steps, idempotency_key=key)


def submit(store, tenant, **kwargs):
    return store.submit(tenant, payload(**kwargs))["id"]


@pytest.mark.integration
def test_fair_rotation_survives_restarts_and_shortcuts_new_backlogs(endpoint):
    store = Store(endpoint)
    heavy = [submit(store, "heavy") for _ in range(5)]
    first = store.claim()
    assert first["run_id"] == heavy[0] and first["queue_class"] == "interactive"
    assert first["initial_queue_wait_seconds"] >= 0
    late = submit(store, "late")
    # A newly active tenant joins at the current turn. One equal-turn tie may
    # go to the older ready run, then the other tenant must take the next slot.
    again = Store(endpoint)
    next_jobs = [again.claim(), again.claim()]
    assert {job["run_id"] for job in next_jobs} == {heavy[1], late}
    assert all(again.complete(job, {}) for job in (first, *next_jobs))
    assert again.claim()["run_id"] == heavy[2]
    run = again.get("late", late)
    assert run["first_dispatched_at"] == run["first_claimed_at"]
    assert datetime.fromisoformat(run["first_claimed_at"]) >= datetime.fromisoformat(run["created_at"])
    assert again.list("late")[0]["queue_class"] == "interactive"


@pytest.mark.integration
def test_class_reservation_borrows_and_batch_cannot_starve_even_with_one_slot(endpoint):
    store = Store(endpoint, interactive_reserved_slots=1, interactive_burst=2)
    # With no interactive requests, batch can already use all available leases.
    batch = [submit(store, "bulk", batch=True) for _ in range(3)]
    jobs = [store.claim(), store.claim()]
    assert [job["run_id"] for job in jobs] == batch[:2]
    quick = [submit(store, "quick") for _ in range(6)]
    short1 = store.claim()
    assert short1["run_id"] == quick[0]
    # The reserved lane already has a live lease: a waiting batch can progress.
    assert store.claim()["run_id"] == batch[2]
    assert store.complete(short1, {})
    # Introduce contending work and claim one job at a time using a fresh store.
    long = submit(store, "next-batch", batch=True)
    again = Store(endpoint, interactive_reserved_slots=1, interactive_burst=2)
    for run in quick[1:3]:
        item = again.claim()
        assert item["run_id"] == run
        assert again.complete(item, {})
    assert again.claim()["run_id"] == long


@pytest.mark.integration
def test_zero_reservation_uses_one_shared_tenant_rotation(endpoint):
    store = Store(endpoint, interactive_reserved_slots=0)
    batch = submit(store, "one", batch=True)
    submit(store, "one")
    quick = submit(store, "two")
    assert store.claim()["run_id"] == batch
    assert store.claim()["run_id"] == quick


@pytest.mark.integration
def test_shared_tenant_turn_survives_draining_its_previously_served_class(endpoint):
    store = Store(endpoint, interactive_reserved_slots=0)
    first = submit(store, "one")
    later = submit(store, "one", batch=True)
    peer = submit(store, "two", batch=True)
    job = store.claim()
    assert job["run_id"] == first and store.complete(job, {})
    next_job = store.claim()
    assert next_job["run_id"] == peer
    assert store.claim()["run_id"] == later


@pytest.mark.integration
def test_old_worker_events_capture_first_claim_approval_cancel_and_retry_during_rollout(endpoint):
    store = Store(endpoint)
    run = submit(store, "team")
    def legacy_event(rid, kind, timestamp):
        with store._run_connection(rid, tenant="team") as conn:
            conn.execute("BEGIN IMMEDIATE")
            if kind == "started":
                conn.execute("UPDATE steps SET status='leased',attempts=attempts+1,lease_token='old',lease_until=0 "
                             "WHERE run_id=? AND id='a'", (rid,))
                conn.execute("UPDATE runs SET status='running' WHERE id=?", (rid,))
            conn.execute("INSERT INTO events(timestamp,tenant,run_id,step_id,type,payload) "
                         "VALUES(?,'team',?,'a',?,'{}')", (timestamp, rid, kind))

    first = "2026-12-05T01:20:00+00:00"
    late = "2026-12-05T01:21:00+00:00"
    legacy_event(run, "approval_requested", first)
    row = store.get("team", run)
    assert row["first_dispatched_at"] == first and row["first_claimed_at"] is None
    legacy_event(run, "started", late)
    assert store.get("team", run)["first_claimed_at"] == late
    reclaimed = store.claim()
    assert reclaimed["run_id"] == run and reclaimed["initial_queue_wait_seconds"] is None
    assert store.cancel("team", run)
    row = store.get("team", run)
    assert row["first_dispatched_at"] == first and row["first_claimed_at"] == late
    cancelled = submit(store, "team")
    legacy_event(cancelled, "started", first)
    assert store.cancel("team", cancelled)
    row = store.get("team", cancelled)
    assert row["first_dispatched_at"] == row["first_claimed_at"] == first
    never_started = submit(store, "team")
    assert store.cancel("team", never_started)
    assert store.get("team", never_started)["first_dispatched_at"] is None
    old_terminal = submit(store, "team")
    with store._run_connection(old_terminal, tenant="team") as conn:
        conn.execute("UPDATE runs SET status='cancelled' WHERE id=?", (old_terminal,))
        assert conn.execute("SELECT COUNT(*) FROM queue_tenant_turn WHERE tenant=?", ("team",)).fetchone()[0] == 0


@pytest.mark.integration
def test_global_admission_atomic_across_concurrent_tenants_and_idempotent_retries(endpoint):
    store = Store(endpoint)
    barrier = threading.Barrier(8)
    def write(index):
        tenant = f"tenant-{index}"
        request = payload(key="retry")
        barrier.wait(timeout=10)
        try:
            result = store.submit(tenant, request, max_global_queued_runs=2)
        except QueueFull:
            return None
        assert store.submit(tenant, request, max_global_queued_runs=2) == {"id": result["id"], "duplicate": True}
        return tenant, result["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted = [r for r in pool.map(write, range(8)) if r]
    assert len(accepted) == 2
    tenant, original = accepted[0]
    with pytest.raises(ValueError, match="Idempotency key"):
        store.submit(tenant, payload(batch=True, key="retry"), max_global_queued_runs=2)
    with pytest.raises(QueueFull, match="Tenant"):
        store.submit(tenant, payload(), max_queued_runs=1, max_global_queued_runs=2)
    with pytest.raises(QueueFull, match="^Workflow queue"):
        store.submit("another", payload(), max_global_queued_runs=2)
    assert store.cancel(tenant, original)
    assert store.submit("another", payload(), max_global_queued_runs=2)["duplicate"] is False


@pytest.mark.integration
def test_approval_time_is_excluded_from_queue_wait_and_retries_keep_first_dispatch(endpoint):
    store = Store(endpoint)
    rid = submit(store, "tenant", approved=True)
    assert store.claim() is None
    waiting = store.get("tenant", rid)
    assert waiting["queue_class"] == "batch" and waiting["first_dispatched_at"]
    assert waiting["first_claimed_at"] is None
    assert store.approve("tenant", rid, "a", True, "approved")
    job = store.claim()
    assert store.get("tenant", rid)["first_claimed_at"] >= waiting["first_dispatched_at"]
    assert job["initial_queue_wait_seconds"] == (
        datetime.fromisoformat(waiting["first_dispatched_at"]) - datetime.fromisoformat(waiting["created_at"])
    ).total_seconds()
    with store._run_connection(rid) as conn:
        conn.execute("UPDATE steps SET lease_until=0 WHERE run_id=?", (rid,))
    retried = store.claim()
    assert retried["initial_queue_wait_seconds"] is None and retried["lease_token"] != job["lease_token"]


@pytest.mark.integration
def test_rotation_cursor_storage_remains_bounded_after_concurrent_last_completions(endpoint):
    store = Store(endpoint)
    ids = [submit(store, "shared") for _ in range(6)]
    jobs = [store.claim() for _ in ids]
    separate = submit(store, "shared", batch=True)
    barrier = threading.Barrier(len(jobs))

    def finish(job):
        barrier.wait(timeout=10)
        return store.complete(job, {})

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        assert all(pool.map(finish, jobs))
    with store.connect(read_only=True) as conn:
        assert [row["queue_class"] for row in conn.execute("SELECT queue_class FROM queue_tenant_turn")] == ["batch"]
    assert store.cancel("shared", separate)
    for number in range(8):
        tenant = f"departing-{number}"
        assert store.cancel(tenant, submit(store, tenant))
    with store.connect(read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM queue_tenant_turn").fetchone()[0] == 0


@pytest.mark.integration
def test_sqlite_upgrade_backfills_legacy_dispatch_timestamps_without_inventing_times(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        created = "2026-01-11T11:01:01+00:00"
        for key in ("historic", "unclaimed"):
            conn.execute("INSERT INTO runs(id,tenant,goal,status,request_hash,created_at,updated_at) "
                         "VALUES(?, 'one','legacy','cancelled','hash',?,?)", (key, created, created))
        for event_id, kind in enumerate(("created", "approval_requested", "started", "started")):
            conn.execute("INSERT INTO events(timestamp,tenant,run_id,type,payload) VALUES(?,'one','historic',?,'{}')",
                         (f"2026-01-11T11:01:0{event_id}+00:00", kind))
    ready = threading.Barrier(6)

    def connect_replica(_):
        ready.wait(timeout=10)
        return Store(path)

    with ThreadPoolExecutor(max_workers=6) as pool:
        replicas = list(pool.map(connect_replica, range(6)))
    store = replicas[0]
    run = store.get("one", "historic")
    assert run["queue_class"] == "batch"
    assert run["first_dispatched_at"] == "2026-01-11T11:01:01+00:00"
    assert run["first_claimed_at"] == "2026-01-11T11:01:02+00:00"
    untouched = Store(path).get("one", "unclaimed")
    assert untouched["first_claimed_at"] is None and untouched["first_dispatched_at"] is None


@pytest.mark.unit
def test_queue_settings_validate_new_values(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_GLOBAL_QUEUED_RUNS", "19")
    monkeypatch.setenv("AGENT_QUEUE_INTERACTIVE_RESERVED_SLOTS", "0")
    monkeypatch.setenv("AGENT_QUEUE_INTERACTIVE_BURST", "4")
    config = Settings.from_env()
    assert (config.max_global_queued_runs, config.interactive_reserved_slots, config.interactive_burst) == (19, 0, 4)
    for update in ({"interactive_reserved_slots": -1}, {"interactive_reserved_slots": True},
                   {"interactive_burst": 0}, {"max_global_queued_runs": 100001}):
        with pytest.raises(ValueError, match="queue limits"):
            replace(config, **update)
