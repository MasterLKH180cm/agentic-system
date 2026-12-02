"""The offline benchmark fails on changed results and records honest scope."""
from argparse import Namespace
import hashlib
import importlib.util
from pathlib import Path
import subprocess

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def harness():
    spec = importlib.util.spec_from_file_location("mcp_validation_benchmark", ROOT / "scripts/benchmark_mcp_validation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value", [0, 31, True, 1.5])
def test_benchmark_repetitions_are_bounded_before_loading_history(value, monkeypatch):
    module = harness()
    monkeypatch.setattr(module, "load_baseline", lambda *_: pytest.fail("Invalid workload loaded code"))
    with pytest.raises(ValueError, match="repetitions"):
        module.run(Namespace(baseline_ref="unused", repetitions=value))


@pytest.mark.parametrize("reference", ["HEAD", "main", "-x", "a" * 39, "g" * 40])
def test_baseline_requires_an_immutable_commit(reference):
    with pytest.raises(ValueError, match="immutable"):
        harness().load_baseline(reference)


def test_result_mismatch_fails_before_recording_timings():
    module = harness()
    with pytest.raises(AssertionError, match="differs from baseline"):
        module.benchmark_case({}, {"baseline": lambda: {"value": 1}, "optimized": lambda: {"value": 2}},
                              "changed-result", "cold", 1)


def test_complete_local_report_uses_checkout_history_and_separates_cold_warm_scope():
    # HEAD is present in ordinary shallow CI checkouts; no remote fetch or
    # external baseline commit is needed to verify this harness's contract.
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = harness().run(Namespace(baseline_ref=head, repetitions=1))
    assert report["passed"] and report["baseline_commit"] == head
    assert report["method"]["repetitions"] == 1
    assert "no database or transport" in report["method"]["scope"]
    assert len(report["cases"]) == 7
    assert len({(case["name"], case["schema_cache"]) for case in report["cases"]}) == 7
    for case in report["cases"]:
        assert case["output_parity"] and len(case["result_sha256"]) == 64
        for implementation in ("baseline", "optimized"):
            sample = case[implementation]
            assert sample["wall_ms"]["samples"] == len(sample["wall_ms"]["raw_ms"]) == 1
            assert sample["cpu_ms"]["samples"] == 1
            assert sample["work"]["schema_admissions"] >= 0
            if sample["work"]["cache_state"] is not None:
                assert sample["work"]["cache_state"]["currsize"] <= 128
    assert len(report["source_hashes"]["baseline_mcp_management_sha256"]) == 64
    assert len(report["source_hashes"]["optimized_mcp_management_sha256"]) == 64
    assert report["source_hashes"]["benchmark_script_sha256"] == hashlib.sha256(
        (ROOT / "scripts/benchmark_mcp_validation.py").read_bytes()).hexdigest()
