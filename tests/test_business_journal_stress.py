"""Validate the workload accounting and the acceptance harness's failure path."""
from collections import Counter
from dataclasses import replace

import pytest

from scripts import stress_business_journal as stress


@pytest.mark.unit
def test_seeded_workload_replays_each_write_and_counts_each_read_once():
    phases, balances, purchases = stress.plan(4, seed=123)
    assert stress.plan(4, seed=123) == (phases, balances, purchases)
    calls = [call for phase in phases for call in phase]
    counts = Counter((call.tenant, call.key) for call in calls)
    assert all(counts[call.tenant, call.key] == (2 if call.write else 1) for call in calls)
    assert len(calls) == 108 and len(counts) == 66
    assert balances == {"north": 32, "south": 37}
    assert Counter(row["status"] for row in purchases.values()) == {"received": 6, "cancelled": 2}


@pytest.mark.unit
def test_nearest_rank_reports_outlier_and_uses_milliseconds():
    nanos = [100_000_000] + [n * 1_000_000 for n in range(1, 100)]
    assert stress.latency(nanos) == {"p50": 50.0, "p95": 95.0, "p99": 99.0, "max": 100.0}


@pytest.mark.integration
def test_changed_replay_is_counted_and_fails_the_profile(monkeypatch):
    phases, balances, purchases = stress.plan(1, seed=123)
    first = phases[0][0]
    phases[0][0] = replace(first, args={**first.args, "quantity": first.args["quantity"] + 1})
    monkeypatch.setattr(stress, "plan", lambda *_: (phases, balances, purchases))
    report = stress.profile(workers=1, orders=1, seed=123)
    assert not report["passed"]
    assert report["attempts"] == 30 and report["successful_attempts"] == 29
    assert report["logical_operations_completed"] == report["logical_operations_planned"] == 18
    assert report["errors_by_type_and_message"] == {
        "ValueError: Operation ID already belongs to another journal change": 1,
    }
    assert not report["checks"]["every_attempt_succeeded"]
