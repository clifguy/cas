"""Render only saved measurements, approved labels and query identifiers."""

import json


def _label(value):
    return (
        json.dumps(value, ensure_ascii=True)[1:-1]
        .replace("|", "&#124;")
        .replace("<", "&lt;")
        .replace("`", "&#96;")
    )


def _identifier(key):
    # JSON quoting preserves separators and whitespace inside a Markdown code span.
    literal = json.dumps(key, ensure_ascii=True).replace("`", r"\u0060")
    return f"`{literal}`"


def _ids(keys):
    return ", ".join(map(_identifier, keys)) or "none"


def _verdict(row):
    d = row["decision"]
    return f"**{d['decision']}** ({', '.join(d['conditions'])})"


def _table(lines, row):
    lines.extend(
        [
            f"{row['excluded']} excluded, {row['inapplicable']} inapplicable. {_verdict(row)}",
            "",
            "| Type | Measure | Pairs | Control | Treatment | Difference | 95% interval |",
            "|---|---|---:|---:|---:|---:|---|",
        ]
    )
    changes = []
    for kind, measures in row["types"].items():
        for metric, item in measures.items():
            label = f"{_label(kind)} | {metric}"
            if "unavailable" in item:
                lines.append(
                    f"| {label} | {item['count']} | — | — | — | "
                    f"unavailable ({item['unavailable']}) |"
                )
                continue
            lines.append(
                f"| {label} | {item['count']} | {item['control']} | {item['treated']} | "
                f"{item['difference']} | {item['low']} to {item['high']} |"
            )
            changes.append(
                f"- {_label(kind)}, {metric}. Gains {_ids(item['gains'])}. "
                f"Losses {_ids(item['losses'])}."
            )
    lines.extend(["", *changes, ""])


def _diagnostics(lines, data):
    lines.extend(
        [
            "## Index diagnostics",
            "",
            "Lengths show minimum, lower quartile, median, upper quartile and maximum. "
            "Coverage is the share of body characters embedded. Space is in bytes. "
            "Timing covers raw semantic search alone on this local server.",
            "",
        ]
    )
    latency = data["latency"]
    for name, index in data["indexes"].items():
        coverage = index["coverage"]
        cost = index["cost"]
        timing = latency["seconds"][name]
        lines.extend(
            [
                f"### {name}",
                "",
                f"- Character coverage {coverage.get('reason', coverage['share'])}, "
                f"{coverage['none']} documents without coverage.",
                f"- {cost['inputs']} distinct inputs, {cost['tokens']} tokens.",
                f"- Search time in seconds, {timing['count']} calls. "
                f"Median {timing['median']}, 95th percentile {timing['p95']}. "
                f"{timing.get('reason', '')}".rstrip(),
            ]
        )
        for unit, stats in index["lengths"].items():
            values = ", ".join(str(stats[k]) for k in ("minimum", "q1", "median", "q3", "maximum"))
            lines.append(f"- {unit} ({stats['count']}) — {stats.get('reason', values)}")
        for table, space in index["space"].items():
            lines.append(
                f"- {table} rows {space['rows']}, "
                f"large values {space['toast']}, indexes {space['indexes']}."
            )
        lines.append("")
    for item in latency["unavailable"]:
        key = latency["queries"][item["index"]]
        lines.append(f"- Timing unavailable for {_identifier(key)} ({item['reason']}).")
    lines.extend(
        [
            "",
            "### Answer dilution",
            "",
            "Dilution means the quotation would outrank the best non-target rival "
            "but its passage did not.",
            "",
        ]
    )
    if not data["dilution"]:
        lines.append("No eligible held-out answers.")
    for key, arms in data["dilution"].items():
        for name, item in arms.items():
            flag = item["diluted"]
            outcome = (
                f"unavailable ({item['reason']})" if flag is None else ("yes" if flag else "no")
            )
            scores = ", ".join(
                f"{k} {item[k]}" for k in ("quote", "passage", "rival") if item.get(k) is not None
            )
            lines.append(f"- {_identifier(key)}, {name} — {outcome}. {scores}".rstrip())


def render(results):
    frozen = results["frozen"]
    p = frozen["primary"]
    lines = [
        "# Passage comparison",
        "",
        f"Main comparison — {p['mode']}, {_label(p['type'])}, {p['metric']}. "
        f"Approved margin {frozen['margin']}, "
        f"minimum {frozen['minimum_queries']} queries per type.",
        "",
    ]
    for kind, name in frozen["choice"].items():
        main = results["arms"][name][p["mode"]]
        pair = main["types"][p["type"]][p["metric"]]
        lines.append(
            f"- {name} ({kind}) — {_verdict(main)}. "
            f"Difference {pair['difference']}, 95% interval {pair['low']} to {pair['high']}."
        )
    lines.extend(
        [
            "",
            "## Tuning",
            "",
            "Approval order breaks ties within each kind. The highest mean wins.",
            "",
            "| Candidate | Kind | Queries | Mean | Chosen |",
            "|---|---|---:|---:|---|",
        ]
    )
    for name in frozen["order"]:
        value = frozen["candidates"][name]
        kind = results["settings"][name]["kind"]
        selected = "yes" if name == frozen["choice"][kind] else "no"
        lines.append(f"| {name} | {kind} | {value['count']} | {value['mean']} | {selected} |")
    lines.extend(
        [
            "",
            "## Held-out queries",
            "",
            "The control is the rebuilt production index. rr is reciprocal rank. "
            "success@k counts a hit within the first k results. "
            "A below_margin result means even the upper bound falls short of the approved gain.",
            "",
            "Positive differences favor treatment. Only the main mode decides the recommendation. "
            "Other modes show how the same rule would apply.",
            "",
        ]
    )
    for name, modes in results["arms"].items():
        for mode, row in modes.items():
            lines.extend([f"### {name} / {mode}", ""])
            _table(lines, row)
    _diagnostics(lines, results["diagnostics"])
    lines.extend(
        [
            "",
            "## Limits",
            "",
            "Keyword indexing stayed fixed. "
            "Several comparisons increase the chance of a lucky result. "
            "Local server timings do not predict production speed. "
            "Reusing held-out queries is no longer a fresh test.",
        ]
    )
    return "\n".join(lines) + "\n"
