# Local Qwen decoding

## Contract

Opt in from the operator CLI. Keep the API and worker free of subprocess
control. Pin the same Qwen3-1.7B Q8_0 GGUF for all trials. Detect devices
through the selected llama.cpp runtime and bound threads by CPU affinity.
Use CPU when no supported GPU is visible. Permit a fixed offload layer
count on mixed hosts. Never switch to a different model or cloud service.

At startup compare ordinary greedy decoding to per-request ngram-simple.
Use isolated sequential servers, no cross-request prompt reuse, the same
structured synthesis messages, one excluded warmup per mode and matched
timed requests. Only promote when all cited answers validate, the answers
match, median latency improves by at least 5% and worst latency regresses
by at most 10%. Invalid baseline must stop automatic selection. Candidate
failure retains the validated baseline. Calibration must finish before
serving application traffic. Never benchmark on tenant data.

## Run locally

Use Python 3.11+ with this project installed. Install the trusted
[llama.cpp b12631 release](https://github.com/ggml-org/llama.cpp/releases/tag/b12631)
for the desired hardware. Use a GPU-enabled build for offloading.
Keep the matching libraries next to the executable. Download the
[official Q8_0 weights](https://huggingface.co/Qwen/Qwen3-1.7B-GGUF/tree/90862c4b9d2787eaed51d12237eafdfe7c5f6077)
once. The launcher checks size and SHA-256 before inference.

```bash
curl --fail --location --output Qwen3-1.7B-Q8_0.gguf \
  https://huggingface.co/Qwen/Qwen3-1.7B-GGUF/resolve/90862c4b9d2787eaed51d12237eafdfe7c5f6077/Qwen3-1.7B-Q8_0.gguf
uv run python -m scripts.local_decoding --model Qwen3-1.7B-Q8_0.gguf
```

This runs a calibration once per launch, prints JSON, then replaces the
launcher with llama-server on 127.0.0.1:18080. Keep this port private
on a trusted single-user host. The endpoint is unauthenticated. Wait for
`curl -f http://127.0.0.1:18080/health` to succeed before starting workers.
Set the following in both API and worker environments on the same host.

```bash
export AGENT_MODEL_PROVIDER=offline
export AGENT_MODEL_ROUTES_JSON="$(cat examples/qwen-local.routes.json)"
```

Explicit routes activate the model even with an offline provider default.
This profile uses deterministic planning and sends only synthesis to the
local server with JSON Schema constraints. To use an existing planner,
add its planning-only route to the array. Keep operator authorization, tool validation and
evidence checks enabled. No RAG index, embedding or gateway alias changes.
Restore the old environment and restart both services to roll back.

| Option | Behavior |
| --- | --- |
| `--server PATH` | Operator-installed executable, default llama-server from PATH |
| `--threads N` | Default up to 8 visible CPUs, reduce for a shared host |
| `--gpu-layers auto` | Default. Delegate fitting to llama.cpp if it lists a supported accelerator |
| `--gpu-layers 0` | Force CPU and disable op offload |
| `--gpu-layers 10` | Request ten offloaded layers, requires a detected GPU |
| `--benchmark-only --samples 10` | Ten timed trials per mode then exit, no serving |
| `--strategy none` | Explicit ordinary decoding without calibration |
| `--strategy ngram-simple` | Explicit per-request N-gram without calibration, for controlled comparisons |

Use [SoloSpec](SOLOSPEC.md) separately for the GB200 deployment. It uses
a different model and serving engine. GPU detection never authorizes
an implicit model swap. The local 4,096-token context, single slot and
disabled prompt reuse favor isolated comparisons. Large plans can exceed
this context. Compare your full workflow separately before rollout.
The launcher reports the requested offload policy, not measured GPU usage.

## CPU measurements on 2026-12-15

[Raw timings and counters](../reports/qwen-local-decoding-20261215.json)
come from the pinned GGUF and llama.cpp b12631 on an Intel Xeon Platinum
8573C environment with nine visible logical CPUs and no visible GPU.
Run the benchmark command above with `--benchmark-only --samples 10`
and `--threads 8`, then repeat with `--threads 4`.

| Threads | Ordinary median / max | N-gram median / max | Selected |
| --- | --- | --- | --- |
| 8 | 7.161 / 8.188 s | 7.475 / 9.389 s | Ordinary |
| 4 | 10.618 / 15.230 s | 9.962 / 13.596 s | N-gram |

All 40 measured responses passed the synthetic timeout question and
citation checks. Each mode produced 401 output tokens per thread setting.
Both N-gram runs accepted 60 of 168 draft tokens. The selector compares
decoders within one thread setting. It does not optimize thread count.
These are sequential, ordinary-first measurements of short structured
answers. Client time includes prompt processing and decoding. Host load,
trial order, context and workload can change the outcome. No full-workflow
speedup or SoloSpec throughput is inferred.

An initial unrestricted 1.7B planner chose memory.search alone for a
document question. Workflow completion did not establish answer quality.
The published standalone route uses deterministic retrieval and validated
structured synthesis. A separately configured planner still takes precedence.
