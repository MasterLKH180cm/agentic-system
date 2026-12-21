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
