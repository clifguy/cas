"""Compare paired retrieval scores and apply the approved adoption rule."""

from random import Random
from statistics import fmean, quantiles


def measure(score: dict, metric: str) -> float:
    if metric == "rr":
        return score["rr"]
    if not metric.startswith("success@"):
        raise ValueError("Unknown metric")
    return score["success"][metric.removeprefix("success@")]


def choose(candidates: dict, scores: dict, metric: str) -> dict:
    """Iterate in approval order, replacing a winner only for a strict gain."""
    choice = {}
    stats = {}
    for name, kind in candidates.items():
        rows = scores[name]
        value = fmean(measure(row, metric) for row in rows)
        stats[name] = {"count": len(rows), "mean": value}
        if kind not in choice or value > stats[choice[kind]]["mean"]:
            choice[kind] = name
    return {"choice": choice, "candidates": stats}


def compare(control: dict, treated: dict) -> dict:
    """Resample the paired differences, using linear sample percentiles."""
    if control.keys() != treated.keys():
        raise ValueError("Query ids must match")
    n = len(control)
    if not n:
        return {"count": 0, "unavailable": "no_queries"}
    differences = {key: treated[key] - value for key, value in control.items()}
    values = list(differences.values())
    samples, seed = 10000, 0
    rng = Random(seed)  # noqa: S311 - reproducible statistical sampling
    means = [fmean(rng.choices(values, k=n)) for _ in range(samples)]
    bounds = quantiles(means, n=40, method="inclusive")
    return {
        "count": n,
        "control": fmean(control.values()),
        "treated": fmean(treated.values()),
        "difference": fmean(values),
        "low": bounds[0],
        "high": bounds[-1],
        "interval": {"samples": samples, "seed": seed, "percentiles": [2.5, 97.5]},
        "gains": [k for k, v in differences.items() if v > 0],
        "losses": [k for k, v in differences.items() if v < 0],
        "ties": [k for k, v in differences.items() if v == 0],
    }


def decide(
    primary: dict, others: list[dict], coverage_change: float, margin: float, minimum: int
) -> dict:
    """Apply the rules in precedence order, naming every decisive condition."""
    if "unavailable" in primary:
        return {"decision": "unavailable", "conditions": [primary["unavailable"]]}
    if primary["count"] < minimum:
        return {"decision": "further_study", "conditions": ["too_few_queries"]}
    sufficient = [row for row in others if row["count"] >= minimum]
    retain = []
    if primary["high"] < margin:
        retain.append("below_margin")
    if any(row["high"] < -margin for row in sufficient):
        retain.append("other_type_lost")
    if retain:
        return {"decision": "retain", "conditions": retain}

    concerns = []
    if primary["low"] <= 0:
        concerns.append("uncertain_gain")
    if len(sufficient) != len(others):
        concerns.append("other_type_too_small")
    if any(row["low"] < -margin for row in sufficient):
        concerns.append("other_type_uncertain")
    if coverage_change < -margin:
        concerns.append("coverage_loss")
    if concerns:
        return {"decision": "further_study", "conditions": concerns}
    return {"decision": "adopt", "conditions": ["gain", "other_types_safe", "coverage_safe"]}
