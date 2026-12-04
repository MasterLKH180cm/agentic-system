"""Measure a bounded burst of normal business workflows against a disposable local stack."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
from time import monotonic

from e2e_business_tools import BusinessServices, TOOLS, enable, get_result, step
from e2e_support import require, write_report


CLIENTS = 8
ORDERS = 12
TOOL = "plan_stock_reorder"


def milliseconds(samples):
    """Nearest-rank percentiles. Fine-grained tails on a small burst are descriptive only."""
    ordered = sorted(samples)
    return {f"p{percent}": round(1000 * ordered[ceil(len(ordered) * percent / 100) - 1], 2)
            for percent in (50, 95, 99, 100)}


def run():
    services = BusinessServices(step_timeout=45)
    with services as fixture:
        fixture.start_worker("worker-2")
        subject = fixture.request("GET", "/mcp/capabilities")["subject"]
        enable(fixture, "business", TOOLS, subject)
        example = next(row["input_schema"]["examples"][0] for row in fixture.request("GET", "/mcp/bindings")
                       if row["tool"] == TOOL)

        def submit(order):
            args = {**example, "sku": f"LOAD-{order}", "on_hand": order}
            start = monotonic()
            run_id = fixture.submit(f"Replenishment for {args['sku']}", steps=[step("plan", TOOL, args)],
                                    idempotency_key=f"load-{order}")
            return order, run_id, start, monotonic() - start

        # Adjacent retries contend for the same idempotency key in the admission API.
        burst_start = monotonic()
        with ThreadPoolExecutor(max_workers=CLIENTS) as pool:
            attempts = list(pool.map(submit, (order for order in range(ORDERS) for _ in range(2))))
        grouped = defaultdict(list)
        for order, run_id, start, _ in attempts:
            grouped[order].append((run_id, start))
        jobs = {}
        for order, pair in grouped.items():
            require(len(pair) == 2 and pair[0][0] == pair[1][0], "Retry returned a different workflow")
            jobs[order] = (pair[0][0], min(start for _, start in pair))
        expected_ids = {run_id for run_id, _ in jobs.values()}
        require(len(expected_ids) == ORDERS, "Different requests shared a workflow")

        def verify(order):
            run_id, start = jobs[order]
            state = fixture.finish(run_id, timeout=100)
            result = get_result(state, TOOL)["structured_content"]
            # Demand 3/day for 5 days plus 2 safety; 2 units reserved, packs of 4.
            require(result["sku"] == f"LOAD-{order}" and result["packs"] == (19 - order + 3) // 4
                    and result["order_quantity"] == 4 * result["packs"], "Unexpected per-customer result")
            return monotonic() - start

        with ThreadPoolExecutor(max_workers=ORDERS) as observers:
            durations = list(observers.map(verify, jobs))
        elapsed = monotonic() - burst_start
        visible = fixture.request("GET", "/workflows")
        require({row["id"] for row in visible} == expected_ids, "Persisted workflow inventory mismatch")
    return {"schema_version": "business-workflow-burst-v1", "passed": True, "clients": CLIENTS,
            "worker_processes": 2, "transport": "loopback HTTP and stdio", "storage": "SQLite",
            "submitted_http_requests": len(attempts), "distinct_workflows": len(jobs),
            "verified_completed": len(durations), "http_errors": 0, "workflow_errors": 0,
            "submit_latency_ms": milliseconds([duration for *_, duration in attempts]),
            "first_submission_to_observed_completion_ms": milliseconds(durations),
            "submission_to_last_observed_completion_s": round(elapsed, 3),
            "completed_workflows_per_second": round(len(jobs) / elapsed, 2),
            "cleanup_verified": services.cleaned}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default="reports/testing/business-workflow-load.json")
    args = parser.parse_args()
    report = run()
    write_report(args.report, report)
    print(json.dumps(report, indent=2))
