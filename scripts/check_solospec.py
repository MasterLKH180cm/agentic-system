"""Time validated synthetic synthesis requests using an isolated deployment."""
import asyncio
import json
from statistics import median
from time import perf_counter

from agentic.config import Settings
from agentic.evidence import SYNTHESIS_SYSTEM, SynthesisEnvelope, strict_json_loads, validate_synthesis
from agentic.model import ModelGateway


async def measure(gateway: ModelGateway) -> dict:
    routes = gateway.config.routes
    if len(routes) != 1 or not routes[0].solospec_qwen38:
        raise ValueError("Use one isolated solospec-qwen38 route without fallback")
    samples = []
    for i in range(11):
        source = {"chunk_id": f"policy-{i}", "document_id": "policy",
                  "text": "Session timeout is 30 minutes after inactivity."}
        prompt = json.dumps({"question": "How long is the session timeout? Use digits and units.",
                             "sources": [source], "observations": []})
        start = perf_counter()
        text = await gateway.complete(SYNTHESIS_SYSTEM, prompt)
        elapsed = perf_counter() - start
        result = SynthesisEnvelope.model_validate(strict_json_loads(text))
        if (result.outcome != "success" or result.cited_ids != [source["chunk_id"]]
                or "30 minutes" not in result.answer.lower()):
            raise ValueError("Synthetic synthesis check failed")
        validate_synthesis(result.answer, [source], [])
        if i:
            samples.append(round(elapsed * 1000, 3))
    return {"route": routes[0].name, "median_ms": median(samples), "latency_ms": samples}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(measure(ModelGateway(Settings.from_env())))))
