"""Hand-calculated tuning, interval and policy examples."""

from itertools import product

import pytest

from scripts.private_evaluation.analysis import choose, compare, decide, measure
from scripts.retrieval_evaluation.experiment import Query, score


def test_measures_at_the_cutoff():
    q = Query("x", "rain", "weather", ["hit"])
    for ids, rr, hit in [(["a", "hit"], 0.5, 1), (["a", "b", "hit"], 1 / 3, 0), ([], 0, 0)]:
        sample = score(ids, q, [1, 2])
        assert measure(sample, "success@2") == hit
        assert measure(sample, "rr") == rr
        assert measure(sample, "success@1") == 0
        with pytest.raises(ValueError):
            measure(sample, "other")


def test_choice_per_kind():
    candidates = {
        "short": "smaller",
        "wide": "smaller",
        "z": "combined",
        "a": "combined",
        "more": "production",
    }
    first = {"rr": 1, "success": {"3": 1}}
    third = {"rr": 1 / 3, "success": {"3": 1}}
    miss = {"rr": 0, "success": {"3": 0}}
    scores = {
        "short": [first, miss],
        "wide": [third, third],
        "z": [miss, first],
        "a": [first, miss],
        "more": [miss, miss],
    }
    rr = choose(candidates, scores, "rr")
    assert rr["choice"] == {"smaller": "short", "combined": "z", "production": "more"}
    assert rr["candidates"] == {
        k: {"mean": v, "count": 2}
        for k, v in zip(candidates, [0.5, 1 / 3, 0.5, 0.5, 0], strict=True)
    }
    top = choose(candidates, scores, "success@3")
    assert top["choice"] == {"smaller": "wide", "combined": "z", "production": "more"}
    assert top["candidates"]["wide"] == {"count": 2, "mean": 1}


def test_interval_of_equal_differences():
    result = compare({"x": 0, "y": 0.5}, {"x": 0.5, "y": 1})
    assert result["difference"] == result["low"] == result["high"] == 0.5
    assert (result["count"], result["control"], result["treated"]) == (2, 0.25, 0.75)


def test_interval_against_enumeration():
    exact = sorted(sum(row) / 3 for row in product([0, 0.5, 1], repeat=3))
    assert len(exact) == 27 and exact.count(0) == exact.count(1) == 1
    assert 0.025 < 1 / 27 < 0.05
    result = compare({"a": 0, "b": 0, "c": 0}, {"a": 0, "b": 0.5, "c": 1})
    assert (result["low"], result["difference"], result["high"]) == (exact[0], 0.5, exact[-1])
    assert result["interval"] == dict(samples=10000, seed=0, percentiles=[2.5, 97.5])


def test_gains_losses_and_ties_are_listed():
    result = compare({"gain": 0, "loss": 1, "tie": 0.5}, {"gain": 1, "loss": 0, "tie": 0.5})
    assert (result["gains"], result["losses"], result["ties"]) == (["gain"], ["loss"], ["tie"])
    assert result["difference"] == 0


def test_pairing_is_by_query():
    result = compare({"x": 1, "y": 0}, {"y": 0, "x": 1})
    assert result["low"] == result["high"] == 0 and result["ties"] == ["x", "y"]
    with pytest.raises(ValueError):
        compare({"x": 1}, {"y": 1})


def test_each_decision():
    def pair(low, high, count=2):
        return dict(count=count, low=low, high=high)

    gain = pair(0.01, 0.1)
    safe = pair(-0.1, 0)

    def check(primary, others, coverage, expected, *conditions):
        decision = decide(primary, others, coverage, 0.1, 2)
        assert decision == {"decision": expected, "conditions": list(conditions)}

    check(gain, [safe], -0.1, "adopt", "gain", "other_types_safe", "coverage_safe")
    check(gain, [], 0, "adopt", "gain", "other_types_safe", "coverage_safe")
    check(gain, [safe], -0.101, "further_study", "coverage_loss")
    check(pair(0, 0.1), [safe], 0, "further_study", "uncertain_gain")
    check(pair(-0.01, 0.1), [], 0, "further_study", "uncertain_gain")
    check(pair(0.01, 0.099), [], 0, "retain", "below_margin")
    check(pair(0.01, 0.099, 1), [], 0, "further_study", "too_few_queries")
    check(pair(0.01, 0.1, 1), [], 0, "further_study", "too_few_queries")
    check(gain, [safe, pair(-0.2, -0.101)], 0, "retain", "other_type_lost")
    check(gain, [pair(-0.1, -0.1)], 0, "adopt", "gain", "other_types_safe", "coverage_safe")
    check(gain, [pair(-0.2, -0.1)], 0, "further_study", "other_type_uncertain")
    check(gain, [pair(-0.101, 0), safe], 0, "further_study", "other_type_uncertain")
    check(gain, [pair(-0.2, -0.101, 1)], 0, "further_study", "other_type_too_small")
    check(gain, [pair(0, 1, 1)], 0, "further_study", "other_type_too_small")
    check(
        gain,
        [{"unavailable": "no_queries", "count": 0}],
        0,
        "further_study",
        "other_type_too_small",
    )
    check(pair(0, 0.09), [pair(-0.4, -0.3)], 0, "retain", "below_margin", "other_type_lost")

    enough = pair(0.01, 0.05, 3)
    other = pair(-0.05, 0, 3)
    assert decide(enough, [other], -0.05, 0.05, 3)["decision"] == "adopt"
    assert decide(enough, [other], -0.06, 0.05, 3)["conditions"] == ["coverage_loss"]
    assert decide(enough, [pair(-0.06, 0, 3)], 0, 0.05, 3)["conditions"] == ["other_type_uncertain"]
    assert decide(enough, [pair(-0.08, -0.06, 3)], 0, 0.05, 3)["decision"] == "retain"
    assert decide(enough, [pair(0, 0)], 0, 0.05, 3)["conditions"] == ["other_type_too_small"]
    assert decide(gain, [], 0, 0.05, 3)["conditions"] == ["too_few_queries"]


def test_unavailable_is_not_negative():
    result = compare({}, {})
    assert result["unavailable"] == "no_queries" and result["count"] == 0
    assert decide(result, [], 0, 0.1, 2) == {
        "decision": "unavailable",
        "conditions": ["no_queries"],
    }


def test_fractional_ranks_preserve_ties_and_margin():
    def sample(rank):
        return score(["x"] * (rank - 1) + ["hit"], Query("x", "rain", "weather", ["hit"]), [1])

    result = choose(
        {"a": "combined", "b": "combined"},
        {"a": list(map(sample, [1, 3, 3])), "b": list(map(sample, [1, 2, 6]))},
        "rr",
    )
    assert result["candidates"]["a"]["count"] == result["candidates"]["b"]["count"] == 3
    assert result["choice"]["combined"] == "a"
    assert result["candidates"]["a"]["mean"] == result["candidates"]["b"]["mean"] == 5 / 9
    # Both average 7/24, but their floating-point sums differ in the last place.
    ranks = {"a": [3, 4], "b": [2, 12]}
    for order in (["a", "b"], ["b", "a"]):
        result = choose(
            dict.fromkeys(order, "combined"), {k: list(map(sample, ranks[k])) for k in order}, "rr"
        )
        assert result["choice"]["combined"] == order[0]
    for start, end, margin in [(1 / 5, 1 / 4, 0.05), (0, 1 / 9, 1 / 9)]:
        pair = compare(dict(x=start, y=start), dict(x=end, y=end))
        assert pair["difference"] == pair["low"] == pair["high"] == margin
        assert decide(pair, [], 0, margin, 2)["decision"] == "adopt"


def test_sampling_is_independent_of_mapping_order():
    before = {str(i): int(i < 2) for i in range(12)}
    after = {str(i): int(2 <= i < 10) for i in range(12)}
    for control in (before, dict(reversed(before.items()))):
        pair = compare(control, after)
        assert (pair["low"], pair["high"]) == (0, 11 / 12)


def test_interpolation_inside_the_lower_tail():
    # Of 10000 seeded draws, ordered means 250 and 251 are 23/135 and 43/252.
    # The 2.5th percentile lies 39/40 of the way between them.
    pair = compare(dict.fromkeys(range(1, 10), 0), {i: 1 / i for i in range(1, 10)})
    assert pair["low"] == 25799 / 151200

    assert pair["high"] == 55 / 108
    mirror = compare({i: 1 / i for i in range(1, 10)}, dict.fromkeys(range(1, 10), 0))
    assert mirror["high"] == -25799 / 151200
