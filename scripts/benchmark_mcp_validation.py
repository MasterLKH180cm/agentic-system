"""Measure bounded MCP validation CPU with exact synthetic result parity.

No service, socket, model, credential or database is used. Compare a trusted
immutable repository revision with the working source in the same process.
Cold and warm schema admission are separate; timing never determines success.
"""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import gc
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
from time import perf_counter, process_time
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentic import mcp_management as current  # noqa: E402

BASELINE = "6c16d8968e33b1e9e7cfbf13a706929959beb147"
INPUT = {"type": "object", "properties": {
    "query": {"type": "string", "maxLength": 256},
    "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
    "filters": {"type": "object", "properties": {"category": {"type": "string"}},
                "additionalProperties": False},
}, "required": ["query"], "additionalProperties": False}
OUTPUT = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 256}},
          "required": ["text"], "additionalProperties": False}
ARGUMENTS = {"query": "Synthetic policy", "top_k": 3, "filters": {"category": "example"}}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def load_baseline(commit):
    if not isinstance(commit, str) or re.fullmatch(r"[a-fA-F0-9]{40}", commit) is None:
        raise ValueError("Baseline must be an immutable 40-character Git commit SHA")
    try:
        source = subprocess.check_output(["git", "show", commit + ":agentic/mcp_management.py"],
                                         cwd=ROOT, stderr=subprocess.PIPE, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Baseline source unavailable; fetch the requested commit first") from exc
    if len(source) > 1024 * 1024:
        raise ValueError("Baseline module exceeds the source size bound")
    name = "_agentic_mcp_baseline_" + commit.lower()
    module = ModuleType(name)
    sys.modules[name] = module
    try:
        exec(compile(source, commit + ":agentic/mcp_management.py", "exec"), module.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module, hashlib.sha256(source).hexdigest()


def summary(samples):
    ordered = sorted(samples)
    position = (len(ordered) - 1) * 0.95
    lower, upper = math.floor(position), math.ceil(position)
    return {"samples": len(samples), "median_ms": statistics.median(samples),
            "p95_ms": ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower),
            "min_ms": min(samples), "max_ms": max(samples), "raw_ms": samples}


def tools(distinct):
    records = []
    for number in range(64):
        input_schema, output_schema = deepcopy(INPUT), deepcopy(OUTPUT)
        if distinct:
            input_schema["title"] = "Input " + str(number)
            output_schema["title"] = "Output " + str(number)
        records.append(SimpleNamespace(name="lookup_" + str(number), description="Synthetic lookup",
                                       inputSchema=input_schema, outputSchema=output_schema, annotations=None))
    return records


class Catalog:
    def __init__(self, distinct):
        self.tools = tools(distinct)

    async def list_tools(self, cursor=None):
        require(cursor is None, "Synthetic catalog unexpectedly paginated")
        return SimpleNamespace(tools=self.tools, nextCursor=None)


class Rows:
    def __init__(self, catalog):
        self.rows = [{"id": "knowledge", "revision": 1, "definition": {
            "target_id": "service", "enabled": True, "allowed_subjects": ["alice"],
            "tools": {tool["name"]: {"enabled": True, "allowed_subjects": ["alice"]}
                      for tool in catalog["tools"][:32]},
        }, "catalog": catalog}]

    def mcp_list(self, tenant):
        return self.rows if tenant == "synthetic" else []


def workloads(module):
    sessions = {"shared": Catalog(False), "distinct": Catalog(True)}
    configured = module.MCPTarget(transport="stdio", command=sys.executable,
        allowed_tenants=["synthetic"], tools={tool.name: {"read_only": True, "idempotent": True}
                                              for tool in sessions["distinct"].tools})
    catalog = {"tools": [{"name": tool.name, "description": tool.description,
                           "input_schema": tool.inputSchema, "output_schema": tool.outputSchema,
                           "annotations": {}} for tool in sessions["distinct"].tools]}
    manager = module.MCPManager(Rows(catalog), module.MCPSettings({"service": configured}, "test"))
    snapshot = manager.snapshot("synthetic", "alice")

    def validate_pairs():
        checked = []
        for binding in snapshot[:16]:
            args = {"connection_id": "knowledge", "tool": binding["tool"], "arguments": ARGUMENTS}
            approved = module.MCPManager.validate_call(snapshot, args)
            module._arguments(approved["output_schema"], {"text": "Synthetic result"}, output=True)
            checked.append(approved)
        return checked

    return {
        "validate_16_argument_result_pairs": validate_pairs,
        "catalog_64_shared_schemas": lambda: asyncio.run(manager._catalog(sessions["shared"])),
        "catalog_64_distinct_schemas": lambda: asyncio.run(manager._catalog(sessions["distinct"])),
        "snapshot_32_bindings": lambda: manager.snapshot("synthetic", "alice"),
    }


def prepare(module, action, mode):
    cache = getattr(module, "_checked_schema", None)
    if cache is not None:
        cache.cache_clear()
    if mode == "warm":
        action()
    gc.collect()


def operation_counts(module, action, mode):
    prepare(module, action, mode)
    counts = {"schema_admissions": 0, "target_fingerprints": 0}
    check, fingerprint = module.Draft202012Validator.check_schema, module.MCPTarget.fingerprint

    def counted_check(*args, **kwargs):
        counts["schema_admissions"] += 1
        return check(*args, **kwargs)

    def counted_fingerprint(instance):
        counts["target_fingerprints"] += 1
        return fingerprint(instance)

    with patch.object(module.Draft202012Validator, "check_schema", counted_check), \
            patch.object(module.MCPTarget, "fingerprint", counted_fingerprint):
        result = action()
    cache = getattr(module, "_checked_schema", None)
    counts["cache_state"] = cache.cache_info()._asdict() if cache is not None else None
    if cache is not None:
        require(counts["cache_state"]["currsize"] <= 128, "Schema cache exceeds its bound")
    return counts, signature(result)


def benchmark_case(modules, actions, name, mode, repetitions):
    expected = signature(actions["baseline"]())
    require(signature(actions["optimized"]()) == expected, "Result differs from baseline: " + name)
    samples = {key: {"wall": [], "cpu": []} for key in modules}
    for iteration in range(repetitions):
        order = ("baseline", "optimized") if iteration % 2 == 0 else ("optimized", "baseline")
        for key in order:
            prepare(modules[key], actions[key], mode)
            cpu_started, started = process_time(), perf_counter()
            value = actions[key]()
            elapsed, cpu_elapsed = perf_counter() - started, process_time() - cpu_started
            require(signature(value) == expected, "Measured result changed: " + name)
            samples[key]["wall"].append(elapsed * 1000)
            samples[key]["cpu"].append(cpu_elapsed * 1000)
            # Keep the previous implementation's result cleanup out of the
            # next sample's assignment and timing interval.
            del value
    result = {"name": name, "schema_cache": mode, "output_parity": True, "result_sha256": expected}
    for key in modules:
        counts, digest = operation_counts(modules[key], actions[key], mode)
        require(digest == expected, "Instrumentation changed the validated result")
        result[key] = {"wall_ms": summary(samples[key]["wall"]), "cpu_ms": summary(samples[key]["cpu"]),
                       "work": counts}
    result["median_wall_speedup"] = (result["baseline"]["wall_ms"]["median_ms"]
                                     / result["optimized"]["wall_ms"]["median_ms"])
    return result


def run(args):
    if type(args.repetitions) is not int or not 1 <= args.repetitions <= 30:
        raise ValueError("Use 1..30 repetitions")
    baseline, source_hash = load_baseline(args.baseline_ref)
    modules = {"baseline": baseline, "optimized": current}
    factories = {key: workloads(module) for key, module in modules.items()}
    cases = []
    for name in factories["baseline"]:
        modes = ("cold",) if name == "snapshot_32_bindings" else ("cold", "warm")
        for mode in modes:
            cases.append(benchmark_case(modules, {key: actions[name] for key, actions in factories.items()},
                                        name, mode, args.repetitions))
    return {
        "schema_version": "mcp-validation-optimization-v1", "passed": True,
        "measured_at": datetime.now(timezone.utc).isoformat(), "baseline_commit": args.baseline_ref,
        "source_hashes": {"baseline_mcp_management_sha256": source_hash,
                          "optimized_mcp_management_sha256": hashlib.sha256(
                              (ROOT / "agentic/mcp_management.py").read_bytes()).hexdigest(),
                          "benchmark_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "packages": {name: importlib.metadata.version(name) for name in ("jsonschema", "referencing")}},
        "method": {"repetitions": args.repetitions, "order": "alternating baseline/optimized",
                   "timing": "operation only; setup, cache preparation, GC and parity hashing excluded",
                   "cold": "clear schema admission cache before each sample",
                   "warm": "clear cache, execute once, then measure a repeat",
                   "scope": "in-process synthetic validation/catalog/snapshot CPU; no database or transport",
                   "limitations": ["No end-to-end MCP, model, network or production throughput claim",
                                   "Shared-schema and distinct-schema workloads have different reuse rates",
                                   "A process-wide 128-entry cache can evict schemas under other workloads",
                                   "Timing is descriptive; parity and bounds determine benchmark success"]},
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", default=BASELINE)
    parser.add_argument("--repetitions", type=int, default=7)
    parser.add_argument("--report", type=Path, default=ROOT / "reports/testing/mcp-validation-optimization.json")
    args = parser.parse_args()
    report = run(args)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"passed": True, "cases": len(report["cases"]), "report": str(args.report)}, indent=2))


if __name__ == "__main__":
    main()
