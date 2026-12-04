"""Serve packaged business tools over stdio or generate a tenant's managed target."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Callable

from agentic.mcp_management import (
    MAX_RESULT_BYTES, MCPContractError, MCPSettings, MCPTarget, _arguments, _bounded_tree, _json, validate_schema,
)


@dataclass(frozen=True)
class BusinessTool:
    domain: str
    function: Callable
    example: dict
    read_only: bool

    @property
    def name(self):
        return self.function.__name__


def select_tools(domains=(), names=(), database=None, tenant=None):
    from agentic.business_office import TOOLS as office
    from agentic.business_operations import TOOLS as operations

    entries = [BusinessTool(domain, fn, example, True) for domain, fn, example in (*office, *operations)]
    if database is not None:
        from agentic.business_journal import build_tools
        if not Path(database).is_absolute() or not tenant:
            raise ValueError("A business journal requires an absolute database path and explicit tenant")
        entries.extend(BusinessTool(*entry) for entry in build_tools(Path(database), tenant))
    if set(domains) - {tool.domain for tool in entries} or set(names) - {tool.name for tool in entries}:
        raise ValueError("Unknown business domain or tool; use 'catalog' to see the available names")
    selected = [tool for tool in entries if (not domains or tool.domain in domains) and (not names or tool.name in names)]
    if not selected or len({tool.name for tool in selected}) != len(selected):
        raise ValueError("Select a nonempty catalog of distinct business tools")
    return selected


def target_config(tenant, *, domains=(), names=(), database=None, python=sys.executable):
    selected = select_tools(domains, names, database, tenant)
    # Freeze the exact catalog. A later package upgrade cannot implicitly expand a reviewed target.
    args = ["-m", "agentic.business_mcp", "serve", "--tools", ",".join(tool.name for tool in selected)]
    if database is not None:
        args.extend(["--database", str(database), "--tenant", tenant])
    target = MCPTarget(transport="stdio", label="Business tools", allowed_tenants=[tenant],
                       command=python, args=args,
                       tools={tool.name: {"read_only": tool.read_only, "idempotent": True} for tool in selected})
    MCPSettings({"business": target})
    return {"business": target.model_dump(exclude_none=True)}


def create_server(selected):
    from mcp import types
    from mcp.server.fastmcp import Context
    from mcp.server.fastmcp.tools import Tool
    from mcp.server.lowlevel import Server

    server = Server("agentic-business-tools")
    contracts = {}
    for tool in selected:
        handler = Tool.from_function(tool.function)
        schema = validate_schema({**handler.parameters, "additionalProperties": False, "examples": [tool.example]})
        _arguments(schema, tool.example)
        wire = types.Tool(name=tool.name, description=f"[{tool.domain}] {handler.description}",
                          inputSchema=schema, outputSchema={"type": "object"},
                          annotations=types.ToolAnnotations(readOnlyHint=tool.read_only, idempotentHint=True,
                                                            openWorldHint=False))
        contracts[tool.name] = (handler, wire)

    @server.list_tools()
    async def list_tools():
        return [wire for _, wire in contracts.values()]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        if name not in contracts:
            raise ValueError("Unknown business tool")
        handler, wire = contracts[name]
        # Use the advertised types even for a personal stdio client. Extra keys
        # (including ctx or a tenant) are rejected before any business operation.
        _arguments(wire.inputSchema, arguments)
        try:
            values = handler.fn_metadata.arg_model.model_validate(arguments).model_dump_one_level()
            if handler.context_kwarg:
                values[handler.context_kwarg] = Context(request_context=server.request_context)
            result = handler.fn(**values)
            _bounded_tree(result)
            encoded = _json(result, MAX_RESULT_BYTES, "Business result exceeds the configured limit")
            # Budget the same outer envelope the managed dispatcher will accept.
            _json({"content": [{"type": "text", "text": encoded}], "structured_content": result, "is_error": False},
                  MAX_RESULT_BYTES, "Business result exceeds the configured limit")
        except (ValueError, ArithmeticError) as exc:
            # Do not echo caller-provided fields in model or validation errors.
            if isinstance(exc, MCPContractError):
                raise
            raise ValueError("Business inputs conflict or are outside this tool's stated limits") from None
        return types.CallToolResult(content=[types.TextContent(type="text", text=encoded)], structuredContent=result)

    return server


async def serve(selected):
    from mcp.server.stdio import stdio_server

    server = create_server(selected)
    async with stdio_server() as (receive, send):
        await server.run(receive, send, server.create_initialization_options())


def main(argv=None):
    import asyncio

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("catalog", "target", "serve"))
    parser.add_argument("--domain", action="append", default=[], help="Select a business domain (repeatable)")
    parser.add_argument("--tools", default=None, help="Comma-separated exact tool names")
    parser.add_argument("--tenant", help="Explicit tenant ID for target generation or journal use")
    parser.add_argument("--database", type=Path, help="Enable the private business journal at this absolute path")
    parser.add_argument("--python", default=sys.executable, help="Absolute Python executable on BOTH API and worker")
    args = parser.parse_args(argv)
    names = [part.strip() for part in args.tools.split(",")] if args.tools is not None else []
    try:
        if args.action == "target":
            if not args.tenant:
                parser.error("target requires --tenant")
            result = target_config(args.tenant, domains=args.domain, names=names, database=args.database,
                                   python=args.python)
        else:
            selected = select_tools(args.domain, names, args.database, args.tenant)
            if args.action == "serve":
                asyncio.run(serve(selected))
                return
            result = [{"domain": t.domain, "tool": t.name, "description": t.function.__doc__,
                       "read_only": t.read_only, "example_arguments": t.example} for t in selected]
    except (ValueError, ImportError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
