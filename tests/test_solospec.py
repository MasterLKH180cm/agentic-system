"""Contracts for the optional Qwen3.8 SoloSpec inference service."""
import json
from pathlib import Path

import pytest

from agentic.config import Settings, model_routes
from agentic.model import ModelGateway

EXAMPLE = (Path(__file__).parents[1] / "examples/solospec.routes.json").read_text()


@pytest.mark.unit
@pytest.mark.parametrize("override", [
    {"auth_mode": "required", "api_key_env": "SOLO_KEY", "base_url": "http://gpu.invalid/v1"},
    {"auth_mode": "required"}, {"supports_json_schema": True}, {"purposes": ["planning"]},
    {"reasoning_effort": "high"}, {"output_token_parameter": "max_completion_tokens"},
    {"base_url": ""}, {"model": ""}, {"provider": "anthropic"}, {"api_key_env": "OPENAI_API_KEY"},
])
def test_incompatible_route_rejected_before_credentials(monkeypatch, override):
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", json.dumps([{**json.loads(EXAMPLE)[0], **override}]))
    with pytest.raises(ValueError):
        model_routes("offline", credential_loader=lambda _: pytest.fail("unexpected credential read"))


@pytest.mark.unit
def test_existing_planner_and_dedicated_synthesis(monkeypatch):
    monkeypatch.setenv("SOLO_KEY", "fixture")
    routes = [{"preset": "inkling-local", "auth_mode": "none", "purposes": ["planning", "evaluation"]},
              {"preset": "solospec-qwen38", "api_key_env": "SOLO_KEY", "base_url": "https://gpu.invalid/v1"}]
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", json.dumps(routes))
    gateway = ModelGateway(Settings.from_env())
    assert gateway.routes("synthesis")[0].api_key == "fixture"
    assert not gateway.routes("planning")[0].solospec_qwen38


@pytest.mark.integration
async def test_solospec_chat(monkeypatch):
    import httpx

    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", EXAMPLE)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://other.invalid")
    gateway = ModelGateway(Settings.from_env())

    async def send(client, request, **kwargs):
        assert str(request.url) == "http://127.0.0.1:30000/v1/chat/completions"
        assert "authorization" not in request.headers
        assert json.loads(request.content) == {
            "model": "qwen38-nvfp4-solospec-v1", "max_tokens": gateway.config.max_model_output_tokens,
            "messages": [{"role": "system", "content": "policy"}, {"role": "user", "content": "question"}],
            "temperature": 0, "chat_template_kwargs": {"enable_thinking": False},
        }
        return httpx.Response(200, request=request, json={
            "choices": [{"message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    from agentic.planner import plan

    steps = await plan("What is the session timeout?", gateway)
    assert [step.tool for step in steps] == ["rag.search", "model.summarize"]
    assert await gateway.complete("policy", "question") == "answer"
    with pytest.raises(ValueError, match="No model route"):
        gateway.routes("planning")


@pytest.mark.unit
@pytest.mark.parametrize("bad_answer", ["not-json", "30 minutes [unknown]", "30 minutes and 90 days [policy-0]"])
async def test_latency_probe_rejects_invalid_evidence(monkeypatch, bad_answer):
    from scripts.check_solospec import measure

    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", EXAMPLE)
    gateway = ModelGateway(Settings.from_env())

    async def complete(system, message):
        if bad_answer == "not-json":
            return bad_answer
        return json.dumps({"outcome": "success", "answer": bad_answer, "cited_ids": ["policy-0"],
                           "refusal_reason": None})

    monkeypatch.setattr(gateway, "complete", complete)
    with pytest.raises(ValueError):
        await measure(gateway)
