# Mixed-tenant queue measurements

Two independent Agent workers exercised the normal HTTP APIs, durable workflow state and a real RAG service on one host. The baseline used the original oldest-run-first scheduler. The candidate used one work-conserving interactive reservation and its server-side workload classifier. The timing comparison uses one run per backend and revision. Each offered job had the same class, input, ordering and arrival schedule on both revisions.

## Burst at a known backlog

With two warm worker slots occupied, the fixture queued 18 jobs for two tenants, retried one submission and cancelled a separate queued job. All 18 measured workflows completed on both revisions and both databases. The candidate started both tenants' short jobs and a quiet tenant's long job before the last older noisy batch job started. On the baseline, both ordering checks failed. Both schedulers started a batch while short jobs still waited. Each run contributed eight interactive and ten batch workflows to the two percentiles. Each p95 below measures the elapsed time to first execution from durable submission, including the admission barrier.

| Workflow store | Baseline interactive p95 | Candidate interactive p95 | Baseline batch p95 | Candidate batch p95 |
| --- | ---: | ---: | ---: | ---: |
| SQLite | 544.57 ms | 87.04 ms | 482.26 ms | 610.25 ms |
| PostgreSQL | 767.08 ms | 131.84 ms | 721.72 ms | 686.62 ms |

[SQLite baseline](../reports/queue-20261205/burst-baseline-sqlite.json) · [SQLite candidate](../reports/queue-20261205/burst-candidate-sqlite.json) · [PostgreSQL baseline](../reports/queue-20261205/burst-baseline-postgres.json) · [PostgreSQL candidate](../reports/queue-20261205/burst-candidate-postgres.json)

## Sustained arrivals and controlled overload

The noisy tenant sent 600 requests and the quiet tenant sent 100 over a fixed 12-second schedule. Each tested class included both tenants. Across both tenants each run offered 200 interactive and 500 batch jobs. The fixture capped each tenant at six nonterminal workflows and set the candidate's global cap to eight. The minimum load consisted of a single arithmetic step. Batch jobs performed three dependent searches and checked the original tenant's document on each step. Retrieval used SQLite and loopback HTTP on every run. The table uses nearest-rank p95 for **accepted** jobs. The adjacent counts include every offered request.

| Workflow store and revision | Interactive completed / offered | Batch completed / offered | Queue-full 429 / 700 | Interactive wait p95 | Interactive completion p95 | Batch wait p95 | Batch completion p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite baseline | 135 / 200 | 240 / 500 | 325 | 301.53 ms | 304.16 ms | 278.16 ms | 385.31 ms |
| SQLite candidate | 119 / 200 | 233 / 500 | 348 | 38.77 ms | 43.73 ms | 305.68 ms | 421.18 ms |
| PostgreSQL baseline | 120 / 200 | 182 / 500 | 398 | 444.95 ms | 463.11 ms | 410.74 ms | 552.31 ms |
| PostgreSQL candidate | 111 / 200 | 183 / 500 | 406 | 40.27 ms | 49.62 ms | 486.40 ms | 619.41 ms |

Quiet-tenant completions out of 100 offers were 100 (SQLite baseline), 100 (SQLite candidate), 100 (PostgreSQL baseline), 99 (PostgreSQL candidate). Both tenants completed work during the arrival window. All four tenant/class groups in each final candidate run completed jobs before arrivals stopped. Every accepted key reconciled to one completed workflow and its expected step results. Rejected keys left no workflow rows. After draining, the service accepted a previously rejected key and completed it. The separate preflight filled both worker slots, reached the candidate's global cap, verified a positive retry interval, cancelled pending work and verified that a new submission could use the freed slot. One cancellation was intentional in the preflight. There were no user-initiated cancellations in the measured traffic.

The occupancy sampler saw peaks of 10 (SQLite baseline), 7 (SQLite candidate), 12 (PostgreSQL baseline), 8 (PostgreSQL candidate). These periodic reads can miss the instantaneous peak. For the 700 offered workflows per run, total verified completions changed from 375 to 352 on SQLite and from 302 to 294 on PostgreSQL. The measurements expose the change in which jobs wait for a slot. Each latency percentile covers only the admitted jobs in the corresponding class and row. The sample size, shared host and absence of real model inference limit extrapolation to production capacity or peak user counts.

[SQLite baseline](../reports/queue-20261205/sustained-baseline-sqlite.json) · [SQLite candidate](../reports/queue-20261205/sustained-candidate-sqlite.json) · [PostgreSQL baseline](../reports/queue-20261205/sustained-baseline-postgres.json) · [PostgreSQL candidate](../reports/queue-20261205/sustained-candidate-postgres.json)

## Reproduction and provenance

Use the same interpreter, RAG checkout and workload harness for both revisions. Obtain the baseline Agent checkout at `d273783846374d07d186725eac341d79e5aa60fe` and the RAG checkout at `40c2f8927748eaec5f0d8ae24a0b3826bb7cadfb`. Run both scripts with `--baseline --agent-root /path/to/baseline` to measure the old scheduler. The candidate commands below default to the current Agent checkout. Add `--postgres` to either command and set `AGENT_E2E_POSTGRES_URL` to a disposable PostgreSQL endpoint with schema creation rights to repeat the PostgreSQL profile. Supply a new report filename for each run. The program drops only its own generated benchmark schema. The unmodified RAG service uses its own temporary SQLite database.

```bash
python tests/e2e_queue_load.py --rag-root /path/to/RAGs --report reports/testing/burst-current.json
python tests/e2e_queue_sustained.py --rag-root /path/to/RAGs --report reports/testing/sustained-current.json
```

The raw receipts record source fingerprints for both Python packages, scheduling lag for sustained runs, and p50/p95 by tenant, class and tenant/class pair. The final candidate ran from the [immutable public commit](https://github.com/MasterLKH180cm/agentic-system/commit/434f3b3444637e699ef801d97f7e98e916efa53c) with reserve-zero rotation and mixed-version first-event handling. The four candidate results from the previous revision are preserved in the [earlier measurement directory](../reports/queue-20261205/candidate-5628d22/). An earlier SQLite burst also completed and is preserved below. A concurrent code edit invalidated one preliminary sustained run before its report could be accepted. The final comparisons use matching source fingerprints across both backends. [Registered workload and gates](QUEUE_LOAD_SPEC.md) · [Preliminary burst](../reports/queue-20261205/preliminary-burst-candidate-sqlite.json)
