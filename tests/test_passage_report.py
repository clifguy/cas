"""Read every figure of a report whose saved values are all different."""

from scripts.private_evaluation.reporting import render

ODD = "a|b<c`d"
KEY = "q|1<`"


def pair(n, **changes):
    return dict(
        count=n,
        control=n + 0.1,
        treated=n + 0.2,
        difference=n + 0.3,
        low=n + 0.4,
        high=n + 0.5,
        gains=[],
        losses=[],
        **changes,
    )


NAMES = ("count", "minimum", "q1", "median", "q3", "maximum")


def index(n, coverage, tokens):
    return dict(
        coverage=coverage,
        cost=dict(inputs=n + 1, tokens=n + 2),
        lengths=dict(
            characters=dict(zip(NAMES, range(n + 3, n + 9), strict=True)),
            tokens=tokens,
        ),
        space=dict(chunks=dict(rows=n + 9, toast=n + 10, indexes=n + 11)),
    )


RESULTS = dict(
    frozen=dict(
        primary=dict(mode="raw-semantic", type=ODD, metric="rr"),
        margin=0.07,
        minimum_queries=6,
        choice=dict(smaller="fine"),
        order=["other", "fine"],
        candidates=dict(fine=dict(count=8, mean=0.75), other=dict(count=9, mean=0.25)),
    ),
    settings=dict(fine=dict(kind="smaller"), other=dict(kind="smaller")),
    arms=dict(
        fine={
            "raw-semantic": dict(
                excluded=4,
                inapplicable=5,
                decision=dict(decision="adopt", conditions=["gain", "coverage_safe"]),
                types={ODD: dict(rr=dict(pair(10), gains=[KEY], losses=["z"]))},
            )
        }
    ),
    diagnostics=dict(
        indexes=dict(
            production=index(
                100, dict(share=0.6, none=2), dict(dict.fromkeys(NAMES), count=0, reason="empty")
            ),
            fine=index(
                200,
                dict(share=None, none=3, reason="no_characters"),
                dict(count=1, minimum=21, q1=22, median=23, q3=24, maximum=25),
            ),
        ),
        latency=dict(
            seconds=dict(
                production=dict(count=5, median=0.01, p95=0.02),
                fine=dict(count=0, median=None, p95=None, reason="filters_not_applicable"),
            ),
            unavailable=[dict(index=1, seconds=None, reason="filters_not_applicable")],
            queries=["first", KEY],
        ),
        dilution={
            KEY: dict(
                production=dict(diluted=True, quote=0.9, passage=0.3, rival=0.5),
                fine=dict(diluted=False, quote=0.8, passage=0.7, rival=0.4),
            ),
            "w": dict(fine=dict(diluted=None, reason="no_rival", quote=0.2, rival=None)),
        },
    ),
)
SAFE = "a&#124;b&lt;c&#96;d"
QUOTED = r'`"q|1<\u0060"`'


def lines(results):
    return [
        line for line in render(results).splitlines() if line.startswith(("|", "-", "Main", "4 "))
    ]


def test_every_figure_is_in_its_own_place():
    assert lines(RESULTS) == [
        f"Main comparison — raw-semantic, {SAFE}, rr. Approved margin 0.07, "
        "minimum 6 queries per type.",
        "- fine (smaller) — **adopt** (gain, coverage_safe). "
        "Difference 10.3, 95% interval 10.4 to 10.5.",
        "| Candidate | Kind | Queries | Mean | Chosen |",
        "|---|---|---:|---:|---|",
        "| other | smaller | 9 | 0.25 | no |",
        "| fine | smaller | 8 | 0.75 | yes |",
        "4 excluded, 5 inapplicable. **adopt** (gain, coverage_safe)",
        "| Type | Measure | Pairs | Control | Treatment | Difference | 95% interval |",
        "|---|---|---:|---:|---:|---:|---|",
        f"| {SAFE} | rr | 10 | 10.1 | 10.2 | 10.3 | 10.4 to 10.5 |",
        f'- {SAFE}, rr. Gains {QUOTED}. Losses `"z"`.',
        "- Character coverage 0.6, 2 documents without coverage.",
        "- 101 distinct inputs, 102 tokens.",
        "- Search time in seconds, 5 calls. Median 0.01, 95th percentile 0.02.",
        "- characters (103) — 104, 105, 106, 107, 108",
        "- tokens (0) — empty",
        "- chunks rows 109, large values 110, indexes 111.",
        "- Character coverage no_characters, 3 documents without coverage.",
        "- 201 distinct inputs, 202 tokens.",
        "- Search time in seconds, 0 calls. Median None, 95th percentile None. "
        "filters_not_applicable",
        "- characters (203) — 204, 205, 206, 207, 208",
        "- tokens (1) — 21, 22, 23, 24, 25",
        "- chunks rows 209, large values 210, indexes 211.",
        f"- Timing unavailable for {QUOTED} (filters_not_applicable).",
        f"- {QUOTED}, production — yes. quote 0.9, passage 0.3, rival 0.5",
        f"- {QUOTED}, fine — no. quote 0.8, passage 0.7, rival 0.4",
        '- `"w"`, fine — unavailable (no_rival). quote 0.2',
    ]


def test_the_report_ends_with_its_limits():
    diagnostics = dict(RESULTS["diagnostics"], dilution={})
    text = render(dict(RESULTS, diagnostics=diagnostics))
    assert "\nNo eligible held-out answers.\n" in text
    assert "No eligible held-out answers." not in render(RESULTS)
    assert text.endswith(
        "## Limits\n\nKeyword indexing stayed fixed. "
        "Several comparisons increase the chance of a lucky result. "
        "Local server timings do not predict production speed. "
        "Reusing held-out queries is no longer a fresh test.\n"
    )
