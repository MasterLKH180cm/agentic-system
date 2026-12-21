# Workflow tracing and offline evaluation

[Delivery plan](AI_QUALITY_PLAN.md) · [Collector configuration](../deploy/otel-quality.yaml)
· [LangSmith overlay](../deploy/otel-langsmith.yaml)

The workflow engine remains authoritative for permissions, approvals,
leases and retries. Offline scores and optimizer outputs cannot authorize
a tool or change an active workflow.

## Follow one workflow from submission through retrieval

Use the [companion RAGs receiver](https://github.com/MasterLKH180cm/RAGs/blob/6a6e68b323e4afef331318bb06eb9f63d7c15eaf/docs/AI_QUALITY.md) with the trust option enabled only behind
controlled ingress. Install the Agentic telemetry extra in both API and
worker environments. For Compose, include telemetry in the existing
`AGENT_EXTRAS` build list and rebuild both images.

For local development, start a private Phoenix server on port 6006 and
OpenTelemetry Collector core 0.165.0 with the supplied configuration.
Provide a Phoenix key through the collector's environment when required.
The default collector listener is loopback. Configure a private address
reachable by all three processes for separate containers.

```sh
export PHOENIX_COLLECTOR_ENDPOINT=http://127.0.0.1:6006
export QUALITY_OTLP_LISTEN=127.0.0.1:4318
otelcol --config=deploy/otel-quality.yaml
```

Set these values in the respective service environments and restart them.

```sh
# API and worker
export AGENT_TELEMETRY_ENABLED=1
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
export OTEL_TRACES_SAMPLER=parentbased_always_on
# RAGs
export RAGS_OTEL_ENABLED=true
export RAGS_OTEL_ENDPOINT=http://127.0.0.1:4318
export RAGS_OTEL_ALLOW_INSECURE=true
export RAGS_OTEL_TRUST_TRACEPARENT=true
```

Use verified TLS outside local development. Restrict collector ingress,
configure retention and remove untrusted trace headers at the edge.
The collector translates RAGs JSON and Agentic protobuf into OTLP for
Phoenix. Metrics go to the basic debug exporter in this example. Configure
a metrics backend separately for long-term storage.

For LangSmith instead, supply `LANGSMITH_API_KEY` only to the collector.
Set `LANGSMITH_PROJECT` and optionally `LANGSMITH_OTLP_ENDPOINT` for the
appropriate region. The base endpoint ends with `/otel`. The second config
replaces the trace exporter list.

```sh
otelcol --config=deploy/otel-quality.yaml --config=deploy/otel-langsmith.yaml
```

The API stores its W3C traceparent in the private workflow specification.
The public workflow view omits it. Duplicate submissions preserve the first
parent. Each attempt creates a worker span under the original request and
forwards only its traceparent to the configured RAG service. Baggage and
tracestate are excluded. Existing queued jobs without a parent can still
run. The trace represents causal ancestry across queue delays. It is one
span per step attempt, with a child for each RAG HTTP call.

To roll back, turn off Agentic telemetry and RAGs trust/export. No schema
migration is required. Previously stored IDs remain subject to workflow
retention. Use opaque step IDs since step IDs appear in telemetry.

## Verify the wire path

With the sibling RAGs checkout installed in the Agentic test environment
and the telemetry extra available, run the following from this repository.

```sh
python tests/e2e_trace.py
python tests/e2e_v02.py
```

CI keeps the existing RAGs revision `ceb6284` for historical workflows.
That revision confirms the exact requested snapshot and the validity window
of each citation. The trace receiver is based on a different release line
and does not yet include that contract. Keep historical traffic on the
compatible version until the two changes are combined. Run
`python tests/e2e_trace.py --rag-root external/trace-receiver` to select that
receiver without changing the installed historical fixture.

The trace test starts disposable HTTP APIs, a worker, proxy and OTLP receiver.
It checks exact parent IDs, duplicate handling, both wire formats and
redaction. The lifecycle test also exercises approval and MCP flows.

## Score a workflow with AgentEvals

Use Python 3.12 with uv. Inline dependencies install separately from the
service. Prepare a local JSON object with three keys.

| Key | Source |
| --- | --- |
| state | Completed GET /workflows/{id} response |
| events | All GET /workflows/{id}/events pages concatenated by increasing ID, beginning with created |
| reference | Expected action names, e.g. ["rag.search", "model.summarize"] |

```sh
uv run --script scripts/score_trajectory.py bundle.json
```

Preserve the authenticated run and tenant association. Keep the bundle
private and out of version control. Tool arguments, evidence and credentials
are excluded from the projection. The tool scores dispatch order, including
retries and `approve.<tool>` events. Use `--mode unordered` only for
interchangeable parallel actions. Both modes check run identity, dependency
completion, attempt counts and prior approval. A mismatch exits with code 1.
The projection cannot distinguish MCP operations behind the same tool or
see nested agent calls without separate events. It assumes authentic logs.

## Experiment with DSPy and GEPA

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True uv run --script scripts/optimize_routing.py
```

The command exercises GEPA with a scripted LM and synthetic splits. The
Python entry point `optimize(splits, task_lm, reflection_lm=reviewed_lm)`
accepts approved DSPy models. Each of train, validation and holdout contains
1–100 pairs of goal text and expected label. Supported labels are
`rag.search`, `math.calculate` and `abstain`. Duplicate normalized goals
are rejected. Check for topic overlap separately. Training and validation
drive candidate selection. Holdout measures the baseline and selected
candidate afterwards. The metric budget excludes final holdout evaluation
and is not a provider spend cap. Set provider timeouts and cost limits.

Run real experiments only in an approved isolated environment. Model
providers and GEPA logs may receive examples, instructions and feedback.
Review the returned instructions manually. There is no deployment hook.

## Local verification on 2026-12-21

Phoenix 23.0.0 persisted http.request, workflow.step and POST /query under
one trace through the real collector. Both collector configurations were
validated locally. LangSmith cloud delivery was not attempted. AgentEvals
matched a two-step search and synthesis run. The scripted GEPA check
returned 0.5 on two holdout cases for both programs. This exercises the
optimizer plumbing and provides no evidence of model improvement.
