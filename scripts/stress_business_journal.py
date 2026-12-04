"""Exercise the real warehouse journal in independent local processes with synthetic records.

Run with the project's MCP extra installed:
    python scripts/stress_business_journal.py --output reports/business-journal-stress.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import multiprocessing
import os
import platform
import random
import sqlite3
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns

from mcp import types
from mcp.server.fastmcp import Context
from mcp.shared.context import RequestContext

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TENANTS = ("north", "south")
STOCK = {"sku": "A4", "location": "MAIN"}
MOVE = "warehouse_record_movement"
BALANCE = "warehouse_stock_balance"
CREATE = "erp_create_purchase_request"
UPDATE = "erp_update_purchase_status"
LOOKUP = "erp_purchase_request_status"
_tools = {}


@dataclass
class Call:
    tenant: str
    key: str
    tool: str
    args: dict
    write: bool
    expected: tuple[dict, ...]
    balance_range: tuple[int, int] | None = None


def plan(orders: int, seed: int):
    """Phase boundaries enforce prerequisites. Calls and replays within a phase are shuffled."""
    phases = [[] for _ in range(4)]
    balances, purchases = {}, {}
    for offset, tenant in enumerate(TENANTS):
        inbound, outbound = 7 + offset, 3 + offset
        opening = orders * (outbound + 1) + offset
        receipt = {**STOCK, "movement": "receipt", "quantity": opening}
        phases[0].append(Call(tenant, "opening", MOVE, receipt, True, (receipt,), (opening, opening)))
        bounds = (opening - orders * outbound, opening + orders * inbound)
        balances[tenant] = opening + orders * (inbound - outbound)
        for i in range(orders):
            req = f"PO-{i:03d}"
            details = {"request_id": req, "sku": "A4", "quantity": i + 1 + offset, "department": tenant}
            terminal = "cancelled" if (i + offset) % 4 == 0 else "received"
            snapshots = {s: {"found": True, **details, "status": s} for s in ("requested", "ordered", terminal)}
            purchases[tenant, req] = snapshots[terminal]
            for movement, amount in (("receipt", inbound), ("issue", outbound)):
                args = {**STOCK, "movement": movement, "quantity": amount}
                phases[1].append(Call(tenant, f"{movement}-{i}", MOVE, args, True, (args,), bounds))
            phases[1].append(Call(tenant, f"create-{i}", CREATE, details, True, (snapshots["requested"],)))
            phases[1].append(Call(tenant, f"stock-{i}", BALANCE, STOCK, False, (STOCK,), bounds))
            for phase, previous, new in ((2, "requested", "ordered"), (3, "ordered", terminal)):
                args = {"request_id": req, "expected_status": previous, "new_status": new}
                phases[phase].append(Call(tenant, f"change-{phase}-{i}", UPDATE, args, True, (snapshots[new],)))
                phases[phase].append(Call(tenant, f"lookup-{phase}-{i}", LOOKUP, {"request_id": req},
                                          False, (snapshots[previous], snapshots[new])))
    shuffled = random.Random(seed)
    for phase in phases:
        phase.extend([call for call in phase if call.write])
        shuffled.shuffle(phase)
    return phases, balances, purchases


def initialize(path, barrier):
    from agentic.business_journal import build_tools

    for tenant in TENANTS:
        _tools[tenant] = {fn.__name__: fn for _, fn, _, _ in build_tools(path, tenant)}
    barrier.wait(timeout=60)


def attempt(call):
    start = perf_counter_ns()
    try:
        args = call.args
        if call.write:
            meta = types.RequestParams.Meta(**{"agentic/operation_id": call.key})
            context = Context(request_context=RequestContext(request_id=1, session=None, lifespan_context={}, meta=meta))
            args = {**args, "ctx": context}
        result = _tools[call.tenant][call.tool](**args)
        error = None
    except Exception as exc:  # noqa: BLE001 - count tool failures and continue collecting other attempts
        # The harness supplies every input and confines the journal to this run.
        result, error = None, f"{type(exc).__name__}: {exc}"
    return result, error, perf_counter_ns() - start, os.getpid()


def latency(samples):
    ordered = sorted(samples)
    return {f"p{p}" if p < 100 else "max": round(ordered[math.ceil(p * len(ordered) / 100) - 1] / 1e6, 3)
            for p in (50, 95, 99, 100)}


def inspect_journal(path, balances, purchases, receipts):
    expected_stock = [(tenant, STOCK["sku"], STOCK["location"], n) for tenant, n in sorted(balances.items())]
    expected_orders = sorted((tenant, req, row["sku"], row["quantity"], row["department"], row["status"])
                             for (tenant, req), row in purchases.items())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        stocks = conn.execute("SELECT tenant, sku, location, quantity FROM business_stock ORDER BY tenant").fetchall()
        orders = conn.execute("SELECT tenant, request_id, sku, quantity, department, status "
                              "FROM business_purchase ORDER BY tenant, request_id").fetchall()
        receipt_rows = conn.execute("SELECT tenant, operation_id, result FROM business_operations").fetchall()
        stored = {(tenant, key): json.loads(value) for tenant, key, value in receipt_rows}
        return {
            "stock_rows_exact": stocks == expected_stock,
            "purchase_rows_exact": orders == expected_orders,
            "receipts_match_returned_results": stored == receipts,
            "sqlite_integrity_ok": conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "stock_by_tenant": {row[0]: row[3] for row in stocks},
            "purchase_status_counts": dict(Counter(row[-1] for row in orders)),
            "durable_receipt_count": len(receipt_rows),
        }


def profile(workers, orders, seed):
    phases, balances, purchases = plan(orders, seed)
    observations = []
    with tempfile.TemporaryDirectory(prefix="business-journal-stress-") as directory:
        path = Path(directory).resolve() / "journal.sqlite"
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(workers, mp_context=ctx, initializer=initialize,
                                 initargs=(path, ctx.Barrier(workers))) as pool:
            # Submit one job per worker before the initializer barrier releases.
            warmup = [pool.submit(os.getpid) for _ in range(workers)]
            for job in warmup:
                job.result(timeout=90)
            started = perf_counter_ns()
            for phase in phases:
                observations.extend(zip(phase, pool.map(attempt, phase, chunksize=1), strict=True))
            elapsed = (perf_counter_ns() - started) / 1e9

        errors, incorrect = Counter(), Counter()
        receipts, succeeded, expected_writes, logical_calls, pids = {}, set(), set(), set(), set()
        durations = []
        successful_attempts = 0
        for call, (result, error, duration, pid) in observations:
            key = call.tenant, call.key
            logical_calls.add(key)
            pids.add(pid)
            if call.write:
                expected_writes.add(key)
            durations.append(duration)
            if error is not None:
                errors[error] += 1
                continue
            successful_attempts += 1
            payload = result
            if call.balance_range is not None and isinstance(result, dict):
                payload = dict(result)
                n = payload.pop("quantity_on_hand", None)
                low, high = call.balance_range
                if type(n) is not int or not low <= n <= high:
                    incorrect["stock_snapshot_out_of_range"] += 1
            if payload not in call.expected:
                incorrect["unexpected_business_response"] += 1
            if call.write and receipts.setdefault(key, result) != result:
                incorrect["duplicate_response_changed"] += 1
            succeeded.add(key)
        try:
            durable = inspect_journal(path, balances, purchases, receipts)
        except (sqlite3.Error, ValueError) as exc:
            durable = {"inspection_error": f"{type(exc).__name__}: {exc}"}
    checks = {
        "planned_workload_delivered": (
            len(expected_writes) == len(TENANTS) * (5 * orders + 1)
            and len(logical_calls - expected_writes) == len(TENANTS) * 3 * orders
            and len(observations) == len(logical_calls) + len(expected_writes)),
        "every_attempt_succeeded": not errors,
        "every_response_correct": not incorrect,
        "all_workers_ran_calls": len(pids) == workers,
        "all_logical_reads_and_writes_completed": succeeded == logical_calls,
        "exactly_one_durable_receipt_per_logical_write": (
            expected_writes == receipts.keys() and durable.get("receipts_match_returned_results") is True
            and durable.get("durable_receipt_count") == len(expected_writes)),
        "final_inventory_purchase_and_integrity": all(durable.get(field) is True for field in
            ("stock_rows_exact", "purchase_rows_exact", "sqlite_integrity_ok")),
    }
    return {
        "workers": workers, "worker_processes_observed": len(pids), "orders_per_tenant": orders,
        "logical_operations_planned": len(logical_calls), "logical_operations_completed": len(succeeded),
        "logical_writes": len(expected_writes), "logical_reads": len(logical_calls - expected_writes),
        "attempts": len(durations), "successful_attempts": successful_attempts,
        "duplicate_write_attempts_planned": len(durations) - len(logical_calls),
        "attempts_by_tool": dict(sorted(Counter(call.tool for call, _ in observations).items())),
        "errors_by_type_and_message": dict(errors), "incorrect_responses": dict(incorrect),
        "elapsed_seconds": round(elapsed, 6), "attempts_per_second": round(len(durations) / elapsed, 2),
        "attempt_latency_ms": latency(durations), "observed_journal": durable, "checks": checks,
        "passed": all(checks.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 4, 8])
    parser.add_argument("--orders", type=int, default=48, help="Purchase requests per tenant per profile")
    parser.add_argument("--seed", type=int, default=7919)
    parser.add_argument("--output", type=Path, help="Write the JSON results here instead of stdout")
    args = parser.parse_args()
    if not 1 <= args.orders <= 100 or not 1 <= len(args.workers) <= 5 or any(w < 1 or w > 16 for w in args.workers):
        parser.error("Use 1–100 orders per tenant and at most five profiles with 1–16 workers each")
    report = {
        "started_at_utc": datetime.now(UTC).isoformat(),
        "environment": {
            "python": platform.python_version(), "platform": platform.system(), "architecture": platform.machine(),
            "sqlite": sqlite3.sqlite_version, "mcp_sdk": version("mcp"),
            "cpu_affinity_count": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            "journal_sha256": hashlib.sha256((ROOT / "agentic/business_journal.py").read_bytes()).hexdigest(),
            "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        },
        "seed": args.seed, "tenants": list(TENANTS),
        "scope": "Synthetic, single-host, temporary on-disk SQLite file shared by spawned processes. "
                 "Real tool functions and SDK request metadata. Excludes MCP transport, API and external systems.",
        "measurement": "Shared host without CPU or I/O isolation. Nearest-rank percentiles include context "
                       "construction and the tool call, excluding queue wait. Wall time includes queueing, "
                       "IPC and phase barriers, excluding process startup, shutdown and final audit.",
        "acceptance": "Exact state and output checks determine pass/fail. No speed threshold.",
        "profiles": [profile(w, args.orders, args.seed) for w in args.workers],
    }
    report["passed"] = all(case["passed"] for case in report["profiles"])
    report["finished_at_utc"] = datetime.now(UTC).isoformat()
    encoded = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
