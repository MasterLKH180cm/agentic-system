"""Exercise tenant and class dispatch with two live workers, HTTP and durable event traces."""
import argparse
import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import UTC, datetime
from math import ceil
from pathlib import Path

from e2e_support import QUESTION, ROOT, Services, eventually, require, write_report

# The ordering deliberately puts both tenants' short requests behind the noisy batch backlog.
WORKLOAD = (("noisy", "batch", 8), ("quiet", "batch", 2),
            ("noisy", "interactive", 3), ("quiet", "interactive", 5))


def source_identity(directory, package):
    """Fingerprint executable source even when evaluating a local implementation before commit."""
    digest = hashlib.sha256()
    root = Path(directory).resolve()
    if not (root / package / "__init__.py").is_file():
        raise ValueError(f"Select a source checkout containing the {package} package")
    for file in sorted((root / package).rglob("*.py")):
        digest.update(file.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(file.read_bytes()).digest())
    return {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
            "python_source_sha256": digest.hexdigest()}


def payload(label, queue_class):
    if queue_class == "interactive":
        steps = [{"id": "calculate", "tool": "math.calculate", "args": {"expression": "6 * 7"}}]
    else:
        steps = [{"id": f"search{i}", "tool": "rag.search", "args": {"question": QUESTION, "top_k": 1},
                  "depends_on": [] if i == 0 else [f"search{i - 1}"]} for i in range(3)]
    return {"goal": "Queue acceptance " + label, "idempotency_key": label, "steps": steps}


def trace(fixture, job, enforce, release_at=None):
    tenant, queue_class, key, run_id, label = job
    state = fixture.state(run_id, token=key)
    require(state["status"] == "completed", f"{label}: unexpected terminal state")
    steps = state["steps"]
    require(len(steps) == (1 if queue_class == "interactive" else 3), f"{label}: step count")
    require(all(s["status"] == "completed" and s["attempts"] == 1 for s in steps), f"{label}: retries or failures")
    if queue_class == "interactive":
        require(steps[0]["result"]["value"] == 42, f"{label}: arithmetic output")
    else:
        expected_id = "session-policy" if tenant == "noisy" else "quiet-policy"
        for step in steps:
            ids = [item["document_id"] for item in step["result"]["citations"]]
            require(ids == [expected_id], f"{label}: unexpected tenant source")
    history = fixture.request("GET", f"/workflows/{run_id}/events", token=key)
    require(Counter(e["type"] for e in history)["created"] == 1, f"{label}: created events")
    starts = [e for e in history if e["type"] == "started"]
    completions = [e for e in history if e["type"] == "completed"]
    require(len(starts) == len(completions) == len(steps), f"{label}: execution event counts")
    created = datetime.fromisoformat(state["created_at"])
    first = datetime.fromisoformat(starts[0]["timestamp"])
    terminal = datetime.fromisoformat(state["updated_at"])
    require(created <= first <= terminal, f"{label}: inconsistent event clock")
    if release_at:
        require(created <= release_at <= first, f"{label}: claim outside the burst gate")
    if enforce:
        queue = state["queue"]
        require(queue["class"] == queue_class and queue["stage"] == "completed", f"{label}: queue projection")
        # Previously recorded runs and public audit entries need not be stamped at the exact same microsecond.
        first_claimed = datetime.fromisoformat(queue["first_claimed_at"])
        require(abs((first - first_claimed).total_seconds()) < 0.1, f"{label}: persisted first claim mismatch")
        require(abs(queue["wait_seconds"] - (first - created).total_seconds()) < 0.1,
                f"{label}: terminal queue wait disagrees with first claim")
    return {"job": label, "tenant_group": tenant, "class": queue_class, "step_claims": len(starts),
            "first_claim_event_id": starts[0]["id"], "last_completed_event_id": completions[-1]["id"],
            "queue_ms": round((first - created).total_seconds() * 1000, 3),
            **({"release_to_first_claim_ms": round((first - release_at).total_seconds() * 1000, 3)} if release_at else {}),
            "completion_ms": round((terminal - created).total_seconds() * 1000, 3)}


def grouped_percentiles(rows):
    groups = defaultdict(list)
    for row in rows:
        tenant, cls = row["tenant_group"], row["class"]
        for label in ("all", "tenant/" + tenant, "class/" + cls, tenant + "/" + cls):
            groups[label].append(row)
    result = {}
    for group, items in sorted(groups.items()):
        metrics = {}
        for field in ("queue_ms", "completion_ms"):
            samples = sorted(row[field] for row in items)
            metrics[field] = {f"p{p}": samples[ceil(len(samples) * p / 100) - 1] for p in (50, 95)}
        result[group] = {"completed": len(items), **metrics}
    return result


def order_checks(rows):
    firsts = defaultdict(list)
    for row in rows:
        firsts[(row["tenant_group"], row["class"])].append(row["first_claim_event_id"])
    last_noisy_batch = max(firsts["noisy", "batch"])
    last_short = max(firsts["noisy", "interactive"] + firsts["quiet", "interactive"])
    return {"both_tenants_short_before_older_batch_backlog_drained":
                all(min(firsts[tenant, "interactive"]) < last_noisy_batch for tenant in ("noisy", "quiet")),
            "quiet_batch_before_older_noisy_batch_backlog_drained": min(firsts["quiet", "batch"]) < last_noisy_batch,
            "batch_progress_while_short_jobs_still_waited": min(firsts["quiet", "batch"] + firsts["noisy", "batch"]) < last_short}


def prepare_workers(fixture, cleanup):
    fixture.start_worker("worker-2")
    keys = {"noisy": fixture.key, "quiet": fixture.other_key}
    fixture.request("POST", "/documents", token=fixture.other_rag_key, rag=True, expected=201,
                    data={"document_id": "quiet-policy", "title": "Session policy",
                          "text": "Quiet tenant session timeout is 45 minutes after inactivity."})
    warm_ids, gates = [], []
    for i in range(2):
        question = f"What is the session timeout for warmup slot {i}?"
        gate = fixture.proxy.fault(question, hold_requests=1)
        cleanup.callback(gate.release.set)
        gates.append(gate)
        warm_ids.append(fixture.submit(question, steps=[{"id": "warm", "tool": "rag.search"}]))
    eventually(lambda: all(gate.forwarded == 1 for gate in gates), timeout=30, description="both worker slots occupied")
    return keys, warm_ids, gates


def run(agent_root, rag_root, enforce, *, postgres=None):
    # The two warm workers own one physical execution slot each. Gating a real reply gives all jobs
    # the same eligibility point without depending on process startup, test sleeps or polling latency.
    tested_agent = source_identity(agent_root, "agentic")
    tested_rag = source_identity(rag_root, "rags")
    services = Services(step_timeout=45, agent_root=agent_root, rag_root=rag_root, postgres=postgres,
                        agent_env={"AGENT_LEASE_SECONDS": "12", "AGENT_HEARTBEAT_SECONDS": "2"})
    with services as fixture, ExitStack() as cleanup:
        keys, warm_ids, gates = prepare_workers(fixture, cleanup)
        jobs, duplicate_payload = [], None
        for tenant, queue_class, count in WORKLOAD:
            for index in range(count):
                label = f"{tenant}-{queue_class}-{index}"
                body = payload(label, queue_class)
                created = fixture.request("POST", "/workflows", token=keys[tenant], expected=202, data=body)
                require(not created["duplicate"], "Fresh workflow was already present")
                jobs.append((tenant, queue_class, keys[tenant], created["id"], label))
                if duplicate_payload is None:
                    duplicate_payload = body
        duplicate = fixture.request("POST", "/workflows", data=duplicate_payload, expected=202)
        require(duplicate["id"] == jobs[0][3] and duplicate["duplicate"], "Duplicate created another workflow")
        cancel_id = fixture.submit("Cancel before dispatch", steps=payload("cancel-probe", "interactive")["steps"])
        fixture.request("GET", f"/workflows/{cancel_id}", token=keys["quiet"], expected=404)
        fixture.request("POST", f"/workflows/{cancel_id}/cancel", token=keys["quiet"], expected=409)
        fixture.request("POST", f"/workflows/{cancel_id}/cancel")
        if enforce:
            before = fixture.state(jobs[0][3])["queue"]
            require(before["class"] == "batch" and before["stage"] == "queued"
                    and before["first_claimed_at"] is None, "Pre-dispatch status is incorrect")
        release_at = datetime.now(UTC)
        release_clock = time.monotonic()
        for gate in gates:
            gate.release.set()

        def drained():
            for key in keys.values():
                states = fixture.request("GET", "/workflows", token=key)
                if any(row["status"] not in ("completed", "failed", "cancelled") for row in states):
                    return False
            return True

        eventually(drained, timeout=60, description="mixed-tenant burst to drain")
        drain_seconds = time.monotonic() - release_clock
        for run_id in warm_ids:
            require(fixture.state(run_id)["status"] == "completed", "Warm-up did not complete")
        cancelled = fixture.state(cancel_id)
        require(cancelled["status"] == "cancelled" and
                all(e["type"] != "started" for e in fixture.events(cancel_id)), "Cancelled job executed")
        rows = [trace(fixture, job, enforce, release_at) for job in jobs]
        inventory = {r["id"] for key in keys.values() for r in fixture.request("GET", "/workflows", token=key)}
        require(inventory == {job[3] for job in jobs} | set(warm_ids) | {cancel_id}, "Extra or missing workflow")
        fairness = order_checks(rows)
    require(tested_agent["python_source_sha256"] == source_identity(agent_root, "agentic")["python_source_sha256"]
            and tested_rag["python_source_sha256"] == source_identity(rag_root, "rags")["python_source_sha256"],
            "Source changed during the mixed-load experiment")
    return {"schema_version": "mixed-tenant-queue-v1", "agent": tested_agent,
            "rag": tested_rag, "workflow_storage": "PostgreSQL" if postgres else "SQLite", "rag_storage": "SQLite",
            "python": platform.python_version(), "sqlite_runtime_version": sqlite3.sqlite_version,
            "worker_processes": 2, "slots_per_worker": 1, "verified_terminal_runs": {"completed": len(rows) + 2, "cancelled": 1},
            "functional_checks_passed": True, "measured_runs": len(rows), "warmup_runs": 2, "duplicate_submissions_verified": 1,
            "cross_tenant_access_rejections_verified": 2, "unexpected_workflow_errors": 0,
            "retrying_steps": 0, "observed_drain_seconds": round(drain_seconds, 3), "fairness": fairness,
            "enforced_fairness": enforce, "passed": services.cleaned and (not enforce or all(fairness.values())),
            "groups": grouped_percentiles(rows), "runs": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-root", type=Path, default=ROOT)
    parser.add_argument("--rag-root", type=Path, required=True)
    parser.add_argument("--baseline", action="store_true", help="Record the pre-scheduler behavior without new fairness gates")
    parser.add_argument("--postgres", action="store_true", help="Test in a private schema in AGENT_E2E_POSTGRES_URL")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if args.report.exists():
        parser.error("select a new report path")
    with ExitStack() as resources:
        postgres = None
        if args.postgres:
            if not os.getenv("AGENT_E2E_POSTGRES_URL"):
                parser.error("--postgres requires an explicitly disposable AGENT_E2E_POSTGRES_URL")
            sys.path.insert(0, str(ROOT))
            from scripts.benchmark_postgres import owned_database
            postgres = resources.enter_context(owned_database(os.environ["AGENT_E2E_POSTGRES_URL"]))
        result = run(args.agent_root, args.rag_root, not args.baseline, postgres=postgres)
    write_report(args.report, result)
    print(json.dumps({key: result[key] for key in ("passed", "fairness", "groups")}, indent=2))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
