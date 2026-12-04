# Mixed-tenant queue measurements

Two independent Agent workers exercised the normal HTTP APIs, durable workflow state and a real RAG service on one host. The baseline used the original oldest-run-first scheduler. The candidate used one work-conserving interactive reservation and its server-side workload classifier. The timing comparison uses one run per backend and revision. Each offered job had the same class, input, ordering and arrival schedule on both revisions.

## Burst at a known backlog

With two warm worker slots occupied, the fixture queued 18 jobs for two tenants, retried one submission and cancelled a separate queued job. All 18 measured workflows completed on both revisions and both databases. The candidate started both tenants' short jobs and a quiet tenant's long job before the last older noisy batch job started. On the baseline, both ordering checks failed. Both schedulers started a batch while short jobs still waited. Each p95 below measures the elapsed time to first execution from durable submission, including the admission barrier.

| Workflow store | Baseline interactive p95 | Candidate interactive p95 | Baseline batch p95 | Candidate batch p95 |
| --- | ---: | ---: | ---: | ---: |
| SQLite | 544.57 ms | 102.51 ms | 482.26 ms | 669.09 ms |
| PostgreSQL | 767.08 ms | 203.79 ms | 721.72 ms | 1,101.27 ms |

[SQLite baseline](../reports/queue-20261205/burst-baseline-sqlite.json) · [SQLite candidate](../reports/queue-20261205/burst-candidate-sqlite.json) · [PostgreSQL baseline](../reports/queue-20261205/burst-baseline-postgres.json) · [PostgreSQL candidate](../reports/queue-20261205/burst-candidate-postgres.json)

## Sustained arrivals and controlled overload

The noisy tenant sent 600 requests and the quiet tenant sent 100 over a fixed 12-second schedule. Each tested class included both tenants. The fixture capped each tenant at six nonterminal workflows and set the candidate's global cap to eight. The minimum load consisted of a single arithmetic step. Batch jobs performed three dependent searches and checked the original tenant's document on each step. Retrieval used SQLite and loopback HTTP on every run. The table uses nearest-rank p95 for **accepted** jobs. The adjacent counts include every offered request.

| Workflow store and revision | Completed / offered | Queue-full 429 | Interactive wait p95 | Interactive completion p95 | Batch wait p95 | Batch completion p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite baseline | 375 / 700 | 325 | 301.53 ms | 304.16 ms | 278.16 ms | 385.31 ms |
| SQLite candidate | 349 / 700 | 351 | 33.62 ms | 37.17 ms | 310.34 ms | 431.42 ms |
| PostgreSQL baseline | 302 / 700 | 398 | 444.95 ms | 463.11 ms | 410.74 ms | 552.31 ms |
| PostgreSQL candidate | 308 / 700 | 392 | 35.27 ms | 40.92 ms | 415.68 ms | 592.67 ms |

Each run completed all 100 quiet-tenant offers. Both tenants completed work during the arrival window. Every accepted key reconciled to one completed workflow and its expected step results. Rejected keys left no workflow rows. After draining, the service accepted a previously rejected key and completed it. The separate preflight filled both worker slots, reached the candidate's global cap, verified a positive retry interval, cancelled pending work and verified that a new submission could use the freed slot. One cancellation was intentional in the preflight. There were no user-initiated cancellations in the measured traffic.

The occupancy sampler saw peaks of 10 (SQLite baseline), 12 (PostgreSQL baseline) and 7 (each candidate). These periodic reads can miss the instantaneous peak. Under these settings and this workload, total accepted completions moved in opposite directions on the two backends. Giving eligible short jobs earlier access reduced their tail latency while longer jobs took more time to finish. The sample size, shared host and absence of real model inference limit extrapolation to production capacity or peak user counts.

[SQLite baseline](../reports/queue-20261205/sustained-baseline-sqlite.json) · [SQLite candidate](../reports/queue-20261205/sustained-candidate-sqlite.json) · [PostgreSQL baseline](../reports/queue-20261205/sustained-baseline-postgres.json) · [PostgreSQL candidate](../reports/queue-20261205/sustained-candidate-postgres.json)

## Reproduction and provenance

Use the same interpreter, RAG checkout and workload harness for both revisions. Obtain the baseline Agent checkout at `d273783846374d07d186725eac341d79e5aa60fe` and the RAG checkout at `40c2f8927748eaec5f0d8ae24a0b3826bb7cadfb`. Run both scripts with `--baseline --agent-root /path/to/baseline` to measure the old scheduler. The candidate commands below default to the current Agent checkout. Add `--postgres` to either command and set `AGENT_E2E_POSTGRES_URL` to a disposable PostgreSQL endpoint with schema creation rights to repeat the PostgreSQL profile. Supply a new report filename for each run. The program drops only its own generated benchmark schema. The unmodified RAG service uses its own temporary SQLite database.

```bash
python tests/e2e_queue_load.py --rag-root /path/to/RAGs --report reports/testing/burst-current.json
python tests/e2e_queue_sustained.py --rag-root /path/to/RAGs --report reports/testing/sustained-current.json
```

The raw receipts record source fingerprints for both Python packages, scheduling lag for sustained runs, and p50/p95 by tenant, class and tenant/class pair. Final candidate measurements used an immutable checkout with the idle-cursor cleanup. An earlier SQLite burst also completed and is preserved below. A concurrent code edit invalidated one preliminary sustained run before its report could be accepted. The final comparisons use matching source fingerprints across both backends. [Registered workload and gates](QUEUE_LOAD_SPEC.md) · [Preliminary burst](../reports/queue-20261205/preliminary-burst-candidate-sqlite.json)
