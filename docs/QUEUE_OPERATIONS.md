# Workflow queue operations

## Acceptance contract

Work may enter through the authenticated workflow API or one of its existing adapters. RAGs keeps its synchronous retrieval API. The Agent service owns the durable queue for long workflows, including calls to RAGs. Each accepted submission returns a stable run ID. A duplicate must resolve to the same run before admission limits are applied.

An event stream reads its event page and current queue state in one tenant-scoped database snapshot. A terminal frame must follow all events visible at completion. Idle progress checks read step IDs and statuses without copying tool arguments, outputs, checkpoints or workflow specifications. Individual connections continue to revalidate credentials and namespace grants.

The optional OTLP exporter counts successful admissions, idempotent duplicates and refusals due to queue capacity. It records time in seconds from admission to first dispatch for work reaching a worker, once per workflow. Attribute values come from a fixed set of outcomes and workload classes. Tenants, user IDs, workflow contents and run IDs are excluded from these metric labels. Durable timestamps remain the source of truth if a worker stops before exporting a sample.

## Submit, follow and cancel

Open the **Workflows** dashboard with a tenant credential to submit a task, follow the current stage or copy a workflow link. A reader can inspect an authorized workflow. Cancellation requires an identity with write access to that workflow's namespace. Use the same idempotency key and payload when retrying an uncertain HTTP submission. A changed payload under the same key returns 409.

For example, submit a research job to the Agent API. Set `AGENT_URL` to the Agent endpoint and `AGENT_TOKEN` to a credential with the required workflow permissions. Use a new key for a new logical request.

```bash
curl -i --request POST "$AGENT_URL/workflows" \
  -H "Authorization: Bearer $AGENT_TOKEN" -H 'Content-Type: application/json' \
  --data '{"goal":"Find the current expense policy","idempotency_key":"expense-lookup-001","steps":[{"id":"retrieve","tool":"rag.search","args":{"question":"What is the current expense policy?","mode":"hybrid","top_k":3}}]}'
```

HTTP 202 returns the workflow ID and a relative `Location`. Read that location with the same authorization to see `queue.stage`, `queue.wait_seconds`, `queue.active_steps` and the workflow's normal results. Follow `GET /workflows/{id}/events/stream` to receive updates. On reconnect send the last durable event ID in `Last-Event-ID`. The stream refreshes queue state. A disconnect leaves the workflow active. To stop the workflow, send `POST /workflows/{id}/cancel`. Cancellation prevents later commits from a stale lease. A remote side effect already sent can still complete.

When the queue is full the server returns 429 with `Retry-After`. Wait at least that long, add jitter and retry with the original key. Use a bounded number of attempts or an overall client deadline. Cancelling a queued workflow releases its admission capacity. Approval-waiting workflows continue to count until they reach a terminal state.

## Deployment and measurement

Configure API and workers with the same queue settings. Each service instance must use the same PostgreSQL workflow database for a multi-host deployment. SQLite supports small deployments on a shared local filesystem. The queue and lease updates commit to the workflow database. Redis remains optional for distributed API rate limiting.

| Variable | Default | Meaning |
| --- | ---: | --- |
| `AGENT_MAX_QUEUED_RUNS` | 100 | Maximum nonterminal workflows per tenant |
| `AGENT_MAX_GLOBAL_QUEUED_RUNS` | 1,000 | Maximum nonterminal workflows across the fleet |
| `AGENT_QUEUE_INTERACTIVE_RESERVED_SLOTS` | 1 | Prefer eligible interactive work while fewer than this many live interactive leases exist, subject to the batch turn. Zero shares rotation across classes. |
| `AGENT_QUEUE_INTERACTIVE_BURST` | 3 | Maximum consecutive interactive claims before an eligible batch gets a turn under class preference |

A single approval-free local arithmetic or merge step qualifies for the interactive class. Retrieval, models, external tools, multi-step plans and legacy work use the batch class. Classification is based on the resolved plan. The scheduler lends idle capacity across the two classes. It cannot interrupt an already executing tool or guarantee a start time when every worker is occupied. Bounds apply to admitted workflows, and the availability of a downstream model or tool is a separate capacity constraint.

Existing databases receive additive queue columns and recover known timestamps from their event records. During rollout, drain old API admission writers before relying on the fleet-wide cap. Drain old workers before relying on tenant and class scheduling. Existing HTTP clients can keep using the upgraded API. Apply a database backup and allow time for historical event backfill before starting the full fleet. Coordinate worker settings across replicas. Older clients retain the existing HTTP contracts.

With telemetry enabled, graph the rate of `agentic.queue.submissions` by `outcome` and the p95 of `agentic.queue.initial_wait` by `queue.class`. Also compare admission-to-completion times and rejected demand. Cancellation before first execution and unfinished jobs do not contribute to the initial-wait histogram. Use the durable run detail for a workflow that is still waiting. The load harness reconciles accepted, rejected, cancelled and completed work and measures wait times separately by test tenant and workload class. [Workload and acceptance criteria](QUEUE_LOAD_SPEC.md) · [Comparative burst and sustained results](QUEUE_LOAD_RESULTS.md)
