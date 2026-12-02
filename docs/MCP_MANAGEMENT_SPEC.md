# Managed MCP connections and permissions

## Scope and ownership

Agentic owns outbound MCP clients, tenant connection management, authorization,
workflow dispatch and its management UI. RAGs remains a separate knowledge
service and an existing stdio MCP server that can be registered as a trusted
source. A dedicated RAGs mcp_reader role grants only read, query and MCP scopes.
Do not duplicate outbound control planes or mix knowledge indexing with
execution permissions. Existing inbound MCP servers remain compatible.

## Configuration boundary

`AGENT_MCP_TARGETS_JSON` is an operator-owned mapping of immutable target IDs to
stdio or Streamable HTTP configurations. A target declares exact allowed tenants,
a fixed command/argument vector or fixed endpoint, credential environment
references, bounded timeout, and an explicit per-tool read-only/idempotent
contract. No request or registry definition supplies an executable, arbitrary URL,
credential value, or new Python function. The SDK is optional and loaded only
when a configured connection is contacted. No targets means no external access.

MCP server annotations are advisory and never grant execution rights. Operators
must review a tool implementation/service before attesting to its contract.
Only operator-listed, idempotent tools may be enabled. This preserves the
worker at-least-once execution contract; an MCP idempotency metadata hint alone
is not proof of a server's behavior. Effectful tools require the existing
independent human approval gate. Adaptive loops accept only read-only calls
that do not require approval.

## Persistence and tenant authorization

Connection rows live in the existing PostgreSQL/SQLite store and contain a
server-side tenant, ID, revision, label, target ID, enabled flag, subject allowlist,
per-tool grants, bounded discovered catalog and timestamps. Secrets never enter
rows, exports, API responses, workflow snapshots, audit records or browser storage.
An empty subject allowlist denies all; `*` means any authenticated caller of the
same tenant with `mcp:use`. Connection and tool allowlists intersect.

A distinct `mcp_admin` role has `mcp:read` and `mcp:manage`; it is not implicitly
a requester or approver. Explicitly provision `AGENT_MCP_ADMIN_KEYS_JSON`, or use
the existing verified identity mechanism with role/scope narrowing. No well-known default administrator credential is added. New Compose bootstraps
provision a distinct random manager credential in private client configuration. Requesters receive `mcp:read`/`mcp:use`;
readers and approvers may inspect redacted management metadata. Every operation
authorizes before database or remote access. `mcp_client` is a separate feature
from the existing inbound `mcp` feature.

Every mutation compares `expected_revision` in the same transaction as the
write and metadata-only audit event. Conflicts return 409. Deletes leave
tombstones; IDs cannot be reused. Atomic imports validate every entry first,
then check all revisions and apply all entries in one transaction; omitted
connections remain untouched. Exports contain definitions/revisions, not
credentials or trusted executable configuration. Discovery refresh clears tool
grants so an administrator explicitly reapproves the catalog. Changing target
clears catalog and grants.

## Hot reload decision

Database connection state, grants, discovered schemas and revocations are
observed without restarting API/worker. No filesystem watcher, arbitrary module
reload, or process-local-only registry is used. Each workflow saves a bounded
catalog and exact revision/target fingerprint. Every dispatch checks current
connection state, subject authorization, revision and operator target identity.
Updated permissions never silently expand an existing run. A stale, disabled,
deleted, or unauthorized binding fails closed before dispatch. Recheck after
the response so revoked/stale results are not admitted as successful evidence.

A call already delivered to a remote service cannot be undone by a permission
change. The response may be discarded, while an external effect may already
have occurred. Short-lived sessions are closed per discovery/call; no stale
connection pool survives a revision change. Static transport targets, executable
paths, endpoint addresses, environment credential bindings and feature/bootstrap
authorization configuration require coordinated API/worker restart. Target
fingerprints detect mismatched static configurations across processes.

## HTTP contract

- `GET /mcp/capabilities`: current subject/scopes, manage/use flags, sanitized
  operator profiles, bounds and reload policy.
- `GET /mcp/connections`: authorized tenant rows.
- `POST /mcp/connections`: `{id, definition}`.
- `GET /mcp/connections/{id}`: one authorized row.
- `PUT /mcp/connections/{id}`: `{expected_revision, definition}`.
- `DELETE /mcp/connections/{id}?expected_revision=N`: tombstone.
- `POST /mcp/connections/{id}/discover`: `{expected_revision}`; handshake and
  bounded catalog discovery only, never a tool execution.
- `GET /mcp/export` and `POST /mcp/import`: explicit versioned configuration
  export/import, with no automatic startup overwrite of UI changes.
- `GET /mcp/events`: bounded metadata-only administrative audit history.

Definition shape: `{label, target_id, enabled, allowed_subjects, tools}`.
Each tool grant is `{enabled, allowed_subjects, require_approval}`. Read-only
and idempotency ceilings come from operator target policy and are not editable
by a tenant UI. No direct unapproved tool-call endpoint is introduced.

## Workflow integration

One typed dispatcher `mcp.call` accepts `connection_id`, remote `tool` and
`arguments`; the server validates the latter against the approved local JSON
schema. No user-provided remote schema or URL is accepted. The control plane
resolves permitted bindings before enqueue, deep-copies input steps, forces
approval where required and rejects unavailable or stale contracts. Planning
receives only a bounded authorized catalog. Workers reauthorize each call;
lease/deadline/cancellation fencing and existing approvals remain authoritative.

Remote result data stays inside an MCP envelope. Read-only textual observations
may receive locally created source identities; remote metadata cannot impersonate
RAG calibrated admission, forge trusted citations, or override typed outcomes.
Such evidence remains unassessed external content under the existing evaluator.

## Transport contract

Use the repository-locked MCP Python SDK, not APIs from a newer incompatible
major release. Support stdio and Streamable HTTP with scoped, short-lived
ClientSession lifetimes. TLS verification is mandatory for remote HTTP; plain
HTTP is limited to explicit loopback development/test targets. Disable ambient
proxy trust and redirects. Credential headers are target-owned. Stdio uses an
exact executable/argument vector without a shell; credentials are explicit
references and no ambient application secrets are forwarded.

Limit concurrent sessions to eight per process. Cap each raw stdio frame and
HTTP response at 256 KiB before parsing, reject HTTP compression/redirects,
and terminate/reap stdio processes during bounded cleanup.
Bound target count, connections, discovered tools, pagination, schemas,
arguments, results and operation duration. Local JSON Schema validation must
never resolve remote references. Unsupported or unsafe schema forms fail
explicitly. Validate both input and output schemas before dispatch and bound the result
before validating output. Upstream exceptions are mapped to sanitized error
codes/messages; context-local SDK log filters also prevent raw diagnostic leaks.
Credential values are excluded from fingerprints: an upstream account or
authority change must increment target config_version or select a new target.
Queued work checks the snapshotted subject and current MCP grants, not live IdP
role revocation; disable/revoke grants to stop queued dispatches.

## Management UI

A tenant-scoped MCP section lists configured connections and immutable target
profiles, supports create/edit/disable/delete, discovery, grant editing and
import/export. Display current subject, revision, per-tool contract and mandatory
approval. Explain disabled defaults, empty allowlist semantics and coordinated
restart requirements. Credential changes clear in-memory management data and
prevent stale responses from rendering or writing into another user's view.
Render all remote metadata as text; never store credentials in localStorage.

## Acceptance evidence

1. Unit: strict definitions, target validation, secret redaction, schema and
   result bounds, no trust from annotations, default-deny permissions.
2. Persistence/API: SQLite plus PostgreSQL-compatible CAS, stale update/import
   rollback, no cross-tenant access, no requester self-escalation, deletion
   tombstones, permission/audit handling and coordinated config fingerprints.
3. Protocol: real SDK stdio and HTTP fixtures, paginated discovery, malformed
   contracts, timeout/cleanup, schema drift, remote failures and revoked calls.
4. Runtime: actual durable worker executes an authorized MCP call; revoked or
   changed snapshots cannot dispatch; effects wait for independent approval;
   read-only loops cannot use effectful grants.
5. Browser: actual API and server fixture support connection discovery, grant
   save, hot disable, conflict handling, denial, safe metadata rendering and
   credential isolation.
6. Regression: existing unit/integration gates and real RAG/Agentic smoke remain
   green; README and technical inventory describe implemented limits accurately.

## Source rationale

MCP tool annotations are untrusted hints, not authorization contracts:
https://blog.modelcontextprotocol.io/posts/2026-03-16-tool-annotations/

SDK API compatibility is checked against installed/locked `mcp` 1.x source.
The upstream SDK main branch may describe a newer major API and is not copied
without checking the dependency lock.
