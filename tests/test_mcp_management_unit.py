"""Default-deny target contracts and bounded offline JSON schema validation."""
from copy import deepcopy
import json
import sys

import pytest

from agentic.mcp_management import (
    MCPConfigurationError, MCPContractError, MCPManager, MCPSettings, MCPTarget,
    MCPToolError, MCPTransportError, _safe_protocol_error, validate_schema,
)

pytestmark = pytest.mark.unit
SCHEMA = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 30}},
          "required": ["text"], "additionalProperties": False}


def target(**changes):
    return MCPTarget.model_validate({"transport": "stdio", "command": sys.executable,
        "args": ["-m", "approved_server"], "allowed_tenants": ["a"],
        "tools": {"lookup": {"read_only": True, "idempotent": True},
                  "effect": {"read_only": False, "idempotent": True},
                  "unsafe": {"read_only": False, "idempotent": False}}, **changes})


class Rows:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def mcp_list(self, tenant):
        return [row for row in self.rows if row["tenant"] == tenant]

    def mcp_get(self, tenant, name):
        return next((row for row in self.rows if row["tenant"] == tenant and row["id"] == name), None)


def row(**changes):
    return {"id": "knowledge", "tenant": "a", "revision": 3, "deleted": False,
        "definition": {"label": "Knowledge", "target_id": "target", "enabled": True,
            "allowed_subjects": ["alice"], "tools": {"lookup": {"enabled": True,
                "allowed_subjects": ["alice"], "require_approval": False}}},
        "catalog": {"tools": [{"name": "lookup", "description": "Look up records",
            "input_schema": deepcopy(SCHEMA),
            "annotations": {"readOnlyHint": False, "idempotentHint": False}}]}, **changes}


@pytest.mark.parametrize("raw", ["[]", "null", '{"a":{},"a":{}}', '{"a":NaN}', "{" * 20,
    '{"secret":"do-not-reflect-this-secret"}', " " * 131073])
def test_invalid_operator_json_is_redacted(monkeypatch, raw):
    monkeypatch.setenv("AGENT_MCP_TARGETS_JSON", raw)
    with pytest.raises(MCPConfigurationError) as exc:
        MCPSettings.from_env("test")
    assert "do-not-reflect" not in str(exc.value)


def test_unconfigured_client_has_no_external_permissions(monkeypatch):
    monkeypatch.delenv("AGENT_MCP_TARGETS_JSON", raising=False)
    manager = MCPManager(Rows(), MCPSettings.from_env())
    assert manager.profiles("a") == [] and manager.snapshot("a", "alice") == []
    with pytest.raises(PermissionError):
        manager.validate_definition("a", row()["definition"])


@pytest.mark.parametrize("url,environment,allowed", [
    ("https://mcp.example.com/mcp", "production", True),
    ("http://127.0.0.1:8000/mcp", "test", True),
    ("http://[::1]:8000/mcp", "development", True),
    ("http://127.0.0.1/mcp", "production", False),
    ("http://localhost/mcp", "test", False),
    ("http://169.254.169.254/mcp", "test", False),
    ("https://user:secret@example.com/mcp", "production", False),
    ("https://example.com/mcp?token=secret", "production", False),
    ("https://example.com/mcp#fragment", "production", False),
    ("file:///etc/passwd", "test", False),
    ("https://example.com:0/mcp", "production", False),
])
def test_fixed_http_target_boundary(url, environment, allowed):
    config = MCPTarget(transport="streamable_http", url=url, allowed_tenants=["a"])
    if allowed:
        assert MCPSettings({"remote": config}, environment).targets["remote"] == config
    else:
        with pytest.raises(MCPConfigurationError):
            MCPSettings({"remote": config}, environment)


@pytest.mark.parametrize("changes", [
    {"command": "python"}, {"cwd": "relative"}, {"url": "https://example.com"},
    {"allowed_tenants": ["*"]}, {"allowed_tenants": ["a", "a"]},
    {"args": ["x\u0000y"]}, {"env": {"API_KEY": "do-not-store"}},
    {"env_refs": {"CHILD": "HOST;command"}},
    {"env": {"VALUE": "a"}, "env_refs": {"VALUE": "HOST"}},
    {"headers_env": {"Authorization": "KEY"}}, {"timeout_seconds": 61.0},
    {"tools": {"invalid tool": {}}},
])
def test_untrusted_target_fields_rejected(changes):
    with pytest.raises(ValueError):
        target(**changes)


@pytest.mark.parametrize("header", ["Host", "Cookie", "Mcp-Session-Id", "Proxy-Authorization", "bad\nHeader"])
def test_credentials_cannot_override_transport_headers(header):
    with pytest.raises(ValueError):
        MCPTarget(transport="streamable_http", url="https://example.com/mcp",
                  allowed_tenants=["a"], headers_env={header: "REF"})


def test_profiles_and_fingerprints_never_contain_credentials(monkeypatch):
    monkeypatch.setenv("REMOTE_KEY", "private-credential-value")
    first = target(env_refs={"API_KEY": "REMOTE_KEY"})
    manager = MCPManager(Rows(), MCPSettings({"target": first}))
    rendered = json.dumps(manager.profiles("a"))
    assert "command" not in rendered and "REMOTE_KEY" not in rendered and "private-credential" not in rendered
    assert manager.profiles("b") == []
    monkeypatch.setenv("REMOTE_KEY", "rotated-credential-value")
    assert first.fingerprint() == target(env_refs={"API_KEY": "REMOTE_KEY"}).fingerprint()
    assert first.fingerprint() != target(env_refs={"API_KEY": "REMOTE_KEY"}, config_version=2).fingerprint()


def test_grants_only_narrow_operator_reviewed_contracts():
    manager = MCPManager(Rows(), MCPSettings({"target": target()}))
    definition = row()["definition"]
    assert manager.validate_definition("a", definition)["tools"]["lookup"]["enabled"]
    with pytest.raises(PermissionError):
        manager.validate_definition("b", definition)
    for name in ("missing", "unsafe"):
        value = deepcopy(definition)
        value["tools"] = {name: {"enabled": True, "allowed_subjects": ["*"], "require_approval": False}}
        with pytest.raises(PermissionError):
            manager.validate_definition("a", value)
    for subjects in (["alice", "alice"], [""], [" alice"], ["x\ny"]):
        with pytest.raises(MCPConfigurationError):
            manager.validate_definition("a", {**definition, "allowed_subjects": subjects})


def test_snapshot_intersects_tenant_connection_tool_and_subject():
    store = Rows([row(), row(id="foreign", tenant="b")])
    manager = MCPManager(store, MCPSettings({"target": target()}))
    binding = manager.snapshot("a", "alice")[0]
    assert binding["read_only"] and binding["idempotent"] and not binding["approval_required"]
    assert manager.snapshot("a", "bob") == [] and manager.snapshot("b", "alice") == []
    store.rows[0]["definition"]["allowed_subjects"] = ["*"]
    assert manager.snapshot("a", "bob") == []
    store.rows[0]["definition"]["tools"]["lookup"]["allowed_subjects"] = ["*"]
    assert len(manager.snapshot("a", "bob")) == 1
    store.rows[0]["definition"]["tools"]["lookup"]["require_approval"] = True
    assert manager.snapshot("a", "bob")[0]["approval_required"]
    store.rows[0]["definition"]["enabled"] = False
    assert manager.snapshot("a", "alice") == []


@pytest.mark.parametrize("mutation", ["revision", "deleted", "disabled", "connection_subject",
    "tool_subject", "tool_disabled", "schema", "target"])
def test_live_snapshot_fails_closed_after_mutation(mutation):
    store = Rows([row()])
    manager = MCPManager(store, MCPSettings({"target": target()}))
    binding = deepcopy(manager.snapshot("a", "alice")[0])
    value = store.rows[0]
    if mutation == "revision":
        value["revision"] += 1
    elif mutation == "deleted":
        value["deleted"] = True
    elif mutation == "disabled":
        value["definition"]["enabled"] = False
    elif mutation == "connection_subject":
        value["definition"]["allowed_subjects"] = []
    elif mutation == "tool_subject":
        value["definition"]["tools"]["lookup"]["allowed_subjects"] = []
    elif mutation == "tool_disabled":
        value["definition"]["tools"]["lookup"]["enabled"] = False
    elif mutation == "schema":
        value["catalog"]["tools"][0]["input_schema"] = {"type": "object"}
    else:
        manager.config.targets["target"] = target(config_version=2)
    with pytest.raises(PermissionError):
        manager._current("a", "alice", binding)


@pytest.mark.parametrize("schema", [
    {}, {"type": "array"}, {"type": "object", "$ref": "https://attacker.invalid/schema"},
    {"type": "object", "$id": "https://attacker.invalid/schema"},
    {"type": "object", "$ref": "#/$defs/missing"},
    {"type": "object", "$defs": {"loop": {"$ref": "#/$defs/loop"}}, "$ref": "#/$defs/loop"},
    {"type": "object", "properties": {"text": {"pattern": "(x+)+$"}}},
    {"type": "object", "patternProperties": {".*": {}}},
    {"type": "object", "$dynamicRef": "#x"},
    {"type": "object", "$schema": "http://json-schema.org/draft-07/schema#"},
    {"type": "object", "required": "wrong type"}, {"type": "object", "description": "x" * 9000},
])
def test_unsafe_schema_never_becomes_executable(schema):
    with pytest.raises(MCPContractError):
        validate_schema(schema)


def test_local_definitions_and_properties_named_pattern_are_valid():
    schema = {"type": "object", "$defs": {"text": {"type": "string", "maxLength": 30}},
              "properties": {"pattern": {"$ref": "#/$defs/text"}}, "required": ["pattern"]}
    assert validate_schema(schema) == schema
    binding = {"connection_id": "knowledge", "tool": "lookup", "input_schema": schema,
               "read_only": True, "idempotent": True, "approval_required": False}
    assert MCPManager.validate_call([binding], {"connection_id": "knowledge", "tool": "lookup",
                                               "arguments": {"pattern": "hello"}}, loop=True) == binding


@pytest.mark.parametrize("arguments", [{}, {"text": 12}, {"text": "ok", "extra": True},
                                       {"text": "x" * 20000}, {"text": float("nan")}])
def test_arguments_are_validated_before_dispatch(arguments):
    binding = {"connection_id": "knowledge", "tool": "lookup", "input_schema": SCHEMA,
               "read_only": True, "idempotent": True, "approval_required": False}
    with pytest.raises(MCPContractError):
        MCPManager.validate_call([binding], {"connection_id": "knowledge", "tool": "lookup",
                                            "arguments": arguments})


def test_taskgroup_preserves_domain_errors_but_sanitizes_os_permission():
    original = MCPToolError("Remote MCP tool reported failure")
    assert _safe_protocol_error(ExceptionGroup("SDK", [ExceptionGroup("nested", [original])]), "failed") is original
    error = _safe_protocol_error(PermissionError("/private/path/credential"), "MCP connection failed")
    assert type(error) is MCPTransportError and str(error) == "MCP connection failed"
