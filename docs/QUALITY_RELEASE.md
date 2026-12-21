# Quality release specification

## Acceptance contract

1. Run the published Qwen generation artifact on CPU with locally bound
   inference, hash validation, synthetic cases and no production credentials.
   Measure both candidate and baseline on unseen prompts. Do not promote an
   optimization on a tie. Keep frozen admission separate and enforce its
   existing thresholds. A failed quality gate remains a failed gate.
2. Score cited answers and unsupported statements automatically. Refusals,
   unavailable judges, and invalid predictions are distinct outcomes.
3. Support versioned planner instructions and rollback by immutable selection.
   Resolve the tenant before looking up any version. Snapshot the resolved
   version. Policy and approval checks remain authoritative.
4. Branch a read-only DAG from completed dependencies in a new run. Recheck
   the current policy and isolate the source run. Do not carry credentials,
   effects or approvals. Bound parallel subgraphs and use the ordinary queue.
5. Provide a LangGraph adapter and a portable, independently installable
   cross-service contract with no required hosted tooling.
6. Inspect tracked sources, dependency locks and configuration. Separate
   automated findings from verified defects. Split large modules by ownership,
   preserve public imports, and run regression, process and CI checks.

Acceptance evidence and limitations are recorded alongside the release.

## Reproduce the local model experiment

Use a dedicated Python 3.12 environment and a loopback llama.cpp b12631
server. Verify Qwen/Qwen3-1.7B-GGUF revision
`90862c4b9d2787eaed51d12237eafdfe7c5f6077`, file `Qwen3-1.7B-Q8_0.gguf`,
SHA-256 `061b54daade076b5d3362dac252678d17da8c68f07560be70818cace6590cb1a`.
Use synthetic examples only. Keep hosted tracing disabled.

```sh
llama-server --model Qwen3-1.7B-Q8_0.gguf --alias qwen/Qwen3-1.7B \
  --host 127.0.0.1 --port 18081 --ctx-size 8192 --parallel 1 --threads 4 \
  --n-gpu-layers 0 --no-webui --reasoning off --jinja --temp 0 --seed 42
```

In a second shell use `uv run --script scripts/qwen_routing.py`. The [measured
GEPA run](qwen-routing.json) used DSPy 3.5.1, GEPA 0.1.4 and a metric budget
of 12. It recorded 29 model calls. Both programs got 4 of 6 holdout routes
right. The retained instructions did not change. Keep training, validation
and holdout examples separate. Do not use these six cases to claim general
performance or select future prompts.

## Workflow API

Use the existing tenant-bound credential for each request. The examples
show JSON bodies. Registration needs `registry:write`. Submissions require
`workflow:write`. A fork also requires read access to the source.

1. POST `/registry/prompts` with
   `{"name":"planner","version":1,"instructions":"Use evidence for factual answers."}`.
   Register changes under a new version. POST `/workflows` with
   `{"goal":"Find the warranty terms","runtime_mode":"agent_loop","prompt_id":"planner","prompt_version":1}`.
   Omitting the version selects the latest at submission. To roll back,
   pin the old version on new requests or republish its content as a new
   version. Existing runs retain their snapshot. The offline planner stays
   deterministic. A registered agent keeps its own instructions.
2. POST `/workflows/{run_id}/forks` with
   `{"from_step":"second","args":{"expression":"1+2"},"idempotency_key":"replay-1"}`.
   A completed read-only DAG is required. Optional args replace those of
   the selected node. The new run replays that step and all downstream steps.
   Other completed results are copied with zero attempts and a `reused`
   event. Inspect `specification.fork` for lineage. Copied evidence remains
   historical. Fork at retrieval to refresh it. Model calls incur fresh usage.
   Approvals, memory, MCP, artifacts, nested agents and policy drift in
   evidence admission are excluded. Never reuse a key for a different edit.
3. Register an agent with POST `/registry/agents` and
   `{"name":"calc","version":1,"allowed_tools":["math.calculate"],"evaluator":"arithmetic"}`.
   Submit the following to `/workflows`.

```json
{
  "goal": "Check both totals",
  "team": [
    {"agent_id":"calc","agent_version":1,"goal":"Calculate 2+4"},
    {"agent_id":"calc","agent_version":1,"goal":"Compute 3*7"}
  ]
}
```

One to six pinned members run as independent, checkpointed `agent.run`
steps. A `data.merge` step joins their outputs. Each member uses the
intersection of its read-only capabilities and the workflow policy.
The join counts against the DAG step cap. Member plans have their own step
and round limits. Token and cost reservations use the same parent run.
No member can spawn another team. The existing queue controls concurrency.

## Optional LangGraph integration

Install `langgraph==1.3.5` only in the calling application. Pass
`build_graph(submit, read, checkpointer=...)` from `agentic.langgraph_adapter`
an authenticated submit callback accepting an idempotency key and returning
a run UUID, and a read callback that returns the authorized workflow.
Bind the goal, tenant and credentials outside the graph. Use a private
checkpointer namespace and a unique opaque thread ID per principal and run.
Keep tracing disabled unless explicitly approved. Use a durable checkpointer
for restarts. The test uses in-memory checkpoints.

```python
from langgraph.types import Command

config = {"configurable": {"thread_id": thread_id}}
state = graph.invoke({"idempotency_key": request_key}, config)
# After a worker update or an independently authorized approval
if state.get("__interrupt__"):
    state = graph.invoke(Command(resume=True), config)
```

Resume only checks workflow status. The API retains authority over approval
and cancellation. Run `python tests/e2e_langgraph.py` with both applications
installed to verify the approval boundary and single submission.
Build the shared, dependency-free wheel using
`uv build --wheel agentic/quality_contracts`. RAGs vendors the same module
under its own namespace. CI checks byte equality with the paired revision.

## Verification and deployment limits

- `uv audit --locked` checked 71 core packages. The LiteLLM proxy lock
  includes patched semver and LiteLLM 1.114.2. The original proxy required
  orjson 3.13.0, affected by PYSEC-2026-4403 through PYSEC-2026-4406.
  Its replacement uses meteorjson. Repeat pip-audit found no advisories
  in the isolated proxy lock. The [signed index](litellm-signature-20261221.json)
  was verified using Cosign 3.1.4. Image contents require a separate review.
  Track [the maintenance window](https://blog.trailofbits.com/2026/12/10/unpatched-critical-vulnerabilities-in-orjson/)
  before 2027-05-31.
- Use `bandit -r agentic scripts tests`, `gitleaks git --redact`,
  `actionlint`, `radon cc agentic -s` and
  `vulture agentic scripts tests --min-confidence 80`. Review generated
  SQL fragments separately from bound data. Keep the total request deadline
  alongside the per-operation transport timeout. Gitleaks checkout matches
  were report hashes. Callback parameters flagged by Vulture are required
  by the optimizer interface.
- The storage facade retains leases, dispatch and lifecycle transitions.
  Registry, memory and MCP operations live in `persistence/registry.py`. Billing
  reservations and artifact references live in `persistence/usage.py`. The exception
  classes retain their public imports.
- To roll back, stop submitting these optional workflow fields, drain
  new team and fork runs before downgrading workers, and leave immutable
  snapshots intact. No schema migration is needed.

## Container and static scan boundary

[Trivy image inventory and advisory IDs](container-scan-20261221.json)
records the Linux amd64 inputs on 2026-12-21. Python 3.12 slim had
51 high package findings. The PostgreSQL 17 image with pgvector 0.8.7
had 4 critical and 141 high findings. Critical packages include libxml2,
libsqlite3, zlib and the Go standard library in gosu. Neither tested
Trixie alternative cleared the critical findings. A distribution or
extension upgrade requires a database compatibility and restore test.
Keep database ports private and review patched images before deployment.
The gateway image changed from 16 to 4 high package findings. The latter share
one glibc advisory. The service lock and the operating system packages are
separate inventories.

Recheck each recorded digest with `trivy image --platform linux/amd64 --scanners vuln IMAGE`.
Trivy flagged DS-0026 on the shared image. Compose defines the API probe
at service level. An HTTP probe would be unsuitable for a background worker.
These checks do not cover a production network, mounted secrets or host policy.

Bandit found no high-severity alerts across the package, scripts and tests.
Application medium alerts by rule were B608 (13).
The SQL alerts concern constructed query text. Bind values separately and
review identifier and clause sources on each change. Review findings before
release even when the dependency audit is clean.

Radon measured `model_routes` at 32 (previously 75). The evidence collector
remains a priority for subsequent refactoring.
The measurements describe individual functions. They do not imply a
corresponding reduction in total program complexity.

## Concurrent SQLite startup

The API and worker may open the same empty database concurrently. Establish
persistent WAL mode once per store startup, before schema migration. Retry
only SQLite BUSY/LOCKED responses to this mode change, with capped backoff
and a 20-second deadline. Other failures abort startup. Normal connections
retain their 20-second busy timeout and never renegotiate journal mode.
The PostgreSQL and in-memory paths skip this step.
