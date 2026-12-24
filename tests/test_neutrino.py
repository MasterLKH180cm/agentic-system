"""Local Fermion HTTP and workflow contracts. Test responses contain synthetic data."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
from threading import Thread

import pytest

from agentic.config import NEUTRINO_BASE_URL, Settings, model_routes
from agentic.worker import Worker
from test_features_integration import REQUESTER, factory as factory
from test_model_failures import provider as provider

ROOT = Path(__file__).resolve().parents[1]


def load_route(monkeypatch, **changes):
    entry, = json.loads((ROOT / "examples/neutrino-2-local.routes.json").read_text())
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", json.dumps([entry | changes]))
    route, = model_routes("offline")
    return route


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("ai_start", ROOT / "scripts/ai-start.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "HOME", tmp_path)
    return module


@pytest.mark.unit
def test_shared_launcher_selects_neutrino_explicitly(launcher, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    keys = launcher.credentials()
    rag, agent = launcher.settings(keys)
    assert rag["RAGS_MODEL_PROVIDER"] == "extractive" and "AGENT_MODEL_ROUTES_JSON" not in agent
    path = launcher.HOME / "mcp-reader.json"
    assert not path.exists()
    rag, agent = launcher.settings(keys, neutrino=True)
    reader = json.loads(path.read_text())["RAGS_API_KEY"]
    assert reader not in keys.values() and not path.stat().st_mode & 0o077
    assert json.loads(rag["RAGS_KEY_ROLES_JSON"])[reader] == ["mcp_reader"]
    assert reader not in json.dumps(agent) and reader not in (launcher.HOME / "client.json").read_text()
    assert launcher.credentials(reader=True)["RAGS_API_KEY"] == reader
    for env in (rag, agent):
        assert not {"OPENAI_API_KEY", "OPENAI_BASE_URL", "TINKER_API_KEY", "HTTP_PROXY"} & env.keys()
    assert rag["RAGS_GENERATION_AUTH_MODE"] == "none" and rag["RAGS_EMBEDDING_PROVIDER"] == "local"
    assert rag["RAGS_GENERATION_PROTOCOL"] == "fermion" and rag["RAGS_GENERATION_MODEL"] == "fermion/neutrino-2"
    assert rag["RAGS_GENERATION_BASE_URL"] == NEUTRINO_BASE_URL
    for key, value in agent.items():
        monkeypatch.setenv(key, value)
    config = Settings.from_env()
    assert config.provider == "routed" and config.routes == (load_route(monkeypatch),)
    assert config.max_model_output_tokens == int(rag["RAGS_OUTPUT_BUDGET"]) == 2048
    assert config.routes[0].base_url == NEUTRINO_BASE_URL


@pytest.mark.unit
def test_neutrino_effort_and_dedicated_authentication(monkeypatch):
    for name in ("OPENAI_API_KEY_FILE", "ANTHROPIC_API_KEY_FILE", "TINKER_API_KEY_FILE"):
        monkeypatch.setenv(name, "/unselected/credentials")
    monkeypatch.setenv("AGENT_MODEL_ROUTES_JSON", '[{"preset":"neutrino-2-local","auth_mode":"none"}]')
    default, = model_routes("offline")
    assert default.api_key == "" and default.base_url == NEUTRINO_BASE_URL
    assert default.reasoning_effort == "low" and default.model == "neutrino-2"
    assert default.purposes == ("planning", "synthesis") and default.supports_json_schema
    for effort in ("none", "low", "medium", "high", "xhigh"):
        assert load_route(monkeypatch, reasoning_effort=effort).reasoning_effort == effort
    monkeypatch.setenv("FERMION_API_KEY", "local-only")
    route = load_route(monkeypatch, auth_mode="required", api_key_env="FERMION_API_KEY")
    assert route.api_key == "local-only"


@pytest.mark.unit
@pytest.mark.parametrize("override", [
    {"auth_mode": "required"}, {"api_key_env": "OPENAI_API_KEY"},
    {"model": "other"}, {"model": None}, {"provider": "anthropic"},
    {"purposes": ["evaluation"]}, {"supports_json_schema": False},
    {"output_token_parameter": "max_completion_tokens"}, {"reasoning_effort": "minimal"},
    {"reasoning_effort": "max"}, {"reasoning_effort": 0.5}, {"reasoning_effort": None},
    {"base_url": ""}, {"base_url": "http://localhost:18082/v1"},
    {"base_url": "http://127.0.0.1:18082/v1?key=x"}, {"base_url": "http://0.0.0.0/v1"},
    {"base_url": "https://example.invalid/v1", "auth_mode": "required", "api_key_env": "EXPLICIT"},
])
def test_neutrino_invalid_routes_fail_before_secret_lookup(monkeypatch, override):
    monkeypatch.setenv("EXPLICIT_FILE", "/missing/must-not-read")
    with pytest.raises(ValueError):
        load_route(monkeypatch, **override)


@pytest.mark.integration
def test_launcher_probes_only_local_model_listing_and_rejects_redirects(launcher, monkeypatch):
    calls = []
    responses = [(200, b'{"data":[{"id":"neutrino-2","context_window":32768}]}'),
                 (302, b""), (401, b"private"), (200, b"not JSON"), (200, b"{}" + b" " * 65536),
                 (200, b'{"data":[{"id":"other","context_window":32768}]}'),
                 (200, b'{"data":[{"id":"neutrino-2","context_window":1024}]}')]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization")))
            status, body = responses.pop(0)
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/untrusted")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(launcher, "FERMION_PORT", server.server_port)
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            launcher.check_neutrino()
            for _ in range(6):
                with pytest.raises(RuntimeError, match="fermion serve") as error:
                    launcher.check_neutrino()
                assert "private" not in str(error.value)
        finally:
            server.shutdown()
            thread.join(timeout=2)
    assert calls == [("/v1/models", None)] * 7


def reply(value, **changes):
    data = {"model": "neutrino-2", "choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": json.dumps(value), "reasoning_content": "private scratchpad"}}],
        "usage": {"prompt_tokens": 15, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 4}}}
    return json.dumps(data | changes).encode()


@pytest.mark.integration
async def test_neutrino_plan_tool_synthesis_and_accounting(provider, factory, monkeypatch):
    model, _, _, state = provider
    route = load_route(monkeypatch, base_url=model.config.routes[0].base_url)
    client, app, _ = factory(provider="routed", routes=(route,), max_model_tokens=24576)
    result = client.post("/workflows", headers=REQUESTER, json={"goal": "Calculate 6 times 7"})
    assert result.status_code == 202
    run_id = result.json()["id"]
    worker = Worker(app.state.store, app.state.tools)
    state["replies"]["primary"]["body"] = reply({"steps": [
        {"id": "multiply", "tool": "math.calculate", "args": {"expression": "6*7"}, "depends_on": []},
        {"id": "answer", "tool": "model.summarize", "args": {}, "depends_on": ["multiply"]},
    ]})
    assert await worker.once() == 1
    assert len(app.state.store.get("tenant-a", run_id)["steps"]) == 3
    state["replies"]["primary"]["body"] = reply({
        "outcome": "success", "text": "42", "cited_ids": [], "refusal_reason": None,
    })
    assert await worker.once() == 1
    assert await worker.once() == 1
    run = app.state.store.get("tenant-a", run_id)
    assert run["status"] == "completed" and run["steps"][-1]["result"]["answer"] == "42"
    assert "private scratchpad" not in json.dumps(run)
    assert app.state.store.usage("tenant-a", run_id)["charged_tokens"] == 48
    assert len(state["calls"]) == 2
    for call in state["calls"]:
        body = call["payload"]
        assert call["path"] == "/primary/chat/completions" and "authorization" not in call["headers"]
        assert body["model"] == "neutrino-2" and body["reasoning_effort"] == "low"
        assert body["response_format"]["type"] == "json_schema" and body["max_tokens"] == 1000
        assert "tools" not in body and "max_completion_tokens" not in body


@pytest.mark.integration
@pytest.mark.parametrize("fault", ["wrong-model", "truncation", "no-finish", "private-only", "native", "schema"])
async def test_neutrino_bad_replies_remain_charged(provider, monkeypatch, fault):
    model, store, run_id, state = provider
    route = load_route(monkeypatch, base_url=model.config.routes[0].base_url)
    model.config = replace(model.config, routes=(route,))
    payload = json.loads(reply({"value": 1}))
    choice = payload["choices"][0]
    if fault == "wrong-model":
        payload["model"] = "other"
    elif fault == "truncation":
        choice["finish_reason"] = "length"
    elif fault == "no-finish":
        del choice["finish_reason"]
    elif fault == "private-only":
        choice["message"]["content"] = None
    elif fault == "native":
        choice["message"]["tool_calls"] = [{"id": "unexpected"}]
    else:
        choice["message"]["content"] = '{"value":"invalid"}'
    state["replies"]["primary"]["body"] = json.dumps(payload).encode()
    schema = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
    with pytest.raises(ValueError) as error:
        await model.complete("System", "Question", tenant="tenant-a", run_id=run_id, response_schema=schema)
    assert "private scratchpad" not in str(error.value)
    assert store.usage("tenant-a", run_id)["charged_tokens"] == 24 and len(state["calls"]) == 1
