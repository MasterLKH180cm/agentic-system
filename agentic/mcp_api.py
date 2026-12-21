"""Tenant MCP configuration API; executable targets stay operator-owned."""
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentic.async_io import run_sync
from agentic.auth import Principal
from agentic.features import FeatureDisabled
from agentic.mcp_management import MCPContractError, MCPTransportError
from agentic.schemas import NAME_PATTERN
from agentic.store import MCPRevisionConflict


ConnectionID = Annotated[str, Path(pattern=NAME_PATTERN)]


class MCPRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CreateConnection(MCPRequest):
    id: str = Field(pattern=NAME_PATTERN)
    definition: dict


class RevisionRequest(MCPRequest):
    expected_revision: int = Field(ge=1, lt=2**31 - 1)


class UpdateConnection(RevisionRequest):
    definition: dict


class ImportConnection(CreateConnection):
    expected_revision: int = Field(ge=0, lt=2**31 - 1)


class ImportRequest(MCPRequest):
    connections: list[ImportConnection] = Field(min_length=1, max_length=32)


def _mcp_dependencies(auth, config):
    def require(scope: str, *, allow_disabled: bool = False):
        def dependency(request: Request, authorization: Annotated[str | None, Header()] = None) -> Principal:
            principal = auth.authenticate(authorization)
            auth.require(principal, scope)
            if not allow_disabled:
                config.features.require("mcp_client")
            if request.headers.get("x-agent-interface") == "mcp":
                config.features.require("mcp")
            if not auth.limiter.take(principal.tenant + ":" + principal.subject):
                raise HTTPException(429, "Request rate exceeded", headers={"Retry-After": "60"})
            return principal
        return dependency

    MCPInspector = Annotated[Principal, Depends(require("mcp:read", allow_disabled=True))]
    MCPReader = Annotated[Principal, Depends(require("mcp:read"))]
    MCPAdministrator = Annotated[Principal, Depends(require("mcp:manage"))]
    return MCPInspector, MCPReader, MCPAdministrator, require


def _mount_catalog(app, MCPInspector, config, manager, require, MCPReader, store, connection):
    @app.get("/mcp/capabilities")
    def capabilities(principal: MCPInspector) -> dict:
        enabled = config.features.enabled("mcp_client")
        return {"tenant": principal.tenant, "subject": principal.subject, "scopes": sorted(principal.scopes),
                "enabled": enabled, "can_manage": enabled and "mcp:manage" in principal.scopes,
                "can_use": enabled and "mcp:use" in principal.scopes,
                "profiles": manager.profiles(principal.tenant) if enabled else [],
                "limits": {"max_connections": 32},
                "reload": {"hot": ["connections", "tool_grants", "discovery"],
                           "restart_required": ["targets", "credentials", "roles", "feature_flags"],
                           "in_flight": "Calls already dispatched may finish; queued and subsequent calls revalidate current revisions."}}

    @app.get("/mcp/bindings")
    def available_bindings(principal: Annotated[Principal, Depends(require("mcp:use"))]) -> list[dict]:
        """Return only tools this identity can use, with arguments and approval requirements."""
        try:
            bindings = manager.snapshot(principal.tenant, principal.subject)
        except MCPContractError:
            raise HTTPException(422, "Authorized catalog exceeds limits; ask an administrator to narrow grants") from None
        return [{key: binding[key] for key in (
            "connection_id", "tool", "description", "input_schema", "approval_required", "read_only",
        )} for binding in bindings]

    @app.get("/mcp/connections")
    def connections(principal: MCPReader) -> list[dict]:
        return store.mcp_list(principal.tenant)

    @app.get("/mcp/connections/{connection_id}")
    def get_connection(connection_id: ConnectionID, principal: MCPReader) -> dict:
        return connection(principal.tenant, connection_id)


def _mount_connection_writes(app, MCPAdministrator, prepare, store, failure, connection):
    @app.post("/mcp/connections", status_code=201)
    def create(payload: CreateConnection, principal: MCPAdministrator) -> dict:
        try:
            definition, catalog = prepare(principal.tenant, payload.definition, None)
            return store.mcp_put(principal.tenant, payload.id, definition, catalog, 0, principal.subject, "create")
        except (ValueError, PermissionError, LookupError) as exc:
            raise failure(exc) from exc

    @app.put("/mcp/connections/{connection_id}")
    def update(connection_id: ConnectionID, payload: UpdateConnection, principal: MCPAdministrator) -> dict:
        previous = connection(principal.tenant, connection_id)
        try:
            definition, catalog = prepare(principal.tenant, payload.definition, previous)
            return store.mcp_put(principal.tenant, connection_id, definition, catalog,
                                 payload.expected_revision, principal.subject)
        except (ValueError, PermissionError, LookupError) as exc:
            raise failure(exc) from exc

    @app.delete("/mcp/connections/{connection_id}")
    def delete(connection_id: ConnectionID, principal: MCPAdministrator,
               expected_revision: int = Query(ge=1, lt=2**31 - 1)) -> dict:
        connection(principal.tenant, connection_id)
        try:
            return store.mcp_delete(principal.tenant, connection_id, expected_revision, principal.subject)
        except (ValueError, PermissionError, LookupError) as exc:
            raise failure(exc) from exc


def _mount_discovery(app, MCPAdministrator, connection, failure, manager, store):
    @app.post("/mcp/connections/{connection_id}/discover")
    async def discover(connection_id: ConnectionID, payload: RevisionRequest, principal: MCPAdministrator) -> dict:
        previous = await run_sync(connection, principal.tenant, connection_id)
        if previous["revision"] != payload.expected_revision:
            raise failure(MCPRevisionConflict())
        try:
            definition = manager.validate_definition(principal.tenant, previous["definition"])
            catalog = await manager.discover(principal.tenant, definition)
        except FeatureDisabled:
            raise
        except (ValidationError, ValueError, PermissionError, LookupError) as exc:
            raise failure(exc) from exc
        except MCPTransportError as exc:
            raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc
        except Exception as exc:
            raise HTTPException(502, "MCP discovery failed; no configuration was changed") from exc
        # Even an unchanged schema can have new upstream behavior. Refresh is
        # explicit and revokes all grants until the administrator reviews them.
        definition["tools"] = {}
        try:
            return await run_sync(store.mcp_put, principal.tenant, connection_id, definition, catalog,
                                  payload.expected_revision, principal.subject, "discover")
        except (ValueError, PermissionError, LookupError) as exc:
            raise failure(exc) from exc


def _mount_transfer_and_events(app, MCPAdministrator, store, prepare, failure):
    @app.get("/mcp/export")
    def export(principal: MCPAdministrator) -> dict:
        return {"connections": [{"id": row["id"], "expected_revision": row["revision"],
                                  "definition": row["definition"]} for row in store.mcp_list(principal.tenant)]}

    @app.post("/mcp/import")
    def import_connections(payload: ImportRequest, principal: MCPAdministrator) -> dict:
        try:
            entries = []
            for entry in payload.connections:
                previous = store.mcp_get(principal.tenant, entry.id)
                definition, catalog = prepare(principal.tenant, entry.definition, previous)
                entries.append({"id": entry.id, "expected_revision": entry.expected_revision,
                                "definition": definition, "catalog": catalog})
            return {"connections": store.mcp_import(principal.tenant, entries, principal.subject)}
        except (ValueError, PermissionError, LookupError) as exc:
            raise failure(exc) from exc

    @app.get("/mcp/events")
    def events(principal: MCPAdministrator, after: int = Query(default=0, ge=0, le=2**63 - 1),
               limit: int = Query(default=100, ge=1, le=100)) -> list[dict]:
        return store.mcp_events(principal.tenant, after, limit)


def install_mcp_api(app, *, config, store, auth, manager) -> None:
    """Use the same authenticated control plane for UI and JSON configuration."""

    MCPInspector, MCPReader, MCPAdministrator, require = _mcp_dependencies(auth, config)

    def failure(exc: Exception) -> HTTPException:
        # Transport errors and validation errors may contain remote content,
        # command details, or operator credentials. Do not reflect them.
        if isinstance(exc, MCPRevisionConflict):
            return HTTPException(409, "MCP configuration changed; reload before applying this change")
        if isinstance(exc, PermissionError):
            return HTTPException(403, "MCP operation is not permitted")
        if isinstance(exc, LookupError):
            return HTTPException(404, "MCP connection or target not found")
        return HTTPException(422, "Invalid MCP configuration or tool grant")

    def connection(tenant: str, connection_id: str) -> dict:
        row = store.mcp_get(tenant, connection_id)
        if row is None or row["deleted"]:
            raise HTTPException(404, "MCP connection not found")
        return row

    def prepare(tenant: str, definition: dict, previous: dict | None) -> tuple[dict, dict]:
        target_changed = previous is not None and previous["definition"]["target_id"] != definition.get("target_id")
        if target_changed:
            # Old grants cannot be validated against (or transferred to) a new
            # target, which may expose entirely different tool names.
            definition = {**definition, "tools": {}}
        validated = manager.validate_definition(tenant, definition)
        catalog = previous["catalog"] if previous is not None and not target_changed else {"tools": []}
        discovered = {tool["name"] for tool in catalog.get("tools", [])}
        if set(validated.get("tools", {})) - discovered:
            raise ValueError("Discover tools before configuring grants")
        return validated, catalog

    _mount_catalog(app, MCPInspector, config, manager, require, MCPReader, store, connection)
    _mount_connection_writes(app, MCPAdministrator, prepare, store, failure, connection)
    _mount_discovery(app, MCPAdministrator, connection, failure, manager, store)
    _mount_transfer_and_events(app, MCPAdministrator, store, prepare, failure)
