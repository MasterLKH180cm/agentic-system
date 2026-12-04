# MCP connection management and permissions

Agentic manages outbound MCP connections and tool execution. RAGs remains the
knowledge service and can be registered as a trusted MCP source. The existing
`agentic-workflows` stdio server still lets an external MCP client submit and
inspect Agentic workflows; it is a separate direction of integration.

The management API and dashboard share one tenant-scoped, revisioned database
registry. UI changes and JSON imports use the same validation and authorization.
There is no file watcher that silently overwrites UI changes.

## 1. Configure approved services as the operator

Install the `mcp` extra in both the API and worker environments, retaining the
other extras your deployment uses. For example:

```bash
uv sync --locked --extra mcp --extra postgres
```

`AGENT_MCP_TARGETS_JSON` maps target IDs to fixed service configurations. It is
read at process startup. The target declares permitted tenants, exact tools,
the read-only/idempotency contract, and either a fixed executable/argument vector
or a fixed Streamable HTTP URL. A tenant administrator selects these profiles;
the browser cannot supply an executable, endpoint, credential value or Python
handler.

### A remote Streamable HTTP service

```json
{
  "company-crm": {
    "label": "Company CRM",
    "config_version": 1,
    "transport": "streamable_http",
    "url": "https://mcp.example.com/mcp",
    "allowed_tenants": ["acme"],
    "headers_env": {
      "Authorization": "ACME_CRM_MCP_AUTHORIZATION"
    },
    "timeout_seconds": 15.0,
    "tools": {
      "lookup_customer": {"read_only": true, "idempotent": true},
      "upsert_case": {"read_only": false, "idempotent": true}
    }
  }
}
```

Set `ACME_CRM_MCP_AUTHORIZATION` in the API and worker environment to the
authorization value required by that approved service, such as a bearer header.
Only the environment reference appears in target configuration; its value is
never returned in profiles, connection exports or workflow snapshots. This is
operator-provisioned service authentication, not an interactive OAuth login or
automatic token-refresh implementation.

HTTPS certificate verification is required. Redirects and ambient proxies are
disabled. Plain HTTP is accepted only for a literal loopback address in an
explicit `development` or `test` environment. Use the final service endpoint.

### The companion RAGs stdio server

This example assumes the executable and RAGs package exist at the stated paths
in **both** Agentic API and worker environments. A path inside a separate RAG
container is not automatically available to an Agentic container.

```json
{
  "acme-knowledge": {
    "label": "Acme knowledge",
    "config_version": 1,
    "transport": "stdio",
    "command": "/srv/RAGs/.venv/bin/python",
    "args": ["-m", "rags.mcp_server"],
    "cwd": "/srv/RAGs",
    "env": {"RAGS_URL": "https://rag.example.com"},
    "env_refs": {"RAGS_API_KEY": "ACME_RAGS_MCP_API_KEY"},
    "allowed_tenants": ["acme"],
    "timeout_seconds": 30.0,
    "tools": {
      "search_knowledge": {"read_only": true, "idempotent": true},
      "list_knowledge_documents": {"read_only": true, "idempotent": true}
    }
  }
}
```

For an explicitly trusted private Compose network using `http://rags:8000`,
set `RAGS_MCP_ALLOW_INSECURE_HTTP=true` in this target’s `env`. Use HTTPS for
remote services. The bridge supports loopback HTTP for local development.

Provision `ACME_RAGS_MCP_API_KEY` for the same tenant in RAGs with the dedicated
**`mcp_reader`** role. It grants exactly `rags:read`, `rags:query` and `rags:mcp`.
For a RAG HTTP service with this single credential, configure both maps there:

```bash
export RAGS_KEYS_JSON='{"REPLACE_WITH_ACME_MCP_KEY":"acme"}'
export RAGS_KEY_ROLES_JSON='{"REPLACE_WITH_ACME_MCP_KEY":["mcp_reader"]}'
```

If the RAG service also has ingestion or administrator credentials, include
every configured key in both maps with its intended roles. Omitting the role
map gives legacy keys admin-equivalent permissions; ordinary `reader` keys
do not include `rags:mcp`. See the
[RAG credential and role mapping guide](https://github.com/MasterLKH180cm/RAGs/blob/master/docs/MCP_MANAGEMENT.md#2-bind-one-rag-tenant-credential-to-one-approved-target).

Set `ACME_RAGS_MCP_API_KEY` in both Agentic process environments to that raw RAG
key, without a `Bearer ` prefix. The fixed target credential determines the
upstream identity: Agentic does not automatically forward its tenant identity
into the MCP server. Use a separate target and upstream credential for each
tenant. The RAG HTTP service must already be running.

Use `generate: false` in `search_knowledge` arguments for retrieval. The
`mcp_reader` role does not authorize document mutation, administrator access,
native agents or model generation; model-assisted retrieval strategies also
remain unauthorized. If a deployment deliberately uses a generation-capable
upstream credential, the tool's default `generate: true` can make a model
request. Agentic's model budget does not cover external RAG service costs.

Stdio uses an absolute executable and an exact argument vector with no shell.
The transport supplies a minimal operational environment; only explicit `env`
values and resolved `env_refs` are added. Applications' other environment secrets are
not forwarded. The process is trusted operator code, not an arbitrary-code
sandbox. A short-lived process/session is created and closed for each discovery
or tool call.

### Declare contracts deliberately

MCP `readOnlyHint` and `idempotentHint` annotations are displayed only as remote
metadata. They never establish permission. The operator must review each tool's
actual service contract before marking it read-only or idempotent.

Only tools with `idempotent: true` can be enabled. Agentic workers execute at
least once, so a crash after a remote effect and before persistence can cause
another dispatch. The `agentic/operation_id` MCP metadata is stable for that
workflow step, but remote servers must implement deduplication or an inherently
idempotent operation themselves; metadata alone does not guarantee it.

## 2. Provision a separate MCP administrator

Existing requester credentials can invoke explicitly granted tools but cannot
create connections or change grants. Set `AGENT_MCP_ADMIN_KEYS_JSON` to a
credential-to-tenant map with a distinct administrator credential:

```json
{
  "REPLACE_WITH_A_DISTINCT_ADMIN_CREDENTIAL": "acme"
}
```

The tenant must already exist in the service's configured tenant mappings.
Production credentials require at least 24 characters. Administrator keys must
be disjoint from requester and approver keys. There is no well-known default MCP admin key. New Compose bootstraps generate a separate random manager key in the private client.env file; existing installations explicitly provision this role.
The existing verified JWT mechanism also accepts the `mcp_admin` role; explicit
scopes can only narrow its permissions.

| Role | MCP scopes | Workflow authority from this role |
| --- | --- | --- |
| `reader` | `mcp:read` | Read workflows |
| `requester` | `mcp:read`, `mcp:use` | Submit workflows; cannot grant MCP permissions |
| `approver` | `mcp:read` | Independently approve workflow steps |
| `mcp_admin` | `mcp:read`, `mcp:manage` | No workflow submission or approval permission |

Connection management requires the `mcp_client` feature. This permission is
separate from `mcp`, which controls the existing inbound stdio bridge. No target,
connection and explicit grant means no outbound MCP tool access, even when the
feature is enabled.

## 3. Manage a connection in the dashboard

Open the Agentic dashboard and use **MCP connections & permissions**:

1. Enter the MCP administrator credential in the existing API credential field
   and select **Load MCP connections**. The panel shows the authenticated tenant,
   subject and available authority.
2. Select **New connection**, choose an approved service, and enter an ID and
   display name. New connections start disabled.
3. Set the connection's allowed identities. Use exact subjects returned by
   `GET /mcp/capabilities`; comma or newline separators work in the UI.
4. Save, acknowledge that discovery resets grants, then select **Test connection
   & discover tools**. Discovery initializes the protocol and lists tools; it
   does not execute a tool.
5. Review each discovered tool, its argument schema and the operator policy.
   Enable the intended tools, set their identity lists, and choose any additional
   approval requirement. Enable the connection and save.
6. Submit a workflow with a requester credential. Management credentials alone
   cannot execute or approve the workflow.

Both the connection and tool identity lists must admit the caller. An empty
list denies everyone. `*` permits authenticated callers with `mcp:use` in that
same tenant; it never grants access across tenants. Tool grants cannot relax
operator ceilings or another workflow policy.

Effectful tools always require an independent approver, even if a submitted
grant sets `require_approval: false`. The UI displays that checkbox as checked
and disabled. Non-idempotent tools are visible but cannot be enabled. Adaptive
agent loops use only read-only bindings with no approval requirement; use a DAG
for approved effects.

The UI also supports disable, delete, configuration import/export and metadata
change history. Deletion keeps a tombstone, so that connection ID cannot be
reused. Remote descriptions and schemas render as text. Credentials and loaded
tenant data stay in page memory and are cleared when the credential changes or
the page reloads.

## 4. Use the same management API from config tooling

All requests use the existing bearer authentication header. There is no tenant
field in a submitted connection definition; the server derives it from identity.

Create a disabled connection:

```http
POST /mcp/connections
Authorization: Bearer <mcp-admin-credential>
Content-Type: application/json
```

```json
{
  "id": "crm",
  "definition": {
    "label": "Customer records",
    "target_id": "company-crm",
    "enabled": false,
    "allowed_subjects": ["user-123"],
    "tools": {}
  }
}
```

Use the returned revision to discover tools:

```http
POST /mcp/connections/crm/discover
```

```json
{"expected_revision": 1}
```

Discovery returns another revision and clears all existing tool grants. After
review, save a grant using **the revision actually returned by your service**:

```http
PUT /mcp/connections/crm
```

```json
{
  "expected_revision": 2,
  "definition": {
    "label": "Customer records",
    "target_id": "company-crm",
    "enabled": true,
    "allowed_subjects": ["user-123"],
    "tools": {
      "lookup_customer": {
        "enabled": true,
        "allowed_subjects": ["user-123"],
        "require_approval": false
      }
    }
  }
}
```

| Endpoint | Authority | Behavior |
| --- | --- | --- |
| `GET /mcp/capabilities` | `mcp:read` | Current subject, permissions, redacted target profiles and reload policy |
| `GET /mcp/connections` | `mcp:read` | Current tenant's connection rows |
| `GET /mcp/connections/{id}` | `mcp:read` | One current tenant connection |
| `POST /mcp/connections` | `mcp:manage` | Create a new ID |
| `PUT /mcp/connections/{id}` | `mcp:manage` | Replace a definition with revision comparison |
| `DELETE /mcp/connections/{id}?expected_revision=N` | `mcp:manage` | Revoke and tombstone an ID |
| `POST /mcp/connections/{id}/discover` | `mcp:manage` | Bounded discovery, reset grants and increment revision |
| `GET /mcp/export` | `mcp:manage` | Export definitions with current revisions |
| `POST /mcp/import` | `mcp:manage` | Validate and atomically apply a versioned configuration |
| `GET /mcp/events?after=0&limit=100` | `mcp:manage` | Bounded metadata-only administrative history |

Exports use this shape, which the import endpoint also accepts:

```json
{
  "connections": [
    {
      "id": "crm",
      "expected_revision": 3,
      "definition": {
        "label": "Customer records",
        "target_id": "company-crm",
        "enabled": false,
        "allowed_subjects": [],
        "tools": {}
      }
    }
  ]
}
```

Use revision `0` only to create a new ID. Import is an atomic edit operation:
if any entry is invalid or stale, no entry changes. Omitted connections are
retained. An export preserves target references, not target configuration,
credentials or a discovered catalog. When creating in another environment,
set `expected_revision` to `0` and `definition.tools` to `{}` first; that
environment needs its own approved targets and fresh discovery before you can
apply reviewed tool grants. Changing a target clears the old catalog and grants.

Concurrent changes return `409`. Reload and review the current definition rather
than retrying with a guessed revision. A lost response can follow a committed
change; read the connection before deciding whether to retry.

## 5. Execute a permitted MCP tool

Use a requester identity present in both allowlists:

```http
POST /workflows
Authorization: Bearer <requester-credential>
Content-Type: application/json
```

```json
{
  "goal": "Look up customer C-123",
  "steps": [
    {
      "id": "customer",
      "tool": "mcp.call",
      "args": {
        "connection_id": "crm",
        "tool": "lookup_customer",
        "arguments": {"customer_id": "C-123"}
      }
    }
  ]
}
```

The remote `arguments` must match the discovered tool's schema. The control
plane snapshots the authorized connection revision and target fingerprint.
Workers check the current grant again, verify the live remote schema, enforce
approval, and dispatch through the fixed target. No direct bypass endpoint is
provided. The JSON planner sees only the bounded authorized catalog.

MCP output remains in an external-result envelope. It cannot declare itself
calibrated RAG evidence or overwrite trusted workflow outcome fields. Supported
text may become an unassessed observation with a locally assigned source ID;
normal evidence policy and synthesis validation still apply.

## 6. Hot reload policy

| Change | When it takes effect | Process restart? |
| --- | --- | --- |
| Connection create/edit/enable/disable/delete | Database revision is checked on the next dispatch | No |
| Tool enablement, subject lists, additional approval | Same revision check; existing run permissions never expand | No |
| Discovery refresh | New catalog/revision is saved and all grants are cleared | No |
| Operator command, endpoint, permitted tenants or tool contract | New deployment configuration/fingerprint | API and workers |
| Environment credentials, administrator credentials, JWT role setup, feature flags | Bootstrap/identity configuration of the relevant processes | API and workers |

This is **database-backed configuration reload**, not Python hot-module reload.
There is no periodically refreshed process-local registry and no automatic file
watcher. API and workers must use the same database and static operator config.

Target fingerprints include `config_version` (default `1`) and credential
references, but never secret values. Rotating a key for the same upstream
identity can retain that contract. If upstream identity, scopes or service
behavior changes, also increment `config_version` or introduce a new target ID
so existing workflow snapshots and approvals cannot authorize the changed
contract. Restart the API and worker together for the new static configuration.

Queued work uses the snapshotted requester subject and rechecks current MCP
connection/tool grants; it does not reauthenticate the original token against a
live identity provider. Disable a connection or remove its subject grant to
revoke pending MCP calls explicitly.

Any update invalidates the old connection revision, including a label-only edit.
A queued or resumed call with that revision fails closed; submit a new workflow
after reviewing the new configuration. Existing approvals do not authorize a
different endpoint or tool contract. Disabling and later re-enabling a connection
does not revive an old workflow's authority.

The runtime rechecks before dispatch and after the response. Revoked or changed
responses are not accepted as successful results. An effect already sent to a
remote server cannot be recalled, however; disabling a connection cannot undo
an external operation. Short-lived sessions close after each operation.

## Bounds and deliberate limits

| Item | Bound |
| --- | --- |
| Operator targets | 32 |
| Active tenant connections | 32 |
| Discovered tools per connection | 64, across at most 8 catalog pages |
| Authorized tool bindings per workflow | 32 |
| Concurrent protocol sessions | 8 per process, shared by stdio and HTTP; admission exhaustion returns 503 |
| Incoming protocol data | 262,144 bytes (256 KiB) per stdio frame or complete HTTP response stream, before JSON parsing; HTTP compression/redirects rejected |
| Each input/output schema | 8,192 UTF-8 bytes (8 KiB); bounded supported JSON Schema subset |
| Successful schema admission cache | 128 entries per process, keyed by the complete canonical schema; failures are not cached |
| Discovered/authorized catalog | 196,608 UTF-8 bytes |
| Arguments per call | 16,384 UTF-8 bytes (16 KiB) |
| Result envelope | 65,536 UTF-8 bytes (64 KiB) |
| Target operation timeout | 0.1–60 seconds, default 15 seconds; worker deadline can stop sooner |

Schema references must be canonical local JSON pointers beginning with
`#/$defs/`. Standard `~0` and `~1` pointer escapes remain supported; percent-encoded
fragments, malformed escapes, remote references, recursive contracts and
unbounded regular expression validation are rejected. Runtime validation uses
an explicit registry with no external resource retrieval. Invalid UTF-8 and
reference-resolution failures become sanitized contract errors.

The schema cache stores successful contract checks, with a fresh schema copy
returned to each caller. It does not retain grants, requester identities,
credentials, arguments or results. Every payload is validated, and live database
revisions/grants are checked before dispatch and after response as described
above. Target fingerprints are shared only within one snapshot construction;
there is no cross-request authorization cache or extra hot-reload delay.
The [2026-12-02 review](OPTIMIZATION_20261202.md) records mutation, eviction,
concurrency, reference and revocation regressions plus cold/warm measurements.

Missing optional dependencies, malformed
catalogs, unsupported results and remote tool failures are explicit failures.
The implementation supports stdio and Streamable HTTP; it does not install
arbitrary packages, expose an unrestricted URL fetcher, provide a code sandbox,
automatically follow remote `tools/list_changed` notifications, or perform an
interactive OAuth consent flow.

Managed operations suppress raw MCP SDK/HTTP diagnostics within their own execution context. Sanitized application failure categories remain available; unrelated client logs are unchanged.

The acceptance contract is [MCP_MANAGEMENT_SPEC.md](MCP_MANAGEMENT_SPEC.md).
`tests/e2e_mcp_browser.py` exercises actual API/worker/stdio-MCP/browser behavior;
its report belongs to the exact tested revision, not a general production
availability or external service correctness claim.
