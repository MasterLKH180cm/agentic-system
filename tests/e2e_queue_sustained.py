"""Test fixed independent arrivals, overload, cancellation and recovery on a disposable queue."""
import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from math import ceil
from pathlib import Path

from e2e_queue_load import grouped_percentiles, payload, prepare_workers, source_identity, trace
from e2e_support import ROOT, Services, require, write_report

DURATION = 12
PROFILES = {"noisy": (600, 0.02), "quiet": (100, 0.12)}
CLASSES = ("batch", "interactive")


def offer(fixture, key, label, cls, enforce, *, planned=None):
    started = time.monotonic()
    response = fixture.client.post(fixture.agent_url + "/workflows", json=payload(label, cls),
                                   headers={"Authorization": "Bearer " + key})
    if response.status_code == 202:
        body = response.json()
        require(not body["duplicate"], "Distinct offered key unexpectedly deduplicated")
        outcome, run_id = "accepted", body["id"]
    else:
        require(response.status_code == 429, f"Unexpected offer status {response.status_code}")
        cause = response.json()["detail"]
        causes = {"Tenant workflow queue is full": "tenant_full", "Workflow queue is full": "global_full"}
        require(cause in causes, "429 did not come from queue admission")
        if enforce:
            require(int(response.headers.get("Retry-After", "0")) > 0, "Missing queue retry interval")
        outcome, run_id = causes[cause], None
    return {"outcome": outcome, "id": run_id, "label": label, "class": cls,
            "launch_lag_ms": round(1000 * (started - planned), 3) if planned else None}


@contextmanager
def audit_connection(fixture):
    """Read only, scoped to both benchmark tenants, outside the measured workflow path."""
    if fixture.postgres:
        import psycopg
        with psycopg.connect(fixture.postgres, autocommit=True) as conn:
            conn.execute("SET default_transaction_read_only=on")
            yield conn
    else:
        path = fixture.directory / "agent.db"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            yield conn


def preflight(fixture, keys, gates, warm_ids, enforce):
    # The two gate jobs are already counted against the noisy tenant's cap of six.
    by_key = []
    for tenant, count in (("noisy", 4), ("quiet", 2)):
        for i in range(count):
            job = offer(fixture, keys[tenant], f"setup-{tenant}-{i}", "interactive", enforce)
            require(job["outcome"] == "accepted", "Fixture could not reach the intended queue depth")
            by_key.append((tenant, job["id"]))
    rejected_key = "setup-tenant-cap-probe"
    require(offer(fixture, keys["noisy"], rejected_key, "interactive", enforce)["outcome"] == "tenant_full",
            "Seventh noisy-tenant run was admitted")
    global_probe = offer(fixture, keys["quiet"], "setup-global-cap-probe", "interactive", enforce)
    if enforce:
        require(global_probe["outcome"] == "global_full", "Global cap failed before the quiet tenant's own cap")
    else:
        require(global_probe["outcome"] == "accepted", "Baseline's ninth global workflow was not admitted")
        by_key.append(("quiet", global_probe["id"]))
    cancelled = by_key[0][1]
    fixture.request("POST", f"/workflows/{cancelled}/cancel")
    freed = offer(fixture, keys["noisy"], rejected_key, "interactive", enforce)
    require(freed["outcome"] == "accepted", "A queued cancellation did not free capacity")
    for gate in gates:
        gate.release.set()
    for tenant, run_id in [*(("noisy", i) for i in warm_ids), *by_key, ("noisy", freed["id"])]:
        state = fixture.finish(run_id, token=keys[tenant])
        require(state["status"] == ("cancelled" if run_id == cancelled else "completed"), "Preflight terminal state")
    require(all(e["type"] != "started" for e in fixture.events(cancelled)), "Queued cancellation executed a step")
    return {"tenant_overflow": "tenant_full", "global_probe": global_probe["outcome"],
            "queued_cancellations": 1, "freed_slot_accepted": True}


def schedule(fixture, keys, enforce, audit):
    arrivals = []
    for tenant, (count, period) in PROFILES.items():
        for i in range(count):
            quiet_short = tenant == "quiet" and i % 5 < 4
            noisy_short = tenant == "noisy" and i % 5 == 4
            arrivals.append((round(i * period, 5), tenant, i, "interactive" if quiet_short or noisy_short else "batch"))
    arrivals.sort()
    peak_by_tenant = Counter()
    peak = 0
    snapshots = 0
    next_snapshot = 0
    timestamps = []
    offers = []
    wall_start = datetime.now(UTC)
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=16) as senders:
        futures = []
        for offset, tenant, i, cls in arrivals:
            target = start + offset
            time.sleep(max(0, target - time.monotonic()))
            future = senders.submit(offer, fixture, keys[tenant], f"traffic-{tenant}-{i}", cls, enforce, planned=target)
            futures.append((tenant, future))
            if offset >= next_snapshot:
                # The fixture owns a fresh database/schema. A single statement captures both tenants together.
                counts = dict(audit.execute("SELECT tenant,COUNT(*) FROM runs WHERE status NOT IN "
                                            "('completed','failed','cancelled') GROUP BY tenant").fetchall())
                peak = max(peak, sum(counts.values()))
                for group, name in (("noisy", fixture.tenant), ("quiet", fixture.tenant + "-other")):
                    peak_by_tenant[group] = max(peak_by_tenant[group], counts.get(name, 0))
                next_snapshot = offset + 0.1
                snapshots += 1
        for tenant, future in futures:
            row = {**future.result(), "tenant": tenant}
            timestamps.append(row["launch_lag_ms"])
            offers.append(row)
    wall_with_responses = time.monotonic() - start
    sorted_lag = sorted(timestamps)
    metadata = {"offered_seconds": DURATION, "last_response_seconds": round(wall_with_responses, 3),
                "sender_threads": 16, "launch_lag_ms": {"p95": sorted_lag[ceil(len(sorted_lag) * 0.95) - 1],
                                                      "max": sorted_lag[-1]},
                "occupancy_samples": snapshots, "sampled_peak_nonterminal": peak,
                "sampled_peak_by_tenant": dict(peak_by_tenant)}
    require(all(v <= 6 for v in peak_by_tenant.values()), "Sampled tenant depth exceeded its limit")
    if enforce:
        require(peak <= 8, "Sampled global depth exceeded its limit")
    return offers, metadata, wall_start


def reconcile(fixture, audit, offers, keys, enforce, wall_start):
    accepted = [r for r in offers if r["outcome"] == "accepted"]
    rejected = [r for r in offers if r["outcome"] != "accepted"]
    require(accepted and rejected, "Sustained fixture did not exercise both acceptance and overload")
    require(len({r["id"] for r in accepted}) == len(accepted), "Distinct offers returned the same ID")
    deadline = time.monotonic() + 60
    for row in accepted:
        fixture.finish(row["id"], token=keys[row["tenant"]], timeout=max(0.1, deadline - time.monotonic()))
    persisted = audit.execute("SELECT id,idempotency_key,status,updated_at FROM runs "
                              "WHERE idempotency_key LIKE 'traffic-%'").fetchall()
    expected = {(row["id"], row["label"], "completed") for row in accepted}
    require({(i, label, state) for i, label, state, _ in persisted} == expected, "Durable admission/terminal ledger mismatch")
    updated = {i: datetime.fromisoformat(stamp) for i, _, _, stamp in persisted}
    progress = Counter()
    progress_by_group = Counter()
    rows = []
    for row in accepted:
        job = row["tenant"], row["class"], keys[row["tenant"]], row["id"], row["label"]
        rows.append(trace(fixture, job, enforce))
        if (updated[row["id"]] - wall_start).total_seconds() < DURATION:
            progress[row["tenant"]] += 1
            progress_by_group[row["tenant"] + "/" + row["class"]] += 1
    require(all(progress[t] for t in keys), "A tenant made no progress during ongoing arrivals")
    counts = {}
    for t in keys:
        for cls in CLASSES:
            group = [r for r in offers if r["tenant"] == t and r["class"] == cls]
            by_outcome = Counter(r["outcome"] for r in group)
            require(by_outcome["accepted"] > 0, f"No completed {t}/{cls} workflow")
            require(progress_by_group[t + "/" + cls] > 0, f"No completed {t}/{cls} during ongoing arrivals")
            counts[t + "/" + cls] = {"offered": len(group), "completed": by_outcome["accepted"],
                                      "tenant_full": by_outcome["tenant_full"], "global_full": by_outcome["global_full"],
                                      "cancelled": 0}
    retry = rejected[0]
    retried = offer(fixture, keys[retry["tenant"]], retry["label"], retry["class"], enforce)
    require(retried["outcome"] == "accepted", "Failed to admit a previously rejected key after the drain")
    result = fixture.finish(retried["id"], token=keys[retry["tenant"]])
    require(result["status"] == "completed", "Post-drain re-admission did not complete")
    return {"admission_by_group": counts, "completed_during_arrivals": dict(progress), "offered": len(offers),
            "completed_during_arrivals_by_group": dict(progress_by_group),
            "accepted_and_verified": len(accepted), "rejected": len(rejected), "unaccounted_jobs": 0,
            "unexpected_errors": 0, "post_drain_readmission_completed": True, "groups": grouped_percentiles(rows),
            "sample_columns": ["job", "queue_ms", "completion_ms"],
            "accepted_samples": [[row["job"], row["queue_ms"], row["completion_ms"]] for row in rows]}


def run(agent_root, rag_root, enforce, postgres):
    identities = {key: source_identity(root, package) for key, root, package in
                  (("agent", agent_root, "agentic"), ("rag", rag_root, "rags"))}
    services = Services(step_timeout=45, agent_root=agent_root, rag_root=rag_root, postgres=postgres, agent_env={
        "AGENT_MAX_QUEUED_RUNS": "6", "AGENT_MAX_GLOBAL_QUEUED_RUNS": "8",
        "AGENT_LEASE_SECONDS": "12", "AGENT_HEARTBEAT_SECONDS": "2",
    })
    with services as fixture, ExitStack() as cleanup, audit_connection(fixture) as audit:
        keys, warm_ids, gates = prepare_workers(fixture, cleanup)
        checks = preflight(fixture, keys, gates, warm_ids, enforce)
        offers, metadata, start = schedule(fixture, keys, enforce, audit)
        result = reconcile(fixture, audit, offers, keys, enforce, start)
    for key, root, package in (("agent", agent_root, "agentic"), ("rag", rag_root, "rags")):
        require(identities[key]["python_source_sha256"] == source_identity(root, package)["python_source_sha256"],
                "Production source changed during the experiment")
    return {"schema_version": "mixed-tenant-open-loop-v1", "passed": services.cleaned, **identities,
            "workflow_storage": "PostgreSQL" if postgres else "SQLite", "rag_storage": "SQLite",
            "worker_processes": 2, "slots_per_worker": 1, "tenant_capacity": 6,
            "global_capacity": 8 if enforce else None, "preflight": checks, **metadata, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-root", type=Path, default=ROOT)
    parser.add_argument("--rag-root", type=Path, required=True)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--postgres", action="store_true", help="Use an isolated schema in AGENT_E2E_POSTGRES_URL")
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    if args.report.exists():
        parser.error("select a new report path")
    with ExitStack() as resources:
        dsn = None
        if args.postgres:
            if not os.getenv("AGENT_E2E_POSTGRES_URL"):
                parser.error("--postgres requires an explicitly disposable AGENT_E2E_POSTGRES_URL")
            sys.path.insert(0, str(ROOT))
            from scripts.benchmark_postgres import owned_database
            dsn = resources.enter_context(owned_database(os.environ["AGENT_E2E_POSTGRES_URL"]))
        result = run(args.agent_root, args.rag_root, not args.baseline, dsn)
    write_report(args.report, result)
    print(json.dumps({k: result[k] for k in ("passed", "offered", "accepted_and_verified", "rejected",
                                            "sampled_peak_nonterminal", "launch_lag_ms", "groups")}, indent=2))


if __name__ == "__main__":
    main()
