#!/usr/bin/env bash
# NVIDIA's two-pass arm64 GB200 recipe with a private host port and stable alias.
set -euo pipefail
revision=aa145d6dd803230bbb76cb178a88358a56f60d4c
image=lmsysorg/sglang@sha256:ee63304703432429d55cf2e4579b70c5a334ed4cc49194fb5290c077fcbbd4a0
src=${1:?Pass the path to a local NVlabs/SoloSpec git clone}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
git -C "$src" archive "$revision" | tar -x -C "$work"
launcher="$work/serving/sglang_qwen38/_launch_server.sh"
grep -Fxq 'extra=()' "$launcher"
sed -i 's/^extra=()$/extra=(--host 0.0.0.0 --served-model-name qwen38-nvfp4-solospec-v1)/' "$launcher"
bash -n "$launcher"
docker run --rm --name solospec-qwen38 --platform linux/arm64 --gpus device=0 \
  --shm-size=16g -p 127.0.0.1:30000:30000 \
  --mount "type=bind,source=$work,target=/work,readonly" \
  --mount type=volume,source=agentic-solospec-qwen38,target=/state \
  -e HF_HOME=/state/huggingface --workdir /work/serving/sglang_qwen38 "$image" \
  bash -ec 'bash setup.sh /state/runtime && exec python3 launch.py --runtime /state/runtime --output /state/run'
