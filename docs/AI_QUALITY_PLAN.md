# AI quality and tracing delivery plan

Baseline: RAGs 6bbf2eb and agentic-system a079d94. Keep separate releases, the
existing workflow engine, evidence gate, authorization and offline defaults.
No optional judge, hosted backend or model download is enabled at startup.

## 1. Distributed tracing

Persist only version-00 trace context on an accepted workflow. Preserve the
original parent across retries, duplicates and restarts. Propagate it from
the worker to authenticated RAG queries. Never propagate baggage or secrets.
Only trust upstream IDs on explicitly configured RAG deployments. Missing,
ambiguous and invalid context must not break requests. Unsampled parents
must not cause sampled children. Keep metrics independent of trace sampling.
Prove the parent chain using real API, worker, RAG and OTLP HTTP processes.
Route traces through a collector to Phoenix or LangSmith without changing the
application backend. Verify IDs, redaction and failure isolation.

## 2. Offline quality and ingestion

RAGs owns optional Docling conversion and Ragas scoring. Agentic owns
AgentEvals trajectory comparison and an offline DSPy/GEPA experiment.
Keep dependency sets outside service environments. Require explicit inputs,
bounded workloads and separate development and holdout data. Never promote
an optimized prompt automatically. Evaluation cannot grant authority or
replace the existing deterministic tests. Use synthetic examples and measure
the actual optional-library paths separately from offline core tests.

## 3. Release checks and follow-up

Run lint, core tests, a two-service smoke test, optional integration checks
and documentation checks. Record which paths require external resources.
Release the receiver before enabling the sender. Disable new integrations to
roll back without deleting workflow data.

Future work, in order: reviewed prompt registry, checkpoint forks with
side-effect isolation, bounded dynamic subgraphs, optional LangGraph adapter,
then extract shared contracts once both releases have stabilized. Require a
measured benefit before introducing another scheduler or a shared runtime.
