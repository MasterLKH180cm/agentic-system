# Complete regression and measured optimization — 2026-12-02

Status: specified before implementation.
Baseline: `6c16d8968e33b1e9e7cfbf13a706929959beb147`.
Companion baseline: RAGs `5f90a7f80f6bc10065aa0c262a6eb95f1bdd23d8`.

## Goal and scope

Run the complete supported test layers, correct reproducible defects, and
optimize demonstrated hot paths without changing durable at-least-once
execution, lease fencing, tenant isolation, independent approvals, bounded
retries, or immediate MCP revocation. Configuration/API contracts and evidence
trust remain unchanged. Use synthetic fixtures and local services, retaining
actual PostgreSQL, storage, browser, model-runtime and deployment gates in CI.

## O-AG-01: bounded reuse of MCP schema validation

A read-only profile of a synthetic 64-tool catalog plus 16 argument validations
observed 144 calls to `Draft202012Validator.check_schema`, consuming most of that
profile's CPU time. This is attribution evidence, not an end-to-end latency claim.

- Reuse validation of identical, bounded canonical schemas with at most 128
  process-local entries. Keys include the complete schema; equivalent inputs
  must not bypass schema dialect, reference, size, depth or node restrictions.
- Cache only immutable schema validation state or privately owned copies. Input
  mutation and mutation of a returned catalog must not poison future validation.
- Do not cache tenant permissions, subjects, credentials, connections, remote
  catalogs, grant decisions or result payloads. Revalidate current database
  state and revisions before dispatch and after response, and recheck the live
  remote schema on every invocation.
- Continue validating every argument and result. Invalid/changed schemas must
  be rejected; eviction and concurrent requests must remain bounded and safe.
- Deduplicate target-fingerprint computation only within an individual snapshot
  if measurement supports it; never retain authorization snapshots across calls.
- Add correctness/security regressions and a reproducible cold/warm benchmark
  with identical baseline/current workloads, exact source identities and limits.
  Measure timing without competing pytest jobs. Report schema CPU separately
  from real MCP transport and workflow latency; no permission cache or long-lived
  transport pool is authorized by this optimization.

## O-AG-02: independent correctness and resilience review

The independent review reproduced a reference-parsing mismatch: percent-encoded
fragments were interpreted differently by the local safety walk and the JSON
Schema resolver. A controlled local fixture demonstrated that this could bypass
the supported-schema boundary. Before optimization, close this path by requiring
canonical local JSON pointers (preserving valid `~0`/`~1` escapes) and rejecting
ambiguous percent encoding and malformed escapes. Runtime validation must use an
explicit registry that cannot retrieve external resources, even if a future
prevalidation defect is introduced. Convert reference-resolution and invalid
UTF-8 failures into the fixed MCP contract-error boundary. JSON canonicalization
must not silently turn unsupported Python values into an accepted schema.

Regression tests must be entirely in-memory: fail/spy on resource loading and
assert that reference aliases cannot introduce unsupported validation keywords,
cycles or external references. Cover both input and output schemas, valid local
definitions, warmed-cache mutation, and the independent runtime registry guard.
No remote service is required to verify this denial contract.

Review MCP authorization, schema trust, concurrent updates, transport teardown,
response handling and browser ownership with concrete reproductions. Preserve
terminal-error semantics, fail-closed stale snapshots and credential separation.
Record any additional defect and its acceptance contract here before changing
production behavior. Do not perform unrelated framework or UI rewrites.

## O-AG-03: acceptance and evidence

- Run disjoint unit and non-external integration selections with strict
  inventory/JUnit evidence and zero selected skips/xfails.
- Include the complete production package; keep the existing 85% line and 75%
  branch floors without exclusions or suppression changes.
- Retain real HTTP/API/worker/MCP, PostgreSQL/Redis/S3, cancellation/retry/restart,
  independent approvals, Chromium, Compose, LiteLLM and actual upstream/model
  runtime gates. Test both old workflow behavior and managed MCP paths.
- Pin every companion checkout to the exact RAGs revision being validated.
- Run required lint, locked-dependency and documentation/source checks. Publish
  a dated review, exact final test counts and separate bounded benchmark results.
- Request review using only `@codex review`; resolve actionable findings, verify
  the final PR head and all required CI, then merge the tested source.


## O-AG-04: browser response-wait cleanup follow-up

The exact-head CI for PR 17 passed all 26 workflow/MCP browser checks but emitted
four unhandled `Response.finished()` task exceptions while closing the browser.
Inspection of the locked Playwright implementation shows that each call leaves
its losing target-closed watcher pending after the response finishes; that
watcher raises when the page/context closes. The four application-test call
sites await delayed finite JSON replies, not streaming bodies.

- Replace only those four waits with the public `Response.body()` completion
  API, which awaits the same complete finite reply without creating the
  `Response.finished()` target-closed watcher.
- Keep all real transport delays, stale-response/identity assertions, view
  flushing, request ownership and browser/service cleanup assertions unchanged.
- Do not suppress asyncio diagnostics, patch Playwright internals, or change
  production code or dependency versions.
- Run actual Chromium workflow and MCP management gates with all 26 checks,
  inspect their complete logs for the diagnosed task exception, and retain
  the full unchanged CI gate set and exact-head Codex review before merge.
