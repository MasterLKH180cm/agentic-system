"""Operator-only Qwen3 GGUF launcher and matched decoding calibration."""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import file_digest
from pathlib import Path
from statistics import median

import httpx

from agentic.evidence import strict_json_loads, validate_synthesis
from agentic.model import response_format, response_text, validate_structured_text
from agentic.tools import SYNTHESIS_TEXT_SYSTEM, _render_synthesis_text, _synthesis_response_schema

MODEL = "qwen/Qwen3-1.7B"
MODEL_BYTES = 1_834_426_016
SHA256 = "061b54daade076b5d3362dac252678d17da8c68f07560be70818cace6590cb1a"
AR = "none"
NGRAM = "ngram-simple"


def runtime_env():
    # Avoid ambient llama-server overrides, inherited model credentials and proxy settings.
    return {
        k: v
        for k, v in os.environ.items()
        if k
        in {
            "PATH",
            "HOME",
            "LD_LIBRARY_PATH",
            "CUDA_VISIBLE_DEVICES",
            "HIP_VISIBLE_DEVICES",
            "ROCR_VISIBLE_DEVICES",
            "GGML_VK_VISIBLE_DEVICES",
            "TMPDIR",
            "SystemRoot",
        }
    }


def cpu_count():
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def devices(server):
    probe = subprocess.run(
        [server, "--list-devices"], env=runtime_env(), capture_output=True, text=True, timeout=15, check=True
    )
    listing = (probe.stdout + probe.stderr).partition("Available devices:")[2]
    return re.findall(r"(?m)^\s*((?:CUDA|ROCm|Vulkan|Metal|SYCL|MUSA)\d*):", listing)


def command(server, model, threads, layers, strategy, port):
    args = [
        server,
        "--model",
        str(model),
        "--alias",
        MODEL,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--threads",
        str(threads),
        "--parallel",
        "1",
        "--ctx-size",
        "4096",
        "--no-webui",
        "--no-slots",
        "--no-cache-prompt",
        "--cache-ram",
        "0",
        "--no-context-shift",
        "--jinja",
        "--reasoning-format",
        "deepseek",
        "--reasoning",
        "off",
        "--seed",
        "42",
        "--temp",
        "0",
        "--spec-type",
        strategy,
        "--log-disable",
    ]
    if layers == "0":
        args += ["--device", "none", "--no-op-offload"]
    args += ["--gpu-layers", layers, "--fit", "on" if layers == "auto" else "off"]
    if strategy == NGRAM:
        args += ["--spec-ngram-simple-size-n", "4", "--spec-ngram-simple-size-m", "8"]
    return args


@contextmanager
def trial_server(build, strategy):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with subprocess.Popen(build(strategy, port), env=runtime_env()) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=90) as client:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError("llama-server exited during calibration")
                    try:
                        ready = client.get("/health", timeout=1).status_code == 200
                    except (httpx.ConnectError, httpx.TimeoutException):
                        ready = False
                    if ready and process.poll() is None:
                        yield client
                        return
                    time.sleep(0.2)
                raise RuntimeError("llama-server readiness timeout")
        finally:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@dataclass(frozen=True)
class Sample:
    latency_ms: float
    output_tokens: int
    draft_tokens: int
    accepted_tokens: int


def sample(client, i):
    minutes = (30, 15, 45, 20, 60, 90)[i % 6]
    identifier = f"policy-{i}"
    phrase = f"{minutes} minutes"
    source = {
        "chunk_id": identifier,
        "document_id": "policy",
        "text": f"Session timeout is {phrase} after inactivity.",
    }
    prompt = {
        "question": "How long is the session timeout? Use digits and units.",
        "sources": [source],
        "observations": [],
    }
    fmt = response_format(_synthesis_response_schema([identifier]))
    body = {
        "model": MODEL,
        "max_tokens": 256,
        "response_format": fmt,
        "messages": [
            {"role": "system", "content": SYNTHESIS_TEXT_SYSTEM},
            {"role": "user", "content": json.dumps(prompt)},
        ],
    }
    start = time.perf_counter()
    data = client.post("/v1/chat/completions", json=body).raise_for_status().json()
    latency = (time.perf_counter() - start) * 1000
    if not isinstance(data, dict) or not isinstance(data.get("timings", {}), dict):
        raise TypeError("Malformed local completion")
    text = response_text("openai", data)
    validate_structured_text(text, fmt)
    envelope = _render_synthesis_text(strict_json_loads(text), [source])
    if envelope.outcome != "success" or phrase not in envelope.answer.lower():
        raise ValueError("Incorrect synthesis")
    validate_synthesis(envelope.answer, [source], [])
    timings = data.get("timings", {})
    output = data["usage"]["completion_tokens"]
    drafts, accepted = timings.get("draft_n", 0), timings.get("draft_n_accepted", 0)
    if (
        any(type(x) is not int for x in (output, drafts, accepted))
        or not 0 < output <= 256
        or not 0 <= accepted <= min(output, drafts)
    ):
        raise ValueError("Invalid generation counters")
    return envelope.answer, Sample(round(latency, 3), output, drafts, accepted)


def trial(build, strategy, count):
    with trial_server(build, strategy) as client:
        sample(client, 0)
        answers, records = zip(*(sample(client, i) for i in range(1, count + 1)))
    latencies = [r.latency_ms for r in records]
    return answers, {
        "median_ms": median(latencies),
        "worst_ms": max(latencies),
        "samples": [asdict(r) for r in records],
    }


def calibrate(build, count):
    answers, baseline = trial(build, AR, count)
    report = {AR: baseline, "selected": AR}
    try:
        candidate, stats = trial(build, NGRAM, count)
    except (ValueError, RuntimeError, httpx.HTTPError, KeyError, TypeError, OSError) as exc:
        return {**report, "reason": type(exc).__name__}
    report[NGRAM] = stats
    if candidate != answers:
        report["reason"] = "answer_mismatch"
    elif not any(row["accepted_tokens"] > 0 for row in stats["samples"]):
        report["reason"] = "no_verified_acceptance"
    elif stats["median_ms"] > baseline["median_ms"] * 0.95 or stats["worst_ms"] > baseline["worst_ms"] * 1.1:
        report["reason"] = "latency_gate"
    else:
        report.update(selected=NGRAM, reason="validated_gain")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="llama-server")
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--threads", type=int, default=min(8, cpu_count()))
    parser.add_argument("--gpu-layers", default="auto", help="auto, 0 for CPU, or 1..29")
    parser.add_argument("--strategy", choices=["auto", AR, NGRAM], default="auto")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--benchmark-only", action="store_true")
    args = parser.parse_args()
    server = shutil.which(args.server)
    if not server or not 1 <= args.threads <= cpu_count() or not 3 <= args.samples <= 30:
        parser.error("Require executable llama-server, available threads and 3..30 samples")
    if args.benchmark_only and args.strategy != "auto":
        parser.error("--benchmark-only requires auto strategy")
    if args.gpu_layers not in ["auto", *map(str, range(30))]:
        parser.error("Invalid GPU layer count")
    available = devices(server) if args.gpu_layers != "0" else []
    layers = args.gpu_layers if available else "0"
    if not available and args.gpu_layers not in ("0", "auto"):
        parser.error("Requested GPU offload without a visible accelerator")
    if not args.model.is_file() or args.model.stat().st_size != MODEL_BYTES:
        parser.error("Expected Qwen3-1.7B-Q8_0.gguf")
    with args.model.open("rb") as weights:
        if file_digest(weights, "sha256").hexdigest() != SHA256:
            parser.error("Qwen model checksum mismatch")

    def build(strategy, port):
        return command(server, args.model.resolve(), args.threads, layers, strategy, port)

    result = {"selected": args.strategy}
    if args.strategy == "auto":
        result = calibrate(build, args.samples)
    print(
        json.dumps(
            {
                "model_sha256": SHA256,
                "threads": args.threads,
                "devices": available,
                "gpu_layers": layers,
                **result,
            }
        ),
        flush=True,
    )
    if not args.benchmark_only:
        os.execve(server, build(result["selected"], 18080), runtime_env())


if __name__ == "__main__":
    main()
