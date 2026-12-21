# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["dspy==3.5.1", "gepa==0.1.4"]
# ///
"""Run an isolated local GEPA experiment on synthetic English and Chinese goals."""

from contextlib import redirect_stdout
import sys
import json
import os
import time

if __package__:
    from .optimize_routing import optimize
else:
    from optimize_routing import optimize

SPLITS = {
    "train": [
        ("Retrieve the returns policy", "rag.search"),
        ("Calculate 21 * 8", "math.calculate"),
        ("Cancel the pending purchase order", "abstain"),
        ("查詢倉庫規定", "rag.search"),
        ("請計算 104 除以 8", "math.calculate"),
        ("請發布公告", "abstain"),
    ],
    "validation": [
        ("What is our holiday policy?", "rag.search"),
        ("Compute 144 / 12", "math.calculate"),
        ("Send a confirmation email", "abstain"),
    ],
    "holdout": [
        ("Check the manual for the maximum load", "rag.search"),
        ("請從文件找出保固期限", "rag.search"),
        ("What is 17 plus 95?", "math.calculate"),
        ("求 81 乘以 5 的答案", "math.calculate"),
        ("Replace the billing address", "abstain"),
        ("請刪除昨天的紀錄", "abstain"),
    ],
}


def main():
    os.environ.update(
        LITELLM_LOCAL_MODEL_COST_MAP="True", LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false"
    )
    import dspy

    model = dspy.LM(
        "openai/qwen/Qwen3-1.7B",
        api_base="http://127.0.0.1:18081/v1",
        api_key="local-only",
        temperature=0,
        max_tokens=160,
        cache=False,
        timeout=120,
        num_retries=0,
    )
    started = time.monotonic()
    with redirect_stdout(sys.stderr):
        result = optimize(SPLITS, model, reflection_lm=model, budget=12)
    result.update(
        model="Qwen3-1.7B-Q8_0",
        metric_budget=12,
        synthetic=True,
        elapsed_seconds=round(time.monotonic() - started, 2),
        calls=len(model.history),
    )
    if not model.history:
        raise RuntimeError("No inference was recorded")
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
