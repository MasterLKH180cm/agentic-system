"""MCP management authorization, optimistic updates and discovery boundaries."""
from dataclasses import replace
import json
import sys

from fastapi.testclient import TestClient
import pytest

from agentic.api import create_app
from agentic.auth import Authenticator
from agentic.config import Settings
from agentic.features import Features
from agentic.mcp_management import MCPContractError, MCPSettings, MCPTarget

pytestmark = pytest.mark.integration

CATALOG = {"tools": [{"name": "lookup", "description": "Look up a fixture record",
                      "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                                       "required": ["query"], "additionalProperties": False},
                      "annotations": {"readOnlyHint": True}}]}


def bearer(token):
    return {"Authorization": "Bearer " + token}


def definition(label="Knowledge"):
    return {"label": label, "target_id": "fixture", "enabled": False, "allowed_subjects": [], "tools": {}}


@pytest.fixture
def app(tmp_path, monkeypatch):
    for name in ("AGENT_DATABASE_URL", "AGENT_REDIS_URL", "AGENT_FEATURES_FILE", "AGENT_FEATURES_JSON",
                 "AGENT_OIDC_ISSUER", "AGENT_OIDC_AUDIENCE", "AGENT_OIDC_JWKS_URL", "AGENT_MODEL_ROUTES_JSON"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_ENV", "test")
    monkeypatch.setenv("AGENT_KEYS_JSON", '{"user-a":"a","user-b":"b"}')
    monkeypatch.setenv("AGENT_RAG_KEYS_JSON", '{"a":"rag-a","b":"rag-b"}')
    monkeypatch.setenv("AGENT_APPROVER_KEYS_JSON", '{"approver-a":"a","approver-b":"b"}')
    monkeypatch.setenv("AGENT_MCP_ADMIN_KEYS_JSON", '{"manager-a":"a","manager-b":"b"}')
    monkeypatch.setenv("AGENT_RATE_DB_PATH", str(tmp_path / "limits.db"))
    monkeypatch.setenv("AGENT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("AGENT_DB_PATH", str(tmp_path / "workflows.db"))
    monkeypatch.setenv("AGENT_MODEL_PROVIDER", "offline")
    monkeypatch.setenv("AGENT_WEBHOOKS_JSON", "{}")
    script = tmp_path / "fixture_mcp.py"
    script.write_text("# The management tests replace discovery, never launch this file.\n")
    target = {"label": "Fixture", "transport": "stdio", "allowed_tenants": ["a"],
              "command": sys.executable, "args": [str(script)],
              "tools": {"lookup": {"read_only": True, "idempotent": True}}}
    replacement = {**target, "tools": {"search": {"read_only": True, "idempotent": True}}}
    monkeypatch.setenv("AGENT_MCP_TARGETS_JSON", json.dumps({"fixture": target, "replacement": replacement}))
    return create_app(Settings.from_env())


def create(client, connection_id="knowledge", **changes):
    payload = {**definition(), **changes}
    response = client.post("/mcp/connections", headers=bearer("manager-a"),
                           json={"id": connection_id, "definition": payload})
    assert response.status_code == 201, response.text
    return response.json()


def discover(app, client, monkeypatch, row):
    async def fixture_catalog(tenant, value):
        assert tenant == "a"
        return CATALOG
    monkeypatch.setattr(app.state.mcp_manager, "discover", fixture_catalog)
    response = client.post(f"/mcp/connections/{row['id']}/discover", headers=bearer("manager-a"),
                           json={"expected_revision": row["revision"]})
    assert response.status_code == 200, response.text
    return response.json()


def grant(client, row):
    subject = client.get("/mcp/capabilities", headers=bearer("user-a")).json()["subject"]
    value = {**row["definition"], "enabled": True, "allowed_subjects": [subject],
             "tools": {"lookup": {"enabled": True, "allowed_subjects": [subject], "require_approval": False}}}
    response = client.put(f"/mcp/connections/{row['id']}", headers=bearer("manager-a"),
                          json={"expected_revision": row["revision"], "definition": value})
    assert response.status_code == 200, response.text
    return response.json()


def test_distinct_admin_role_and_tenant_boundaries(app):
    with TestClient(app) as client:
        assert client.get("/mcp/connections").status_code == 401
        capabilities = client.get("/mcp/capabilities", headers=bearer("manager-a")).json()
        assert capabilities["can_manage"] and not capabilities["can_use"]
        assert capabilities["scopes"] == ["mcp:manage", "mcp:read"]
        assert capabilities["profiles"][0]["id"] in {"fixture", "replacement"}
        assert "command" not in json.dumps(capabilities)
        requester = client.get("/mcp/capabilities", headers=bearer("user-a")).json()
        assert requester["can_use"] and not requester["can_manage"]
        for token in ("user-a", "approver-a"):
            response = client.post("/mcp/connections", headers=bearer(token),
                                   json={"id": "forbidden", "definition": definition()})
            assert response.status_code == 403
        row = create(client)
        assert client.get("/mcp/connections", headers=bearer("user-a")).json() == [row]
        assert client.get("/mcp/connections", headers=bearer("manager-b")).json() == []
        assert client.get("/mcp/connections/knowledge", headers=bearer("manager-b")).status_code == 404
        assert client.get("/mcp/capabilities", headers=bearer("manager-b")).json()["profiles"] == []
        assert client.post("/workflows", headers=bearer("manager-a"),
                           json={"goal": "Calculate 6 * 7"}).status_code == 403


def test_updates_are_revision_guarded_and_targets_cannot_be_injected(app, monkeypatch):
    with TestClient(app) as client:
        original = create(client)
        row = grant(client, discover(app, client, monkeypatch, original))
        bad = client.put("/mcp/connections/knowledge", headers=bearer("manager-a"),
                         json={"expected_revision": original["revision"], "definition": original["definition"]})
        assert bad.status_code == 409
        injection = {**row["definition"], "url": "https://private-rejected-value.invalid/mcp"}
        response = client.put("/mcp/connections/knowledge", headers=bearer("manager-a"),
                              json={"expected_revision": row["revision"], "definition": injection})
        assert response.status_code == 422
        assert "private-rejected-value" not in response.text
        assert app.state.store.mcp_get("a", "knowledge") == row
        replacement = {**row["definition"], "target_id": "replacement"}
        changed = client.put("/mcp/connections/knowledge", headers=bearer("manager-a"),
                             json={"expected_revision": row["revision"], "definition": replacement}).json()
        assert changed["definition"]["tools"] == {}
        assert changed["catalog"] == {"tools": []}
        assert changed["revision"] == row["revision"] + 1


def test_discovery_clears_grants_and_does_not_overwrite_a_concurrent_change(app, monkeypatch):
    with TestClient(app) as client:
        row = grant(client, discover(app, client, monkeypatch, create(client)))
        refreshed = discover(app, client, monkeypatch, row)
        assert refreshed["definition"]["tools"] == {}
        assert refreshed["revision"] == row["revision"] + 1

        async def racing_discovery(tenant, value):
            app.state.store.mcp_put("a", "knowledge", {**value, "label": "Concurrent edit"},
                                    refreshed["catalog"], refreshed["revision"], "another-manager")
            return {"tools": []}

        monkeypatch.setattr(app.state.mcp_manager, "discover", racing_discovery)
        response = client.post("/mcp/connections/knowledge/discover", headers=bearer("manager-a"),
                               json={"expected_revision": refreshed["revision"]})
        assert response.status_code == 409
        persisted = app.state.store.mcp_get("a", "knowledge")
        assert persisted["definition"]["label"] == "Concurrent edit"
        assert persisted["catalog"] == refreshed["catalog"]


def test_failed_discovery_never_echoes_remote_errors_or_changes_grants(app, monkeypatch):
    with TestClient(app) as client:
        row = grant(client, discover(app, client, monkeypatch, create(client)))

        async def failure(tenant, value):
            raise RuntimeError("Bearer private-upstream-secret at https://private-target.invalid")

        monkeypatch.setattr(app.state.mcp_manager, "discover", failure)
        response = client.post("/mcp/connections/knowledge/discover", headers=bearer("manager-a"),
                               json={"expected_revision": row["revision"]})
        assert response.status_code == 502
        assert "private" not in response.text and "Bearer" not in response.text
        assert app.state.store.mcp_get("a", "knowledge") == row


def test_import_is_atomic_and_export_contains_only_user_managed_definitions(app):
    with TestClient(app) as client:
        row = create(client)
        entries = [{"id": "new", "expected_revision": 0, "definition": definition()},
                   {"id": "knowledge", "expected_revision": 0, "definition": definition("Updated")}]
        response = client.post("/mcp/import", headers=bearer("manager-a"), json={"connections": entries})
        assert response.status_code == 409
        assert app.state.store.mcp_get("a", "new") is None
        assert app.state.store.mcp_get("a", "knowledge") == row
        entries[1]["expected_revision"] = row["revision"]
        response = client.post("/mcp/import", headers=bearer("manager-a"), json={"connections": entries})
        assert response.status_code == 200, response.text
        exported = client.get("/mcp/export", headers=bearer("manager-a"))
        assert set(exported.json()) == {"connections"}
        assert all(set(entry) == {"id", "expected_revision", "definition"} for entry in exported.json()["connections"])
        assert "command" not in exported.text and "catalog" not in exported.text
        assert client.get("/mcp/export", headers=bearer("user-a")).status_code == 403
        events = client.get("/mcp/events", headers=bearer("manager-a")).json()
        assert len(events) == 3
        assert client.get("/mcp/events", headers=bearer("manager-b")).json() == []


def test_delete_revokes_existing_revision_and_never_reuses_identifier(app):
    with TestClient(app) as client:
        row = create(client)
        response = client.delete("/mcp/connections/knowledge?expected_revision=1", headers=bearer("manager-a"))
        assert response.status_code == 200 and response.json()["revision"] == row["revision"] + 1
        assert client.get("/mcp/connections/knowledge", headers=bearer("manager-a")).status_code == 404
        response = client.post("/mcp/connections", headers=bearer("manager-a"),
                               json={"id": "knowledge", "definition": definition()})
        assert response.status_code == 409


def test_disabled_feature_keeps_inspection_without_enabling_management(app, monkeypatch):
    settings = replace(app.state.authenticator.config, features=Features({"mcp_client": False}))
    disabled = create_app(settings)

    def forbidden_snapshot(*args):
        raise AssertionError("Disabled MCP must not affect otherwise allowed agent workflows")

    monkeypatch.setattr(disabled.state.mcp_manager, "snapshot", forbidden_snapshot)
    with TestClient(disabled) as client:
        capabilities = client.get("/mcp/capabilities", headers=bearer("manager-a")).json()
        assert not capabilities["enabled"] and not capabilities["can_manage"]
        assert capabilities["profiles"] == []
        response = client.get("/mcp/connections", headers=bearer("manager-a"))
        assert response.status_code == 403 and response.json()["detail"]["feature"] == "mcp_client"
        workflow = client.post("/workflows", headers=bearer("user-a"),
                               json={"goal": "Calculate 6 * 7", "runtime_mode": "agent_loop"})
        assert workflow.status_code == 202, workflow.text
        recorded = disabled.state.store.get("a", workflow.json()["id"])
        assert recorded["specification"]["mcp_bindings"] == []


def test_requester_scope_claims_cannot_grant_administration():
    principal = Authenticator._principal("a", "user", {"requester"}, {"mcp:read", "mcp:manage"})
    assert principal.scopes == {"mcp:read"}
    admin = Authenticator._principal("a", "admin", {"mcp_admin"}, {"mcp:read"})
    assert admin.scopes == {"mcp:read"}


def test_no_implicit_admin_exists_and_production_rejects_weak_admin_keys(app, monkeypatch):
    monkeypatch.delenv("AGENT_MCP_ADMIN_KEYS_JSON")
    auth = Authenticator(app.state.authenticator.config)
    assert auth.mcp_admins == {}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        auth.authenticate("Bearer local-mcp-admin-key")
    assert error.value.status_code == 401
    monkeypatch.setenv("AGENT_ENV", "production")
    monkeypatch.setenv("AGENT_APPROVER_KEYS_JSON", json.dumps({"separate-production-approver-credential": "a"}))
    monkeypatch.setenv("AGENT_MCP_ADMIN_KEYS_JSON", '{"weak":"a"}')
    with pytest.raises(ValueError, match="at least 24"):
        Authenticator(app.state.authenticator.config)


def test_workflow_submission_without_mcp_scope_or_principal_gets_no_mcp_snapshot(app, monkeypatch):
    """A webhook and a scope-restricted identity cannot inherit a tenant's grants."""
    import asyncio
    from agentic.schemas import WorkflowIn

    def forbidden_snapshot(*args):
        raise AssertionError("An identity without mcp:use must not request an MCP catalog")

    monkeypatch.setattr(app.state.mcp_manager, "snapshot", forbidden_snapshot)
    payload = WorkflowIn(goal="Calculate 6 * 7", runtime_mode="agent_loop")
    principal = Authenticator._principal("a", "restricted", {"requester"}, {"workflow:write"})
    for identity in (principal, None):
        result = asyncio.run(app.state.submit_workflow(payload, "a", principal=identity))
        recorded = app.state.store.get("a", result["id"])
        assert recorded["specification"]["mcp_bindings"] == []
        assert "mcp.call" not in recorded["specification"]["allowed_tools"]


def test_large_external_catalog_does_not_block_explicit_or_saved_non_mcp_workflows(app):
    target = app.state.authenticator.config.mcp.targets["fixture"].model_dump()
    target["tools"] = {f"lookup{number}": {"read_only": True, "idempotent": True} for number in range(33)}
    settings = replace(app.state.authenticator.config,
                       mcp=MCPSettings({"fixture": MCPTarget.model_validate(target)}, "test"))
    large = create_app(settings)
    catalog = {"tools": [{"name": name, "description": "Fixture lookup", "annotations": {},
                          "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}
                         for name in target["tools"]]}
    value = {**definition(), "enabled": True, "allowed_subjects": ["*"],
             "tools": {name: {"enabled": True, "allowed_subjects": ["*"], "require_approval": False}
                       for name in target["tools"]}}
    large.state.store.mcp_put("a", "knowledge", value, catalog, 0, "admin")
    subject = large.state.authenticator.authenticate("Bearer user-a").subject
    with pytest.raises(MCPContractError, match="Too many"):
        large.state.mcp_manager.snapshot("a", subject)
    math = [{"id": "math", "tool": "math.calculate", "args": {"expression": "6 * 7"}}]
    with TestClient(large) as client:
        saved = client.post("/registry/workflows", headers=bearer("user-a"),
                            json={"name": "calculator", "version": 1, "steps": math})
        assert saved.status_code == 201
        for payload in (
            {"goal": "Calculate 6 * 7", "steps": math},
            {"goal": "Look up the policy", "steps": [{"id": "search", "tool": "rag.search"}]},
            {"goal": "Calculate 6 * 7", "workflow_id": "calculator"},
            {"goal": "Calculate 6 * 7"},  # The offline fixed planner never emits MCP calls.
        ):
            response = client.post("/workflows", headers=bearer("user-a"), json=payload)
            assert response.status_code == 202, response.text
            recorded = large.state.store.get("a", response.json()["id"])
            assert recorded["specification"]["mcp_bindings"] == []
            assert "mcp.call" not in recorded["specification"]["allowed_tools"]
        # Autonomous planning still needs a bounded catalog; do not silently
        # select an arbitrary subset when the authorized catalog is too large.
        response = client.post("/workflows", headers=bearer("user-a"),
                               json={"goal": "Calculate 6 * 7", "runtime_mode": "agent_loop"})
        assert response.status_code == 422 and "Too many" in response.text
    online = create_app(replace(settings, provider="openai"))
    with TestClient(online) as client:
        response = client.post("/workflows", headers=bearer("user-a"), json={"goal": "Research the policy"})
        assert response.status_code == 422 and "Too many" in response.text


def test_saved_workflow_version_is_pinned_before_catalog_decision(app, monkeypatch):
    math = [{"id": "math", "tool": "math.calculate", "args": {"expression": "6 * 7"}}]
    app.state.store.register("a", "workflows", {"name": "calculator", "version": 1, "steps": math})
    original = app.state.store.definition

    def get_then_publish_new_version(tenant, kind, name, version=None):
        found = original(tenant, kind, name, version)
        if kind == "workflows" and name == "calculator" and version is None:
            app.state.store.register("a", "workflows", {
                "name": "calculator", "version": 2,
                "steps": [{"id": "external", "tool": "mcp.call", "args": {
                    "connection_id": "knowledge", "tool": "lookup", "arguments": {"query": "policy"},
                }}],
            })
        return found

    def forbidden_snapshot(*args):
        raise AssertionError("The selected version has no MCP steps")

    monkeypatch.setattr(app.state.store, "definition", get_then_publish_new_version)
    monkeypatch.setattr(app.state.mcp_manager, "snapshot", forbidden_snapshot)
    payload = {"goal": "Calculate 6 * 7", "workflow_id": "calculator", "idempotency_key": "saved-version-race"}
    with TestClient(app) as client:
        response = client.post("/workflows", headers=bearer("user-a"), json=payload)
        assert response.status_code == 202, response.text
        run = app.state.store.get("a", response.json()["id"])
        assert run["specification"]["definitions"]["workflow"]["version"] == 1
        duplicate = client.post("/workflows", headers=bearer("user-a"), json=payload)
        assert duplicate.status_code == 202 and duplicate.json()["id"] == run["id"]


@pytest.mark.parametrize("raw", [
    '{"user-a":"a"}', '{"approver-a":"a"}', '{"manager":"unknown"}',
    '{"manager":"a","manager":"b"}', '[]', '{"":"a"}',
])
def test_invalid_admin_credentials_fail_closed(app, monkeypatch, raw):
    monkeypatch.setenv("AGENT_MCP_ADMIN_KEYS_JSON", raw)
    with pytest.raises(ValueError):
        Authenticator(app.state.authenticator.config)


def test_requester_bindings_expose_only_effective_subject_grants(app, monkeypatch):
    with TestClient(app) as client:
        assert client.get("/mcp/bindings").status_code == 401
        assert client.get("/mcp/bindings", headers=bearer("manager-a")).status_code == 403
        row = discover(app, client, monkeypatch, create(client))
        assert client.get("/mcp/bindings", headers=bearer("user-a")).json() == []
        row = grant(client, row)
        bindings = client.get("/mcp/bindings", headers=bearer("user-a")).json()
        assert bindings == [{"connection_id": row["id"], "tool": "lookup", "read_only": True,
                             "approval_required": False, "description": CATALOG["tools"][0]["description"],
                             "input_schema": CATALOG["tools"][0]["input_schema"]}]
        assert client.get("/mcp/bindings", headers=bearer("user-b")).json() == []
        disabled = client.put("/mcp/connections/knowledge", headers=bearer("manager-a"), json={
            "expected_revision": row["revision"], "definition": {**row["definition"], "enabled": False}})
        assert disabled.status_code == 200
        assert client.get("/mcp/bindings", headers=bearer("user-a")).json() == []


def test_requester_catalog_capacity_is_actionable(app, monkeypatch):
    def over_limit(tenant, subject):
        raise MCPContractError("Too many authorized MCP tools")
    monkeypatch.setattr(app.state.mcp_manager, "snapshot", over_limit)
    with TestClient(app) as client:
        result = client.get("/mcp/bindings", headers=bearer("user-a"))
        assert result.status_code == 422 and "narrow grants" in result.json()["detail"]
