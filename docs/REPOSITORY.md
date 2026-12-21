# Repository layout and integration record

## Where to work

| Area | Source | Responsibility |
| --- | --- | --- |
| Browser | [frontend](../frontend/) | HTML, CSS and ordered JavaScript files |
| Tests | [tests](../tests/) | Unit, integration and end-to-end checks |
| Automation | [scripts](../scripts/) and [CI](../.github/workflows/ci.yml) | Verifiers, benchmarks and release checks |
| Evidence | [reports](../reports/) | Recorded runs. Historical paths refer to the commit measured. |
| HTTP | [api.py](../agentic/api.py) and [interfaces.py](../agentic/interfaces.py) | Application routes, dashboard, streams and hooks |
| Workflow | [runtime.py](../agentic/runtime.py), [worker.py](../agentic/worker.py) and [store.py](../agentic/store.py) | Execute, claim and commit work |
| Persistence | [persistence](../agentic/persistence/) | Schema, WAL, registries, usage and shared errors |
| Queue | [queue](../agentic/queue/) | Scheduling, event replay and read views |
| Business | [business](../agentic/business/) | Journal, operations and office tools |

Use `agentic.store.Store` and `python -m agentic.business_mcp` as before.
Internal `store_*` modules moved under `persistence/`. Business implementations
moved under `business/`. Queue dispatch, views and streams live under `queue/`.

## Acceptance criteria

- Keep a single editable browser source in the top-level `frontend/` directory. Test both the checkout and the installed wheel. Preserve HTTP routes, authentication, feature switches and browser controls.
- Group related backend code by ownership. Keep documented clients, command entry points and public API contracts stable. Retain the original coverage gates and scan all reachable history.
- Merge into the existing default branch `master` without rewriting it. Keep remote branches available for audit.

## Previously integrated snapshots

Each tip below has exactly the same Git tree as the historical mainline commit shown. Join these histories without replaying stale edits over newer code. Compare both commits with `git diff --exit-code` and verify ancestry with `git branch -r --no-merged origin/master` after fetching all remote heads.

| Branch | Tip | Identical mainline snapshot |
| --- | --- | --- |
| `docs/readme-coverage-flowcharts` | `abe7984260` | `a32d3df` |
| `feat/compose-model-providers` | `bd25d843eb` | `3aab206` |
| `feat/durable-agent-workflows` | `2736811845` | `804b05a` |
| `test/docker-compose-end-to-end` | `2012f1f555` | `d1be509` |

## Maintainability and service boundaries

Keep one deployable service per repository. RAGs owns ingestion, index selection,
tenant-filtered retrieval and citation provenance. Its built-in agents and
checkpointed templates support standalone knowledge tasks. Agentic System owns
distributed jobs, lease fencing, policy, approvals for side effects and retries.
For a combined deployment, use the Agent worker's authenticated POST /query tool
for evidence. A run has one orchestration owner. Keep separate credentials,
memory scopes, cost accounting and independent server-side validation.

Refactor without changing URLs, authorization, feature defaults, model prompts,
stored data, public SDK entry points or error handling. Check the production
package with Ruff complexity, branch, return and statement limits. Test offline
and with the paired services. Inspect coverage for both lines and branches.

### Choosing an execution path

| Work | Owner in a combined deployment | Standalone behavior |
| --- | --- | --- |
| Document versions, embeddings, ranking, citations | RAGs | Same RAGs API |
| Evidence review and human approval | Agent workflow if part of a larger job | RAGs evidence_review template for a local review |
| Planning, tools, retries, deadlines | Agent worker and durable queue | Native RAGs loop for knowledge tools |
| Conversation and approved observations | RAGs for its own sessions | Never copy to workflow memory implicitly |
| Cross-step memory and checkpoints | Agent workflow namespace | Keep separate from the knowledge index |
| Model credentials and accounting | Each service authorizes and accounts for its own requests | A common model gateway is optional |

For example, a purchase request can retrieve the policy through rag.search,
present the evidence for approval, then invoke the authorized business tool.
The workflow owns the idempotency key and final status. Do not launch a second
RAGs workflow for that same request. A normal knowledge-base question can go
straight to RAGs. Keep both sides of the evidence contract tested, especially
tenant scope, historical cutoffs, refusals and cited source IDs.

### Quality checks

Run the following from the repository root. CI enforces the default Ruff limits
of 10 for cyclomatic complexity, 12 for branches, 6 for returns and 50 for
statements. These are per-function limits. Web routes, model validation and
execution logic can evolve independently.

```sh
uv run --locked --extra dev ruff check agentic --select B,SIM,C901,PLR0911,PLR0912,PLR0915,PERF,RET,RUF
```

Start with [plan resolution](../agentic/control.py), [tools](../agentic/tools.py),
[evidence checks](../agentic/evidence.py), [model schemas](../agentic/model_schema.py)
and [worker finalization](../agentic/worker.py). The companion
[RAGs retrieval service](https://github.com/MasterLKH180cm/RAGs/blob/master/rags/retrieval.py)
selects the authorized knowledge scope.
