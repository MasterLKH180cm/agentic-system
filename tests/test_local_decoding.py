"""Local runtime selection and structured generation contracts."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentic.config import model_routes
from scripts import local_decoding as local

pytestmark = pytest.mark.unit


def test_local_example(monkeypatch):
    example = Path(__file__).parents[1] / "examples/qwen-local.routes.json"
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", example.read_text())
    (route,) = model_routes("offline", credential_loader=lambda _: pytest.fail("ambient key read"))
    assert route.model == local.MODEL and route.supports_json_schema
    assert route.base_url == "http://127.0.0.1:18080/v1"
    assert route.local_qwen3 and route.purposes == ("synthesis",)


@pytest.mark.parametrize(
    "listing,expected",
    [
        ("  (none)", []),
        ("  CUDA0: device (512 MiB free)\n  CUDA1: device", ["CUDA0", "CUDA1"]),
        ("  Metal: M4", ["Metal"]),
        ("CPU: CPU", []),
    ],
)
def test_enumerate_runtime_devices(monkeypatch, listing, expected):
    monkeypatch.setenv("LLAMA_ARG_HOST", "0.0.0.0")
    monkeypatch.setenv("OPENAI_API_KEY", "never-pass")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")

    def probe(args, **kwargs):
        assert args == ["llama-server", "--list-devices"]
        assert "LLAMA_ARG_HOST" not in kwargs["env"] and "OPENAI_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == "1"
        return SimpleNamespace(stdout="", stderr="Available devices:\n" + listing)

    monkeypatch.setattr(local.subprocess, "run", probe)
    assert local.devices("llama-server") == expected


@pytest.mark.parametrize("layers", ["0", "auto", "10"])
def test_isolated_command(layers):
    args = local.command("server", "one file.gguf", 4, layers, local.NGRAM, 18080)
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--gpu-layers") + 1] == layers
    assert ("--no-op-offload" in args) == (layers == "0")
    assert "--no-cache-prompt" in args and "--no-webui" in args
    assert args[args.index("--spec-type") + 1] == "ngram-simple"
    assert "one file.gguf" in args


@pytest.mark.parametrize(
    "latency,worst,accepted,answer,reason",
    [
        (95, 109, 3, "a", "validated_gain"),
        (96, 101, 1, "a", "latency_gate"),
        (90, 111, 1, "a", "latency_gate"),
        (80, 100, 0, "a", "no_verified_acceptance"),
        (80, 100, 2, "b", "answer_mismatch"),
    ],
)
def test_selection(monkeypatch, latency, worst, accepted, answer, reason):
    def trial(build, strategy, count):
        if strategy == local.AR:
            return ("a",), {"median_ms": 100, "worst_ms": 100}
        return (answer,), {
            "median_ms": latency,
            "worst_ms": worst,
            "samples": [{"accepted_tokens": accepted}],
        }

    monkeypatch.setattr(local, "trial", trial)
    report = local.calibrate(None, 5)
    assert report["reason"] == reason
    assert report["selected"] == (local.NGRAM if reason == "validated_gain" else local.AR)


def test_never_promote_errors(monkeypatch):
    def fail(build, strategy, count):
        if strategy == local.AR and count == 3:
            return (), {}
        raise ValueError("confidential")

    monkeypatch.setattr(local, "trial", fail)
    with pytest.raises(ValueError):
        local.calibrate(None, 4)
    result = local.calibrate(None, 3)
    assert result["selected"] == local.AR and "confidential" not in str(result)


@pytest.mark.parametrize(
    "answer,accepted,valid",
    [
        ("30 minutes", 1, True),
        ("30 minutes or 60 days", 1, False),
        ("30 minutes", 3, False),
        ("15 minutes", 0, False),
    ],
)
def test_sample_validates_citations_and_counters(answer, accepted, valid):
    def serve(request):
        body = json.loads(request.content)
        assert body["response_format"]["type"] == "json_schema"
        content = json.dumps(
            {"text": answer, "outcome": "success", "cited_ids": ["policy-0"], "refusal_reason": None}
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 40},
                "timings": {"draft_n": 2, "draft_n_accepted": accepted},
            },
        )

    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(serve)) as client:
        if valid:
            text, sample = local.sample(client, 0)
            assert text == "30 minutes [policy-0]" and sample.accepted_tokens == 1
        else:
            with pytest.raises(ValueError):
                local.sample(client, 0)


@pytest.mark.parametrize(
    "gpus,requested,expected",
    [
        ([], "auto", "0"),
        (["CUDA0"], "auto", "auto"),
        (["CUDA0"], "10", "10"),
        (["CUDA0"], "0", "0"),
        ([], "8", None),
    ],
)
def test_runtime_selection(monkeypatch, tmp_path, gpus, requested, expected):
    import sys

    weights = tmp_path / "weights"
    weights.write_bytes(b"")
    monkeypatch.setattr(local.shutil, "which", lambda _: "server")
    monkeypatch.setattr(local, "devices", lambda _: gpus)
    monkeypatch.setattr(
        sys, "argv", ["launcher", "--model", str(weights), "--gpu-layers", requested, "--benchmark-only"]
    )
    if expected is None:
        with pytest.raises(SystemExit, match="2"):
            local.main()
        return
    monkeypatch.setattr(local, "MODEL_BYTES", 0)
    monkeypatch.setattr(local, "file_digest", lambda *_: SimpleNamespace(hexdigest=lambda: local.SHA256))

    def calibrate(build, count):
        args = build(local.AR, 20000)
        assert args[args.index("--gpu-layers") + 1] == expected
        return {"selected": local.AR}

    monkeypatch.setattr(local, "calibrate", calibrate)
    monkeypatch.setattr(local.os, "execve", lambda *_: pytest.fail("benchmark started server"))
    local.main()


async def test_standalone_uses_deterministic_retrieval(monkeypatch):
    from agentic.config import Settings
    from agentic.model import ModelGateway
    from agentic.planner import plan

    example = Path(__file__).parents[1] / "examples/qwen-local.routes.json"
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", example.read_text())
    gateway = ModelGateway(Settings.from_env())
    steps = await plan("What is the session timeout?", gateway)
    assert [step.tool for step in steps] == ["rag.search", "model.summarize"]


@pytest.mark.parametrize(
    "override",
    [
        {"supports_json_schema": False},
        {"purposes": ["planning"]},
        {"auth_mode": "required"},
        {"base_url": "http://gpu.invalid/v1"},
        {"output_token_parameter": "max_completion_tokens"},
    ],
)
def test_reject_incompatible_preset(monkeypatch, override):
    entry = {"preset": "qwen3-local", "auth_mode": "none", **override}
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", json.dumps([entry]))
    with pytest.raises(ValueError):
        model_routes("offline", credential_loader=lambda _: pytest.fail("ambient key read"))


def test_trial_releases_process_on_inference_timeout(monkeypatch):
    from unittest.mock import MagicMock

    process = MagicMock()
    process.poll.return_value = None
    process.__enter__.return_value = process
    monkeypatch.setattr(local.subprocess, "Popen", lambda *args, **kwargs: process)
    client = MagicMock()
    client.__enter__.return_value = client
    client.get.return_value.status_code = 200
    monkeypatch.setattr(local.httpx, "Client", lambda **kwargs: client)
    with pytest.raises(httpx.ReadTimeout), local.trial_server(lambda strategy, port: ["server"], local.NGRAM):
        raise httpx.ReadTimeout("synthetic timeout")
    process.terminate.assert_called_once()
    process.wait.assert_called_once_with(timeout=8)
    client.get.assert_called_once()
