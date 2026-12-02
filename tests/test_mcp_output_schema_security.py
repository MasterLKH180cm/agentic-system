"""Untrusted MCP output schemas must not reach the SDK's unchecked validator."""
from types import SimpleNamespace

import pytest
from mcp.types import Tool

from agentic.mcp_management import MCPContractError, MCPManager, MCPSettings

pytestmark = pytest.mark.unit


class CatalogSession:
    def __init__(self, schema):
        self.tool = Tool(name="lookup", description="Read one record", inputSchema={"type": "object"},
                         outputSchema=schema)
        self.calls = 0

    async def list_tools(self, cursor=None):
        self.calls += 1
        return SimpleNamespace(tools=[self.tool], nextCursor=None)


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"text": {"type": "string", "pattern": "^(a+)+$"}}},
    {"type": "object", "$defs": {"node": {"type": "object", "properties": {
        "next": {"$ref": "#/$defs/node"},
    }}}, "properties": {"root": {"$ref": "#/$defs/node"}}},
    {"type": "object", "properties": {"record": {"$ref": "https://unapproved.invalid/schema"}}},
    {"type": "object", "description": "x" * 9000},
])
async def test_discovery_rejects_unsafe_output_schema_even_when_input_schema_is_safe(schema):
    manager = MCPManager(object(), MCPSettings())
    session = CatalogSession(schema)
    with pytest.raises(MCPContractError):
        await manager._catalog(session)
    assert session.calls == 1


async def test_discovery_retains_bounded_output_schema_for_revision_and_dispatch_checks():
    schema = {"type": "object", "properties": {"text": {"type": "string", "maxLength": 200}},
              "required": ["text"], "additionalProperties": False}
    catalog = await MCPManager(object(), MCPSettings())._catalog(CatalogSession(schema))
    assert catalog["tools"][0]["output_schema"] == schema
