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
