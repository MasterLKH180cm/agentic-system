"""MCP schema admission and runtime resolution remain strictly offline.

The URL opener is replaced with an in-memory response in every reference test.
No test opens a socket or fetches the synthetic schema URL.
"""
from io import BytesIO
from urllib import request

import pytest

from agentic import mcp_management as management
from agentic.mcp_management import MCPContractError, _arguments, validate_schema


pytestmark = pytest.mark.unit
REMOTE_SCHEMA = "https://schema.invalid/never-fetch-this-schema"


@pytest.fixture
def remote_retrievals(monkeypatch):
    attempts = []

    def in_memory_urlopen(url, *args, **kwargs):
        attempts.append(getattr(url, "full_url", str(url)))
        return BytesIO(b'{"type":"string"}')

    monkeypatch.setattr(request, "urlopen", in_memory_urlopen)
    return attempts


def mismatched_pointer(kind, hidden_schema):
    """Give the old manual walker a safe target and the resolver a hidden one."""
    if kind == "slash":
        reference = "#/$defs/safe%2Fhidden"
        definitions = {"safe%2Fhidden": {"type": "string"}, "safe": {"hidden": hidden_schema}}
    elif kind == "tilde":
        reference = "#/$defs/safe/hidden%7E1part"
        definitions = {"safe": {"hidden%7E1part": {"type": "string"}, "hidden/part": hidden_schema}}
    elif kind == "unicode":
        reference = "#/$defs/safe/%E4%B8%AD"
        definitions = {"safe": {"%E4%B8%AD": {"type": "string"}, "中": hidden_schema}}
    else:
        raise AssertionError("Unknown fixture pointer")
    return {"type": "object", "$defs": definitions,
            "properties": {"value": {"$ref": reference}}, "required": ["value"]}


@pytest.mark.parametrize("kind", ["slash", "tilde", "unicode"])
@pytest.mark.parametrize("output", [False, True], ids=["arguments", "result"])
def test_encoded_fragment_cannot_trigger_schema_retrieval(kind, output, remote_retrievals):
    schema = mismatched_pointer(kind, {"$ref": REMOTE_SCHEMA})
    with pytest.raises(MCPContractError):
        _arguments(schema, {"value": "valid text"}, output=output)
    assert remote_retrievals == []


@pytest.mark.parametrize("hidden_schema", [
    {"type": "string", "pattern": "(a+)+$"},
    {"type": "object", "patternProperties": {"(a+)+$": {"type": "string"}}},
    {"$ref": "#/$defs/safe%2Fhidden"},
    {"$dynamicRef": "#/$defs/safe%2Fhidden"},
    {"$recursiveRef": "#/$defs/safe%2Fhidden"},
    {"$schema": "http://json-schema.org/draft-07/schema#"},
], ids=["regex", "property-regex", "cycle", "dynamic-reference", "recursive-reference", "dialect"])
def test_encoded_fragment_cannot_hide_unsupported_validation(hidden_schema, remote_retrievals):
    # Admission alone must reject these contracts. Never execute the hostile
    # regex or recurse through the cyclic instance validator, even in a test.
    with pytest.raises(MCPContractError):
        validate_schema(mismatched_pointer("slash", hidden_schema))
    assert remote_retrievals == []


@pytest.mark.parametrize("definition,reference", [
    ("a/b", "#/$defs/a~1b"),
    ("a~b", "#/$defs/a~0b"),
    ("a~1b", "#/$defs/a~01b"),
])
def test_canonical_local_pointer_escapes_preserve_validation(definition, reference, remote_retrievals):
    schema = {"type": "object", "$defs": {definition: {"type": "integer", "minimum": 1}},
              "properties": {"value": {"$ref": reference}}, "required": ["value"]}
    assert validate_schema(schema) == schema
    _arguments(schema, {"value": 2})
    with pytest.raises(MCPContractError, match="does not match"):
        _arguments(schema, {"value": "2"})
    with pytest.raises(MCPContractError, match="does not match"):
        _arguments(schema, {"value": 0}, output=True)
    assert remote_retrievals == []


@pytest.mark.parametrize("token", ["a~2b", "a~", "a~xb"])
def test_noncanonical_pointer_escapes_are_rejected(token, remote_retrievals):
    schema = {"type": "object", "$defs": {token: {"type": "string"}},
              "properties": {"value": {"$ref": "#/$defs/" + token}}}
    with pytest.raises(MCPContractError):
        validate_schema(schema)
    assert remote_retrievals == []


@pytest.mark.parametrize("output", [False, True], ids=["arguments", "result"])
def test_runtime_registry_independently_denies_remote_retrieval(monkeypatch, remote_retrievals, output):
    schema = {"type": "object", "properties": {"value": {"$ref": REMOTE_SCHEMA}}}
    # Deliberately remove the admission boundary to verify the runtime's
    # independent no-retrieval contract, including fixed error translation.
    monkeypatch.setattr(management, "validate_schema", lambda value: value)
    with pytest.raises(MCPContractError) as error:
        _arguments(schema, {"value": "valid text"}, output=output)
    assert REMOTE_SCHEMA not in str(error.value)
    assert remote_retrievals == []


@pytest.mark.parametrize("schema", [
    {"type": "object", "description": "invalid-\ud800"},
    {"type": "object", "properties": {"\ud800": {"type": "string"}}},
])
def test_unpaired_surrogate_in_schema_is_a_contract_error(schema):
    with pytest.raises(MCPContractError):
        validate_schema(schema)


@pytest.mark.parametrize("value", [{"text": "\ud800"}, {"\ud800": "text"}])
@pytest.mark.parametrize("output", [False, True], ids=["arguments", "result"])
def test_unpaired_surrogate_in_payload_is_a_contract_error(value, output):
    with pytest.raises(MCPContractError):
        _arguments({"type": "object"}, value, output=output)
