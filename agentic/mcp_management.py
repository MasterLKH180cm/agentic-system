"""Tenant MCP bindings over operator-approved, short-lived protocol clients.

Database definitions are hot-read. Executables, endpoints, credentials and trust
ceilings are deployment configuration; a tenant cannot create those through HTTP.
"""
import asyncio
import hashlib
import ipaddress
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from referencing import Registry
from referencing.exceptions import Unresolvable

NAME = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$"
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
TOOL_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,127}$")
MAX_CATALOG_TOOLS = 64
MAX_BINDINGS = 32
MAX_SCHEMA_BYTES = 8192
MAX_ARGUMENT_BYTES = 16384
MAX_RESULT_BYTES = 65536
MAX_CATALOG_BYTES = 196608
MAX_SCHEMA_CACHE_ENTRIES = 128
_CONNECTION_SLOTS = BoundedSemaphore(8)
# An explicit empty registry never retrieves resources from HTTP or the local
# filesystem. Each validator still owns its schema and local reference state.
_LOCAL_SCHEMA_REGISTRY = Registry()


class MCPConfigurationError(ValueError):
    code = "mcp_configuration_error"
    status_code = 400


class MCPContractError(ValueError):
    code = "mcp_contract_error"
    status_code = 422


class MCPTransportError(Exception):
    code = "mcp_transport_error"
    status_code = 502


class MCPToolError(Exception):
    code = "mcp_tool_error"
    status_code = 502


class MCPAuthorizationError(PermissionError):
    """An intentionally public domain denial, never an OS error diagnostic."""


def _json(value: Any, limit: int, message: str) -> str:
    try:
        result = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        size = len(result.encode("utf-8"))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise MCPContractError(message) from None
    if size > limit:
        raise MCPContractError(message)
    return result


def _strict_json(text: str) -> Any:
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("Duplicate configuration key")
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Nonfinite JSON")))


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ToolPolicy(StrictModel):
    read_only: bool = False
    idempotent: bool = False


class ToolGrant(StrictModel):
    enabled: bool = False
    allowed_subjects: list[str] = Field(default_factory=list, max_length=64)
    require_approval: bool = False

    @field_validator("allowed_subjects")
    @classmethod
    def valid_subjects(cls, value):
        return _subjects(value)


def _subjects(values: list[str]) -> list[str]:
    if any(not value or value != value.strip() or len(value) > 200
           or any(ord(char) < 32 for char in value) for value in values):
        raise ValueError("Subjects must be nonempty bounded identifiers")
    if len(values) != len(set(values)):
        raise ValueError("Duplicate subjects")
    return values


class ConnectionDefinition(StrictModel):
    label: str = Field(min_length=1, max_length=120)
    target_id: str = Field(pattern=NAME)
    enabled: bool = False
    allowed_subjects: list[str] = Field(default_factory=list, max_length=64)
    tools: dict[str, ToolGrant] = Field(default_factory=dict, max_length=64)

    @field_validator("allowed_subjects")
    @classmethod
    def valid_subjects(cls, value):
        return _subjects(value)


class MCPTarget(StrictModel):
    label: str = Field(default="", max_length=120)
    config_version: int = Field(default=1, ge=1, le=2**31 - 1)
    transport: Literal["stdio", "streamable_http"]
    allowed_tenants: list[str] = Field(min_length=1, max_length=64)
    tools: dict[str, ToolPolicy] = Field(default_factory=dict, max_length=64)
    timeout_seconds: float = Field(default=15.0, ge=0.1, le=60)
    command: str | None = Field(default=None, max_length=1024)
    args: list[str] = Field(default_factory=list, max_length=32)
    cwd: str | None = Field(default=None, max_length=1024)
    env: dict[str, str] = Field(default_factory=dict, max_length=32)
    env_refs: dict[str, str] = Field(default_factory=dict, max_length=32)
    url: str | None = Field(default=None, max_length=2048)
    headers_env: dict[str, str] = Field(default_factory=dict, max_length=16)

    def _validate_headers(self):
        forbidden = {"host", "cookie", "connection", "content-length", "content-type", "accept",
                     "accept-encoding", "transfer-encoding"}
        for header, reference in self.headers_env.items():
            if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", header)
                    or header.lower() in forbidden or header.lower().startswith(("mcp-", "proxy-"))
                    or not ENV_NAME.fullmatch(reference)):
                raise ValueError("Invalid credential header reference")
        if len({name.lower() for name in self.headers_env}) != len(self.headers_env):
            raise ValueError("Duplicate credential header")

    def _validate_transport(self):
        if self.transport == "stdio":
            if not self.command or not Path(self.command).is_absolute() or self.url or self.headers_env:
                raise ValueError("Stdio requires an absolute executable and no HTTP settings")
            if self.cwd and not Path(self.cwd).is_absolute():
                raise ValueError("Stdio working directory must be absolute")
        elif not self.url or self.command or self.args or self.cwd or self.env or self.env_refs:
            raise ValueError("HTTP requires a fixed URL and no process settings")

    @model_validator(mode="after")
    def validate_target(self):
        if len(self.allowed_tenants) != len(set(self.allowed_tenants)) or any(
            not re.fullmatch(NAME, name) for name in self.allowed_tenants
        ):
            raise ValueError("Targets require explicit tenant identifiers")
        if any(not TOOL_NAME.fullmatch(name) for name in self.tools):
            raise ValueError("Invalid tool identifier")
        if any(len(arg) > 2048 or "\x00" in arg for arg in self.args):
            raise ValueError("Invalid process argument")
        for key, value in self.env.items():
            if (not ENV_NAME.fullmatch(key) or len(value) > 2048 or "\x00" in value
                    or any(part in key.upper() for part in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))):
                raise ValueError("Credentials must use explicit environment references")
        if set(self.env) & set(self.env_refs):
            raise ValueError("Conflicting environment mappings")
        if any(not ENV_NAME.fullmatch(k) or not ENV_NAME.fullmatch(v) for k, v in self.env_refs.items()):
            raise ValueError("Invalid environment reference")
        self._validate_headers()
        self._validate_transport()
        return self

    def fingerprint(self) -> str:
        # References and policy are included; actual credential values never are.
        return hashlib.sha256(_json(self.model_dump(), 65536, "Target is too large").encode()).hexdigest()


@dataclass(frozen=True)
class MCPSettings:
    targets: dict[str, MCPTarget] = field(default_factory=dict)
    environment: str = "production"

    def __post_init__(self):
        if len(self.targets) > 32:
            raise MCPConfigurationError("At most 32 MCP targets are supported")
        for key, target in self.targets.items():
            if not re.fullmatch(NAME, key) or not isinstance(target, MCPTarget):
                raise MCPConfigurationError("Invalid MCP target configuration")
            if target.transport == "streamable_http":
                self._validate_url(target.url)

    def _validate_url(self, value: str) -> None:
        try:
            parsed = urlsplit(value)
            port = parsed.port
            if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or any(ord(c) < 33 for c in value) or port == 0):
                raise ValueError()
            if parsed.scheme == "https":
                return
            if (parsed.scheme != "http" or self.environment not in {"development", "test"}
                    or not ipaddress.ip_address(parsed.hostname).is_loopback):
                raise ValueError()
        except (TypeError, ValueError):
            raise MCPConfigurationError("MCP HTTP requires HTTPS or explicit development/test loopback") from None

    @classmethod
    def from_env(cls, environment: str = "production") -> "MCPSettings":
        raw = os.getenv("AGENT_MCP_TARGETS_JSON") or "{}"
        try:
            if len(raw.encode()) > 131072:
                raise ValueError()
            targets = _strict_json(raw)
            if not isinstance(targets, dict):
                raise TypeError()
            return cls({key: MCPTarget.model_validate(value) for key, value in targets.items()}, environment)
        except (TypeError, ValueError, RecursionError):
            # Pydantic errors include input values: never expose an operator secret.
            raise MCPConfigurationError("Invalid AGENT_MCP_TARGETS_JSON configuration") from None


def _secret(reference: str) -> str:
    value = os.getenv(reference, "")
    if not value or len(value.encode()) > 16384 or any(ord(c) < 32 for c in value):
        raise MCPConfigurationError("An MCP credential reference is unavailable or invalid")
    return value


def _allowed(subject: str, values: list[str]) -> bool:
    return subject in values or "*" in values


def _bounded_tree(value: Any, *, depth=0, budget=None) -> None:
    if budget is None:
        budget = [2048]
    budget[0] -= 1
    if budget[0] < 0 or depth > 16:
        raise MCPContractError("MCP JSON structure exceeds limits")
    if isinstance(value, dict):
        if any(not isinstance(key, str) or len(key) > 1024 for key in value):
            raise MCPContractError("Invalid MCP JSON keys")
        for item in value.values():
            _bounded_tree(item, depth=depth + 1, budget=budget)
    elif isinstance(value, list):
        for item in value:
            _bounded_tree(item, depth=depth + 1, budget=budget)
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise MCPContractError("MCP JSON contains an unsupported value")


def validate_schema(schema: Any) -> dict:
    """Bounded local JSON Schema subset; never retrieve external references.

Regex and recursive references are excluded because validation of untrusted
schemas must not run an unbounded regex or recurse through a cyclic contract.
Canonical local $defs references are allowed and checked for cycles. The bounded
cache remembers only successful schema validation, never permissions or data.
"""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise MCPContractError("MCP tool input schema must describe an object")
    canonical = _json(schema, MAX_SCHEMA_BYTES, "MCP input schema exceeds limits")
    # Inspect the original JSON types before serialization can normalize them.
    _bounded_tree(schema)
    _checked_schema(canonical)
    # A caller may mutate its input or the returned catalog. Neither can change
    # the cache's key or another call's validator/reference resolution state.
    return json.loads(canonical)


def _validate_reference(node, refs, schema, visit):
    ref = node["$ref"]
    if (not isinstance(ref, str) or not ref.startswith("#/$defs/") or ref in refs
            or "%" in ref or re.search(r"~(?:[^01]|$)", ref)):
        raise MCPContractError("MCP schema references must be acyclic local definitions")
    target = schema
    try:
        for part in ref[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
    except (KeyError, TypeError):
        raise MCPContractError("Invalid local MCP schema reference") from None
    if not isinstance(target, (dict, bool)):
        raise MCPContractError("Local MCP references must identify a schema")
    visit(target, refs | {ref})


def _check_schema_keywords(node):
    if any(key in node for key in ("pattern", "patternProperties", "$dynamicRef", "$recursiveRef",
                                   "$id", "$anchor", "$dynamicAnchor")):
        raise MCPContractError("MCP schema contains an unsupported validation keyword")
    if "$schema" in node and node["$schema"] != "https://json-schema.org/draft/2020-12/schema":
        raise MCPContractError("MCP schemas must use the supported JSON Schema dialect")


def _visit_children(node, schema_maps, visit, refs, schema_arrays, schema_values):
    for key, child in node.items():
        if key in schema_maps and isinstance(child, dict):
            for subschema in child.values():
                visit(subschema, refs)
        elif key in schema_arrays and isinstance(child, list):
            for subschema in child:
                visit(subschema, refs)
        elif key in schema_values:
            visit(child, refs)


@lru_cache(maxsize=MAX_SCHEMA_CACHE_ENTRIES)
def _checked_schema(canonical: str) -> None:
    schema = json.loads(canonical)
    _bounded_tree(schema)

    visits = [2048]
    schema_maps = {"$defs", "properties", "dependentSchemas"}
    schema_arrays = {"allOf", "anyOf", "oneOf", "prefixItems"}
    schema_values = {"items", "additionalProperties", "not", "if", "then", "else", "contains",
                     "propertyNames", "unevaluatedProperties", "unevaluatedItems"}

    def visit(node, refs=frozenset()):
        visits[0] -= 1
        if visits[0] < 0:
            raise MCPContractError("MCP schema reference expansion exceeds limits")
        if isinstance(node, dict):
            _check_schema_keywords(node)
            if "$ref" in node:
                _validate_reference(node, refs, schema, visit)
            _visit_children(node, schema_maps, visit, refs, schema_arrays, schema_values)

    visit(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError, ValueError, TypeError, RecursionError):
        raise MCPContractError("Invalid MCP input schema") from None


def _arguments(schema: dict, arguments: dict, *, output: bool = False) -> None:
    label = "result" if output else "arguments"
    if not isinstance(arguments, dict):
        raise MCPContractError("MCP tool " + label + " must be an object")
    _json(arguments, MAX_RESULT_BYTES if output else MAX_ARGUMENT_BYTES, "MCP " + label + " exceeds limits")
    _bounded_tree(arguments)
    approved_schema = validate_schema(schema)
    try:
        valid = Draft202012Validator(approved_schema, registry=_LOCAL_SCHEMA_REGISTRY).is_valid(arguments)
    except (ValidationError, ValueError, TypeError, RecursionError, ArithmeticError, Unresolvable):
        raise MCPContractError("MCP " + label + " could not be validated") from None
    if not valid:
        raise MCPContractError("MCP " + label + " does not match the approved tool schema")


class MCPManager:
    def __init__(self, store, config: MCPSettings):
        self.store, self.config = store, config

    def _target(self, tenant: str, target_id: str) -> MCPTarget:
        target = self.config.targets.get(target_id)
        if target is None or tenant not in target.allowed_tenants:
            raise MCPAuthorizationError("MCP target is unavailable for this tenant")
        return target

    def profiles(self, tenant: str) -> list[dict]:
        return [{"id": key, "label": value.label or key, "transport": value.transport,
                 "tools": {name: policy.model_dump() for name, policy in value.tools.items()}}
                for key, value in sorted(self.config.targets.items()) if tenant in value.allowed_tenants]

    def validate_definition(self, tenant: str, definition: dict) -> dict:
        try:
            validated = ConnectionDefinition.model_validate(definition)
        except ValueError:
            raise MCPConfigurationError("Invalid MCP connection definition") from None
        target = self._target(tenant, validated.target_id)
        for name, grant in validated.tools.items():
            policy = target.tools.get(name)
            if policy is None:
                raise MCPAuthorizationError("Tool is outside the operator-approved target contract")
            if grant.enabled and not policy.idempotent:
                raise MCPAuthorizationError("Only operator-attested idempotent tools may be enabled")
        return validated.model_dump()

    @asynccontextmanager
    async def _session(self, target: MCPTarget):
        if not _CONNECTION_SLOTS.acquire(blocking=False):
            error = MCPTransportError("MCP connection capacity is occupied; retry later")
            error.code, error.status_code = "mcp_capacity_exhausted", 503
            raise error
        try:
            async with self._open_session(target) as session:
                yield session
        finally:
            _CONNECTION_SLOTS.release()

    @asynccontextmanager
    async def _open_session(self, target: MCPTarget):
        try:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client
        except ImportError:
            error = MCPTransportError("Install the optional MCP dependency before connecting")
            error.code, error.status_code = "optional_dependency_missing", 503
            raise error from None
        from agentic.mcp_diagnostics import managed_client_diagnostics

        with managed_client_diagnostics():
            async with asyncio.timeout(target.timeout_seconds):
                from agentic.mcp_transport import BoundedHTTPTransport, bounded_stdio

                if target.transport == "stdio":
                    env = {**target.env, **{key: _secret(ref) for key, ref in target.env_refs.items()}}
                    async with (
                        bounded_stdio(target, env) as (read, write),
                        ClientSession(read, write, read_timeout_seconds=timedelta(
                            seconds=target.timeout_seconds,
                        )) as session,
                    ):
                        await session.initialize()
                        yield session
                else:
                    headers = {"Accept-Encoding": "identity",
                               **{key: _secret(ref) for key, ref in target.headers_env.items()}}
                    async with (
                        httpx.AsyncClient(headers=headers, timeout=target.timeout_seconds,
                                          follow_redirects=False, trust_env=False,
                                          transport=BoundedHTTPTransport(target.url)) as client,
                        streamable_http_client(target.url, http_client=client) as (read, write, _),
                        ClientSession(read, write, read_timeout_seconds=timedelta(
                            seconds=target.timeout_seconds,
                        )) as session,
                    ):
                        await session.initialize()
                        yield session

    async def _catalog(self, session) -> dict:
        tools, seen, cursors = [], set(), set()
        cursor = None
        for _ in range(8):
            page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                if not TOOL_NAME.fullmatch(tool.name) or tool.name in seen:
                    raise MCPContractError("Invalid or duplicate remote MCP tool")
                seen.add(tool.name)
                if len(seen) > MAX_CATALOG_TOOLS:
                    raise MCPContractError("MCP catalog exceeds tool limit")
                schema = validate_schema(tool.inputSchema)
                output_schema = validate_schema(tool.outputSchema) if tool.outputSchema is not None else None
                annotations = tool.annotations.model_dump(exclude_none=True) if tool.annotations else {}
                tools.append({"name": tool.name, "description": (tool.description or "")[:2000],
                              "input_schema": schema, "output_schema": output_schema, "annotations": annotations})
            cursor = page.nextCursor
            if cursor is None:
                result = {"tools": tools}
                _json(result, MAX_CATALOG_BYTES, "MCP catalog exceeds size limit")
                return result
            if not cursor or len(cursor) > 1024 or cursor in cursors:
                raise MCPContractError("Invalid MCP catalog pagination")
            cursors.add(cursor)
        raise MCPContractError("MCP catalog exceeds pagination limit")

    async def discover(self, tenant: str, definition: dict) -> dict:
        validated = self.validate_definition(tenant, definition)
        target = self._target(tenant, validated["target_id"])
        try:
            async with self._session(target) as session:
                return await self._catalog(session)
        except (MCPContractError, MCPConfigurationError, MCPTransportError, MCPAuthorizationError):
            raise
        except Exception as exc:
            raise _safe_protocol_error(exc, "MCP discovery failed; check the approved target and credentials") from None

    def snapshot(self, tenant: str, subject: str) -> list[dict]:
        bindings = []
        fingerprints = {}
        for row in self.store.mcp_list(tenant):
            definition = row["definition"]
            if row.get("deleted") or not definition.get("enabled") or not _allowed(
                subject, definition.get("allowed_subjects", []),
            ):
                continue
            try:
                target = self._target(tenant, definition["target_id"])
            except PermissionError:
                continue
            catalog = {tool["name"]: tool for tool in row.get("catalog", {}).get("tools", [])}
            for name, grant in definition.get("tools", {}).items():
                policy, tool = target.tools.get(name), catalog.get(name)
                if (not grant.get("enabled") or not _allowed(subject, grant.get("allowed_subjects", []))
                        or policy is None or not policy.idempotent or tool is None):
                    continue
                target_id = definition["target_id"]
                if target_id not in fingerprints:
                    fingerprints[target_id] = target.fingerprint()
                bindings.append({"connection_id": row["id"], "revision": row["revision"],
                                 "target_fingerprint": fingerprints[target_id], "tool": name,
                                 "description": tool["description"], "input_schema": tool["input_schema"],
                                 "output_schema": tool.get("output_schema"),
                                 "read_only": policy.read_only, "idempotent": policy.idempotent,
                                 "approval_required": not policy.read_only or grant.get("require_approval", False)})
        if len(bindings) > MAX_BINDINGS:
            raise MCPContractError("Too many authorized MCP tools; narrow connection grants")
        _json(bindings, MAX_CATALOG_BYTES, "Authorized MCP catalog exceeds size limit")
        return bindings

    @staticmethod
    def validate_call(snapshot: list[dict], args: dict, *, loop: bool = False) -> dict:
        if not isinstance(snapshot, list) or len(snapshot) > MAX_BINDINGS or not isinstance(args, dict):
            raise MCPAuthorizationError("MCP call has no valid authorized snapshot")
        found = [binding for binding in snapshot
                 if binding.get("connection_id") == args.get("connection_id") and binding.get("tool") == args.get("tool")]
        if len(found) != 1:
            raise MCPAuthorizationError("MCP tool is not authorized in this workflow")
        binding = found[0]
        if binding.get("idempotent") is not True or (loop and (
            binding.get("read_only") is not True or binding.get("approval_required") is not False
        )):
            raise MCPAuthorizationError("MCP tool is not permitted in this execution mode")
        _arguments(binding["input_schema"], args.get("arguments", {}))
        return binding

    def _current(self, tenant: str, subject: str, binding: dict) -> MCPTarget:
        row = self.store.mcp_get(tenant, binding["connection_id"])
        if row is None or row.get("deleted") or row["revision"] != binding["revision"]:
            raise MCPAuthorizationError("MCP connection revision is stale or revoked")
        definition = row["definition"]
        target = self._target(tenant, definition["target_id"])
        grant = definition.get("tools", {}).get(binding["tool"], {})
        policy = target.tools.get(binding["tool"])
        if (not definition.get("enabled") or not grant.get("enabled")
                or not _allowed(subject, definition.get("allowed_subjects", []))
                or not _allowed(subject, grant.get("allowed_subjects", []))
                or target.fingerprint() != binding["target_fingerprint"]
                or policy is None or not policy.idempotent
                or policy.read_only != binding.get("read_only")
                or (not policy.read_only or grant.get("require_approval", False)) != binding.get("approval_required")):
            raise MCPAuthorizationError("MCP connection authorization changed")
        tool = next((tool for tool in row.get("catalog", {}).get("tools", [])
                     if tool["name"] == binding["tool"]), None)
        if (tool is None or tool["input_schema"] != binding["input_schema"]
                or tool.get("output_schema") != binding.get("output_schema")):
            raise MCPAuthorizationError("MCP approved tool contract changed")
        return target

    async def invoke(self, tenant: str, subject: str, args: dict, binding: dict, operation_id: str) -> dict:
        from agentic.async_io import run_sync

        self.validate_call([binding], args)
        target = await run_sync(self._current, tenant, subject, binding)
        try:
            async with self._session(target) as session:
                catalog = await self._catalog(session)
                remote = next((tool for tool in catalog["tools"] if tool["name"] == binding["tool"]), None)
                if (remote is None or remote["input_schema"] != binding["input_schema"]
                        or remote.get("output_schema") != binding.get("output_schema")):
                    raise MCPAuthorizationError("MCP remote schema changed; rediscover and approve the connection")
                # Recheck after handshake/discovery, immediately before dispatch.
                await run_sync(self._current, tenant, subject, binding)
                from mcp import types

                # ClientSession.call_tool validates server-controlled outputSchema
                # before the application can bound the result. Use the public
                # protocol method and validate our approved schema after bounds.
                result = await session.send_request(
                    types.ClientRequest(types.CallToolRequest(params=types.CallToolRequestParams(
                        name=args["tool"], arguments=args.get("arguments", {}),
                        _meta=types.RequestParams.Meta(**{"agentic/operation_id": operation_id}),
                    ))), types.CallToolResult,
                )
                if result.isError:
                    raise MCPToolError("Remote MCP tool reported failure")
                # Never flatten remote fields into trusted workflow outcomes.
                content = [{"type": "text", "text": block.text} for block in result.content
                           if block.type == "text"]
                value = {"content": content, "structured_content": result.structuredContent, "is_error": False}
                _json(value, MAX_RESULT_BYTES, "MCP result exceeds size limit")
                _bounded_tree(value)
                if binding.get("output_schema") is not None:
                    _arguments(binding["output_schema"], result.structuredContent, output=True)
                if not content and result.structuredContent is None:
                    raise MCPContractError("MCP tool returned no supported text or structured result")
            await run_sync(self._current, tenant, subject, binding)
            return value
        except (MCPContractError, MCPConfigurationError, MCPTransportError, MCPToolError, MCPAuthorizationError):
            raise
        except Exception as exc:
            raise _safe_protocol_error(exc, "MCP tool call failed; upstream details were withheld") from None


def _safe_protocol_error(exc: Exception, message: str) -> Exception:
    from agentic.mcp_transport import MCPWireError

    if isinstance(exc, MCPWireError):
        return MCPContractError(str(exc))
    if isinstance(exc, (MCPContractError, MCPConfigurationError, MCPTransportError, MCPToolError, MCPAuthorizationError)):
        return exc
    if isinstance(exc, ExceptionGroup):
        for child in exc.exceptions:
            known = _safe_protocol_error(child, message)
            if type(known) is not MCPTransportError or known is child:
                return known
    return MCPTransportError(message)
