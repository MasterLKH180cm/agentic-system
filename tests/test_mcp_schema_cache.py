"""Reuse schema admission work without retaining mutable contracts or authority."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from agentic import mcp_management as management
from agentic.mcp_management import MCPContractError, MCPManager, MCPSettings, _arguments, validate_schema
from test_mcp_management_unit import Rows, row, target

pytestmark = pytest.mark.unit
SCHEMA = {"type": "object", "properties": {"value": {"type": "integer", "minimum": 0}},
          "required": ["value"], "additionalProperties": False}


@pytest.fixture(autouse=True)
def isolated_schema_cache():
    management._checked_schema.cache_clear()
    yield
    management._checked_schema.cache_clear()


def test_schema_admission_is_reused_but_every_payload_is_validated(monkeypatch):
    original = management.Draft202012Validator.check_schema
    checked = []

    def check(cls, schema):
        checked.append(deepcopy(schema))
        return original(schema)

    monkeypatch.setattr(management.Draft202012Validator, "check_schema", classmethod(check))
    validate_schema(SCHEMA)
    _arguments(dict(reversed(list(SCHEMA.items()))), {"value": 0})
    _arguments(SCHEMA, {"value": 1}, output=True)
    for invalid in ({}, {"value": -1}, {"value": "1"}, {"value": 1, "extra": 2}):
        with pytest.raises(MCPContractError):
            _arguments(SCHEMA, invalid)
    assert checked == [SCHEMA]


def test_input_and_returned_catalog_mutation_cannot_poison_cached_schema():
    supplied = deepcopy(SCHEMA)
    admitted = validate_schema(supplied)
    assert admitted == supplied and admitted is not supplied
    admitted["properties"]["value"]["minimum"] = -5
    with pytest.raises(MCPContractError):
        _arguments(supplied, {"value": -1})
    supplied["properties"]["value"]["minimum"] = 5
    with pytest.raises(MCPContractError):
        _arguments(supplied, {"value": 1})
    _arguments(SCHEMA, {"value": 1})
    assert management._checked_schema.cache_info().currsize == 2


def test_cache_is_bounded_and_evicts_old_schema_documents():
    maximum = management.MAX_SCHEMA_CACHE_ENTRIES
    for number in range(maximum + 1):
        validate_schema({**SCHEMA, "description": "Synthetic schema " + str(number)})
    info = management._checked_schema.cache_info()
    assert info.maxsize == info.currsize == maximum == 128
    validate_schema({**SCHEMA, "description": "Synthetic schema 0"})
    assert management._checked_schema.cache_info().misses == info.misses + 1


def test_failed_admission_does_not_consume_cache_entries():
    invalid = {"type": "object", "required": "value"}
    for _ in range(3):
        with pytest.raises(MCPContractError):
            validate_schema(invalid)
    assert management._checked_schema.cache_info().currsize == 0


def test_concurrent_validation_has_private_contracts_and_current_payload_checks():
    validate_schema(SCHEMA)

    def validate(index):
        approved = validate_schema(SCHEMA)
        approved["properties"]["value"]["minimum"] = index
        if index % 2:
            with pytest.raises(MCPContractError):
                _arguments(SCHEMA, {"value": -index})
        else:
            _arguments(SCHEMA, {"value": index})
        return approved

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(validate, range(64)))
    assert [item["properties"]["value"]["minimum"] for item in results] == list(range(64))
    assert SCHEMA["properties"]["value"]["minimum"] == 0
    assert management._checked_schema.cache_info().currsize == 1


@pytest.mark.parametrize("invalid", [
    {"type": "object", "required": ("value",)},
    {"type": "object", "properties": {1: {"type": "string"}}},
    {"type": "object", "default": {1, 2}},
])
def test_canonicalization_never_admits_non_json_schema_values(invalid):
    with pytest.raises(MCPContractError):
        validate_schema(invalid)
    assert management._checked_schema.cache_info().currsize == 0


def test_warm_schema_cache_retains_no_subject_or_connection_authority():
    store = Rows([row()])
    manager = MCPManager(store, MCPSettings({"target": target()}))
    binding = manager.snapshot("a", "alice")[0]
    _arguments(binding["input_schema"], {"text": "allowed"})
    assert manager.snapshot("a", "bob") == []
    assert manager.snapshot("b", "alice") == []
    store.rows[0]["definition"]["tools"]["lookup"]["allowed_subjects"] = []
    assert manager.snapshot("a", "alice") == []
    with pytest.raises(PermissionError):
        manager._current("a", "alice", binding)
    assert management._checked_schema.cache_info().currsize == 1


def test_target_fingerprint_is_shared_only_within_one_snapshot(monkeypatch):
    names = ["lookup_" + str(index) for index in range(16)]
    configured = target(tools={name: {"read_only": True, "idempotent": True} for name in names})
    value = row()
    value["definition"]["tools"] = {name: {"enabled": True, "allowed_subjects": ["alice"]} for name in names}
    value["catalog"]["tools"] = [{"name": name, "description": name, "input_schema": SCHEMA} for name in names]
    other = deepcopy(value)
    other["id"] = "second"
    manager = MCPManager(Rows([value, other]), MCPSettings({"target": configured}))
    fingerprints = []
    original = management.MCPTarget.fingerprint

    def fingerprint(instance):
        value = original(instance)
        fingerprints.append(value)
        return value

    monkeypatch.setattr(management.MCPTarget, "fingerprint", fingerprint)
    first = manager.snapshot("a", "alice")
    assert len(first) == 32 and len(fingerprints) == 1
    configured.config_version += 1
    second = manager.snapshot("a", "alice")
    assert len(second) == 32 and len(fingerprints) == 2
    assert first[0]["target_fingerprint"] != second[0]["target_fingerprint"]
