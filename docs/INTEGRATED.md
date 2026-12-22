# Integrated execution and evidence contract

A standalone service retains its existing defaults. Integrated mode delegates
workflow execution, approval, retry and cross-step memory to agentic-system.
RAGs still authenticates the caller, selects the visible revision and scores
evidence. Ordinary direct knowledge queries stay available. The Agent worker
requests evidence with generation disabled and rejects incompatible responses.
No implicit transfer of keys, conversations or model credentials is permitted.

Acceptance requires a real two-service run, successful direct retrieval,
a denied second workflow, a rejected incompatible contract, independent tenant
checks, and the existing standalone, approval, cancellation and trace suites.
Keep the gateway optional, keep separate virtual keys and budgets, and never
add a second scheduler for LangGraph or a second tracing pipeline for LangSmith.

## Local launcher contract

One command must start both authenticated UIs, both APIs and an independent
worker on loopback. The portable script verifies fixed source archives before
installation. Only an explicit `--local` may install adjacent editable checkouts.
Each installer caches its own environment. SQLite data and role-specific keys
must survive Ctrl+C and a warm restart. A busy port must fail before installing.
Use synthetic evidence to verify that a workflow can answer after the restart.
The Docker development overlay must allow local admin login without changing
the default deployment or disabling authentication.

## Deployment and upgrade

| Deployment | Owner | Configuration |
| --- | --- | --- |
| RAGs alone | RAGs | Default standalone mode keeps its agent, approval and memory settings |
| Agent alone | Agent | The default does not require a RAG service to run other tools |
| Shared stack | Agent | The Agent Compose file sets `AI_PLATFORM_MODE=integrated` on both APIs and the worker |

Start a new shared stack from the agentic-system checkout with its sibling
RAGs checkout. Use the revisions tested together in the Agent CI workflow.

```sh
python scripts/bootstrap_compose.py
python scripts/check_compose.py
docker compose up -d --build --wait
python scripts/check_compose.py --live
```

The combined Compose stack uses RAGs API key authentication for the
worker. The OAuth2-only RAGs configuration does not accept these credentials.
Do not mix authentication modes on one instance. The Agent public API can
keep its own authentication settings. Keep administrative credentials out
of the worker environment.

For an existing stack, drain or finish any local RAGs workflows before
switching modes. Keep the existing database and application credentials.
Do not re-run bootstrap over an existing configuration. For each tenant,
create an independent random service token using your secret manager.
Add that token to `RAGS_KEYS_JSON` with its tenant and map it to only
`["evidence"]` in `RAGS_KEY_ROLES_JSON`. The roles map must explicitly cover
every key. Keep the intended roles for the original user keys. Replace the
tenant's `AGENT_RAG_KEYS_JSON` entry and any `AGENT_RAG_API_KEY` fallback
with the new service credential. Remove any previous privileged RAGs token
from the worker. Protect the environment file and roll out all three processes
together. An older server cannot acknowledge the contract. To roll back,
restore the paired versions and configuration after draining jobs. No workflow
state is automatically copied, resumed or deleted by the switch.

## Check the rollout

1. Use an ordinary RAGs credential to check `GET /capabilities`. Expect
   `execution.workflow_owner` to equal `agentic-system` and
   `features.agents` to be false. The RAGs admin UI hides agent controls.
2. Submit a workflow to the Agent API. Inspect the run for one retrieval
   step with contract version 2 and source identifiers from the right tenant.
3. Stop the deployment if the worker sees 403, 409 or a missing contract.
   Check the key mapping, platform mode and pinned revision together.
   Never retry with the administrator key.

## Data flow

For a direct question use the RAGs API. For a workflow the Agent worker
calls `POST /query` with `generate=false`, `X-RAG-Evidence-Contract: 2`
and `X-RAG-Tenant`. The tenant must match the authenticated credential. This interface requires
a dedicated evidence key even if an admin key would otherwise allow queries.
The tenant header can narrow access only. It never establishes identity.
The evidence key cannot list or write documents, run local agents, call
MCP directly, or use strategies that require generation. Use ordinary
hybrid retrieval for agent loops. A separately authorized direct RAGs
caller can still request advanced retrieval. The Agent is the only owner
of checkpoints, retries, tool effects, human decisions and workflow memory.
A rejected retrieval cannot become evidence through later summarization.

The [versioned response schema](https://github.com/MasterLKH180cm/RAGs/blob/master/contracts/evidence-v2.schema.json) is tested against live positive
and refusal responses. The consumer also checks version, question, requested
and actual modes, size, historical instant, source identifiers and admission
policy. Treat a rejected contract as a deployment error. Never fall back to
another tenant, a privileged credential or an unversioned response.

The optional `compose.litellm.yaml` overlay uses a common gateway with
separate service keys. Keep budgets and route authorizations per service.
External inference and trace export remain opt-in. A LangGraph host can
submit and observe the durable Agent job. Reuse the existing OpenTelemetry
chain for an optional LangSmith export. Trust incoming trace context only
at a controlled ingress. The Worker health probe checks its own polling
heartbeat, independently of the HTTP API.

Check the exact RAGs revision in `.github/workflows/ci.yml`. In CI,
`tests/e2e_v03.py` reads the schema from that checkout. Local runs with
both projects installed read it from the sibling directory. External
research fixtures keep their original direct credentials and do not
modify or take ownership of the external server.
