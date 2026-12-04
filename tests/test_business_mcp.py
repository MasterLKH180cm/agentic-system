"""Packaged personal stdio, managed registrations and actual business tool examples."""
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from agentic.business_mcp import main, select_tools, target_config
from agentic.mcp_management import MCPSettings, MCPTarget


@pytest.mark.integration
async def test_personal_stdio_executes_every_advertised_example_without_journal(tmp_path):
    params = StdioServerParameters(command=sys.executable, args=["-m", "agentic.business_mcp", "serve"], cwd=tmp_path)
    async with stdio_client(params) as channels, ClientSession(*channels) as client:
        await client.initialize()
        catalog = (await client.list_tools()).tools
        assert len(catalog) == 19
        assert {t.name for t in catalog} == {t.name for t in select_tools()}
        for tool in catalog:
            assert tool.annotations.readOnlyHint and tool.annotations.idempotentHint
            example = tool.inputSchema["examples"][0]
            result = await client.call_tool(tool.name, example)
            assert not result.isError, tool.name
            assert isinstance(result.structuredContent, dict) and result.structuredContent
            assert json.loads(result.content[0].text) == result.structuredContent
        example = next(t.inputSchema["examples"][0] for t in catalog if t.name == "plan_stock_reorder")
        for args in ({**example, "tenant": "other"}, {**example, "on_hand": True}, {**example, "on_hand": -1}):
            assert (await client.call_tool("plan_stock_reorder", args)).isError
        assert (await client.call_tool("warehouse_record_movement", {})).isError
    assert not list(tmp_path.iterdir())


@pytest.mark.unit
def test_generated_target_matches_runtime_subset_and_never_opens_database(tmp_path):
    db = tmp_path / "private.sqlite"
    selected = ["warehouse_stock_balance", "warehouse_record_movement", "plan_stock_reorder"]
    document = target_config("ops", names=selected, database=db)
    target = MCPTarget.model_validate(document["business"])
    MCPSettings({"business": target})
    assert target.allowed_tenants == ["ops"]
    assert set(target.tools) == set(selected)
    assert target.tools["warehouse_stock_balance"].read_only
    assert not target.tools["warehouse_record_movement"].read_only
    assert [str(db), "--tenant", "ops"] == target.args[-3:]
    assert set(target.args[target.args.index("--tools") + 1].split(",")) == set(selected)
    assert not db.exists()


@pytest.mark.unit
def test_catalog_and_cli_target_select_deployable_domains(capsys):
    main(["catalog", "--domain", "legal"])
    legal = json.loads(capsys.readouterr().out)
    assert [t["tool"] for t in legal] == ["contract_deadlines"]
    main(["target", "--domain", "legal", "--tenant", "demo", "--python", "/opt/app/venv/bin/python"])
    document = json.loads(capsys.readouterr().out)
    assert document["business"]["command"] == "/opt/app/venv/bin/python"
    assert set(document["business"]["tools"]) == {"contract_deadlines"}


@pytest.mark.unit
@pytest.mark.parametrize("args", [
    ["catalog", "--domain", "unknown"], ["catalog", "--tools", "missing"],
    ["catalog", "--tools", "plan_stock_reorder", "--domain", "legal"],
    ["target"], ["target", "--tenant", "*"], ["serve", "--database", "relative.sqlite", "--tenant", "team"],
    ["target", "--tenant", "team", "--tools", "warehouse_record_movement"],
])
def test_config_fails_closed_for_invalid_or_unavailable_selections(args):
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2


@pytest.mark.unit
def test_all_domains_with_journal_fit_operator_argument_limit(tmp_path):
    db = tmp_path / "ops.db"
    tools = select_tools(database=db, tenant="office")
    target = target_config("office", domains=sorted({t.domain for t in tools}), database=db)["business"]
    assert len(target["args"]) <= 32 and len(target["tools"]) == 24
    assert target["args"][target["args"].index("--tools") + 1].split(",") == [t.name for t in tools]
