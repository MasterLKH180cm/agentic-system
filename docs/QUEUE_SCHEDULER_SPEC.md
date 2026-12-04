# Durable workflow queue

All submitters share a database-backed queue. Admission authenticates the tenant and resolves the workflow using existing policy. A single resolved, approval-free `math.calculate` or `data.merge` step uses the interactive class. Other plans, including dynamic steps and pre-upgrade runs, use batch. Clients cannot assign urgency, tenant or tool cost.

Submission checks for an identical tenant idempotency key before either capacity limit. A conflicting key keeps its existing conflict semantics. The existing tenant cap defaults to 100 nonterminal runs and the new fleet-wide cap defaults to 1,000. Admission counts queued, executing and approval-waiting runs in the same serialized transaction as insertion. A terminal run releases capacity immediately. Busy submissions receive HTTP 429 and retry guidance.

Each successful step lease consumes one dispatch turn. A persisted turn cursor orders eligible tenants least recently served **within each class**, then eligible runs by persisted admission timestamp and stable workflow ID. New tenants join at the current turn. The scheduler removes an idle tenant/class cursor when its last nonterminal run exits. The selected class prefers interactive while its count of live leases is below the configured reservation (default one), then prefers batch. After three consecutive interactive leases (configurable), an eligible batch gets the next claim even with a single worker slot. When one class has no claimable work, the other can use every slot. Setting the reserved count to zero uses a shared tenant rotation across both classes. Use the same limits on every API replica and worker. Roll the additive schema out before replacing old workers. All claimers must use the new scheduler before the dispatch guarantees cover the entire fleet. A database trigger captures first dispatch and execution from the durable events emitted by older workers throughout the rollout. Slow or external model calls already executing run through their normal deadline. Capacity is allocated on the next available lease.

SQLite claims use a short immediate transaction. PostgreSQL claims lock a dedicated scheduler row, skip externally locked runs and lock the chosen run before updating its steps. The scheduler cursor, tenant turn, lease, first dispatch/first execution timestamps and audit events commit together. Only successful leases charge turns. Expired leases, dependency waits, approvals, cancellation, deadlines and retry budgets retain their existing behavior. There is no background broker and no tenant-supplied queue order.

A run exposes its effective queue class, submission time, first dispatch time (including a transition to awaiting approval) and first execution time. Legacy first timestamps are recovered from the earliest stored approval and execution events where available. Queued cancellations remain distinguishable from executions. Every read still checks tenant and workflow authorization.

Acceptance covers both database engines, duplicate submissions at capacity, concurrent admissions and claims, late arrivals behind a batch burst, two continuously eligible tenants, class borrowing, batch progress under sustained interactive traffic, and migrations with existing runs. Mixed-load results must report per-tenant and per-class wait, completion and cancellation separately. A local measurement is scoped to its worker, data and provider configuration.

## Direct PostgreSQL dispatch cost

The fixed comparison ran synthetic arithmetic workflows for one tenant. Each measured fetch reads a workflow and its steps. Each execution sample claims and completes one step. Each revision ran 80 samples per operation across three repetitions at concurrency 1, 4 and 8. The median of the three repetition measurements is shown below. All 2,880 operations passed the result checks. The load generator used the existing PostgreSQL benchmark and a process-local pool of four connections. HTTP submission, tenant competition, model execution and approval waits are outside this measurement. [Complete timings, repetitions and source fingerprints](../reports/postgres-queue-scheduler-20261205.json)

| Concurrent clients | Operation | Previous p95 (ms) | Fair scheduler p95 (ms) | Previous operations/s | Fair scheduler operations/s |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | Fetch | 1.18 | 1.48 | 1287.47 | 1395.54 |
| 1 | Claim and complete | 6.21 | 9.57 | 272.48 | 198.94 |
| 4 | Fetch | 8.19 | 8.33 | 754.26 | 745.64 |
| 4 | Claim and complete | 26.51 | 26.81 | 216.62 | 210.74 |
| 8 | Fetch | 16.94 | 16.79 | 701.93 | 674.35 |
| 8 | Claim and complete | 48.93 | 62.72 | 217.09 | 173.52 |

At concurrency eight, this host completed 173.52 claim-and-complete operations per second with the fair scheduler, down from 217.09. Durable turn selection serializes a short part of each claim and the scheduler maintains tenant cursors and first-dispatch evidence. These measurements cover their combined cost and do not attribute the change to one SQL statement. At concurrency eight, claim-and-complete p95 increased from 48.93 ms to 62.72 ms. The scheduling policy directs future dispatch opportunities when independent jobs compete. Admission only reserves room for a nonterminal workflow, and a running tool keeps its lease until it finishes or the existing timeout, cancellation or recovery rules take effect.

The [measured release candidate](https://github.com/MasterLKH180cm/agentic-system/commit/434f3b3444637e699ef801d97f7e98e916efa53c) includes shared tenant rotation and rolling-upgrade handling. An [earlier developmental comparison](../reports/queue-20261205/candidate-5628d22/postgres-direct.json) retains its own source fingerprint and samples.

To reproduce the comparison, prepare clean checkouts of the two measured revisions. Set `AGENT_TEST_POSTGRES_URL` to a disposable PostgreSQL database where the test account can create schemas.

```bash
python scripts/benchmark_postgres.py --baseline-root /path/to/d2737838 \
  --source-root /path/to/434f3b34 --samples 80 --repetitions 3 --concurrency 1 4 8 \
  --report /tmp/postgres-queue-comparison.json
```
