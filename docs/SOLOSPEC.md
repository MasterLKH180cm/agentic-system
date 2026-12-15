# SoloSpec synthesis deployment

## Contract

Opt in per deployment. Use NVIDIA's two-pass Qwen3.8-27B NVFP4 target,
matched adapter and LiteTree head in patched SGLang. Only the inference
server drafts and verifies tokens. Agents request bounded, non-thinking,
greedy chat completions for synthesis. Existing strict JSON, evidence,
cancellation and budget checks still apply. No constrained generation,
tool picking, credential inheritance, automatic fallback or change to
offline defaults. Reject incompatible options before reading keys.

Acceptance requires a successful cited workflow, rejected malformed
outputs and observed LiteTree rounds on the GPU before rollout. Compare
the same target with and without speculative decoding.

## Start the inference server

Use a dedicated Linux arm64 GB200 host with Docker and NVIDIA Container
Toolkit. Follow the [pinned upstream recipe](https://github.com/NVlabs/SoloSpec/tree/aa145d6dd803230bbb76cb178a88358a56f60d4c/serving/sglang_qwen38).
The script exports that exact revision into a temporary directory, adds
the served name and container listen address, publishes only on host
loopback, and keeps downloads, patched runtime and trace in a Docker volume.
Use a trusted host and isolated Docker network. The server has no API key.
First run downloads large weights and compiles kernels.

```bash
git clone https://github.com/NVlabs/SoloSpec.git ../SoloSpec
bash scripts/serve_solospec.sh ../SoloSpec
```

From a second terminal on the same host, check an idle server before
starting any workers. Confirm the learned head actually produced rounds.
A successful chat response alone cannot prove speculative execution.

```bash
docker exec solospec-qwen38 python3 check_litetree.py --stats /state/run/stats.jsonl
docker exec solospec-qwen38 python3 check_request_controls.py --qwen-two-pass
export AGENT_MODEL_PROVIDER=offline
export AGENT_MODEL_ROUTES_JSON="$(cat examples/solospec.routes.json)"
AGENT_ENV=test uv run python -m scripts.check_solospec
```

## Route and roll back

Apply those exports to both API and worker on the host. Explicit routes
activate routed mode even with the default offline provider. The example
uses deterministic planning for math or retrieval followed by synthesis.
To keep an existing model planner, combine its route (purposes planning
and evaluation only) with the example in one array. Keep exactly one
synthesis route for measurements. For containerized or remote clients use
a private authenticated HTTPS proxy, set base_url, auth_mode to required
and api_key_env to a dedicated key name. Never publish port 30000 publicly.

The check validates one warmup and ten sequential requests. It reports
client latency including prompt processing and HTTP. For an AR baseline
serve the same NVFP4 target without SoloSpec, with the same chat template
and hardware. Override model, name and base_url in a copy of the route
to match that server and repeat the check. Compare median milliseconds
(AR divided by SoloSpec). Keep the same preset for identical request
options. Check full workflow p95, error rate and citation validity under
representative load separately. The research launcher runs one request
at a time. Extra workers can increase queue latency.

Drain active work, restore the previous route configuration on both
processes and restart them to roll back. Stop the server with
`docker stop solospec-qwen38`. The named volume persists across restarts.
