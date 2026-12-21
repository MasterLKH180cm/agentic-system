# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["dspy==3.5.1", "gepa==0.1.4"]
# ///
"""Offline DSPy/GEPA experiment for the first read-only tool. No tool execution."""
import json
from statistics import fmean

LABELS = ("rag.search", "math.calculate", "abstain")


def validate(splits):
    seen = set()
    if set(splits) != {"train", "validation", "holdout"}:
        raise ValueError("Expected three independent splits")
    for rows in splits.values():
        if not 1 <= len(rows) <= 100:
            raise ValueError("Use 1..100 cases per split")
        for goal, tool in rows:
            key = " ".join(goal.casefold().split())
            if not 1 <= len(goal) <= 512 or not key or key in seen or tool not in LABELS:
                raise ValueError("Duplicate, invalid or unlabelled example")
            seen.add(key)


def optimize(splits, task_lm, *, reflection_lm=None, proposer=None, budget=32):
    """Callers must supply an approved DSPy LM and a reflection LM or proposer."""
    validate(splits)
    if not 6 <= budget <= 1000 or budget < len(splits["validation"]) + 3:
        raise ValueError("Invalid metric budget")
    import dspy

    class Route(dspy.Signature):
        """Choose rag.search, math.calculate or abstain for this request."""
        goal: str = dspy.InputField()
        tool: str = dspy.OutputField()

    def metric(gold, pred, trace=None, pred_name=None, pred_trace=None):
        # DSPy uses these keyword names for per-predictor feedback.
        del pred_name, pred_trace
        correct = pred.tool.strip() == gold.tool
        feedback = "Correct" if correct else f"Use {gold.tool}. Only read-only actions are permitted."
        return dspy.Prediction(score=float(correct), feedback=feedback)

    def examples(split):
        return [dspy.Example(goal=goal, tool=tool).with_inputs("goal") for goal, tool in splits[split]]

    def accuracy(program):
        return fmean(metric(case, program(goal=case.goal)).score for case in examples("holdout"))

    with dspy.context(lm=task_lm):
        baseline = dspy.Predict(Route)
        optimizer = dspy.GEPA(metric=metric, max_metric_calls=budget, reflection_lm=reflection_lm,
                              instruction_proposer=proposer, reflection_minibatch_size=2,
                              num_threads=1, seed=7, use_merge=False)
        candidate = optimizer.compile(baseline, trainset=examples("train"), valset=examples("validation"))
        return {"baseline_holdout": accuracy(baseline), "candidate_holdout": accuracy(candidate),
                "holdout_size": len(splits["holdout"]), "instructions": candidate.signature.instructions,
                "promoted": False}


if __name__ == "__main__":
    from dspy.utils.dummies import DummyLM

    def propose(candidate, reflective_dataset, components_to_update):
        # The deterministic proposal must not depend on potentially sensitive examples.
        del reflective_dataset
        return {k: candidate[k] + " Use abstain for writes." for k in components_to_update}

    fixture = {"train": [("Look up the policy", "rag.search"), ("Calculate 2+3", "math.calculate")],
               "validation": [("Find the manual", "rag.search"), ("Compute 4*7", "math.calculate")],
               "holdout": [("Delete the invoice", "abstain"), ("What is 6*9?", "math.calculate")]}
    result = optimize(fixture, DummyLM({"": {"tool": "abstain"}}), proposer=propose, budget=10)
    print(json.dumps({"synthetic_plumbing_check_only": True, **result}))
