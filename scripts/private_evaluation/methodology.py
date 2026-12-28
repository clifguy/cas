"""Tune on one group, freeze the choice, then judge it on another."""

import json
from datetime import UTC, datetime
from fractions import Fraction

from scripts.retrieval_evaluation.experiment import Mode

from . import analysis, baseline, comparing, diagnostics, reporting
from .custody import digest, encode, write_new
from .refusals import Reason, Refused
from .settings import strict_json


def _metrics(options):
    return ["rr", *(f"success@{k}" for k in options["cutoffs"])]


def _require(valid):
    if not valid:
        raise Refused(Reason.EXPERIMENT_INPUT)


def validate(settings, rows):
    options = settings.parameters
    _require(
        set(options) == {"limit", "cutoffs", "treatments", "primary", "margin", "minimum_queries"}
    )
    primary = options["primary"]
    margin = options["margin"]
    minimum = options["minimum_queries"]
    _require(type(margin) in (int, float) and 0 < margin <= 1)
    _require(type(minimum) is int and minimum >= 2)
    _require(isinstance(primary, dict) and set(primary) == {"type", "mode", "metric"})
    _require(primary["mode"] in [mode.value for mode in Mode])
    stripped = [{k: v for k, v in row.items() if k not in ("split", "answer")} for row in rows]
    approved, treatments = comparing.requests(settings, stripped)
    _require(primary["metric"] in _metrics(options))
    splits = set()
    seen = {}
    for query, row in zip(approved, rows, strict=True):
        split = row.get("split")
        _require(split in ("tuning", "held_out"))
        _require(seen.setdefault(query.text, split) == split)
        if query.type == primary["type"]:
            splits.add(split)
        if "answer" in row:
            answer = row["answer"]
            _require(isinstance(answer, dict) and set(answer) == {"document_id", "text"})
            _require(answer["document_id"] in query.targets)
            _require(isinstance(answer["text"], str) and answer["text"].strip())
    _require(splits == {"tuning", "held_out"})
    return approved, treatments


def _save(path, value):
    write_new(path, encode(value))


def _digests(folder):
    try:
        return {
            name: digest((folder / name).read_bytes()) for name in ("settings.json", "queries.json")
        }
    except OSError as exc:
        raise Refused(Reason.FROZEN_DIFFERS) from exc


def _checked(path, expected, reason=Reason.EVIDENCE_CHANGED):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise Refused(reason) from exc
    if raw != expected:
        raise Refused(reason)
    return raw


def _approved(folder, approval):
    record = strict_json(_checked(folder / "approval.json", approval, Reason.FROZEN_DIFFERS))
    expected = {
        "queries.json": record["queries_sha256"],
        "settings.json": record["settings_sha256"],
    }
    if _digests(folder) != expected:
        raise Refused(Reason.FROZEN_DIFFERS)
    return expected


def _logged(folder, split):
    rows = [json.loads(line) for line in (folder / "queries.jsonl").read_bytes().splitlines()]
    return [row for row in rows if row["evidence"]["split"] == split]


class _Exclusions:
    def __init__(self, log, labels):
        self.log, self.labels = log, labels

    def excluded(self, key, reason, evidence):
        self.log.excluded(key, reason, evidence | self.labels)


async def _group(context, approved, arms, split, now, ids, total, primary):
    requests = []
    for query, row in zip(approved, context.queries, strict=True):
        if row["split"] != split:
            continue
        labels = dict(split=split, type=query.type)
        log = _Exclusions(context.log, labels)
        result = await comparing.ask(
            arms, query, row, context.settings.parameters, now, ids, total, log
        )
        if result is not None:
            context.log.scored(query.id, result | labels)
            filters = baseline.request_filters(query, row, ids, total, log)
            requests.append((query, row.get("answer"), filters))
    rows = _logged(context.log._path.parent, split)
    if not any(
        r["evidence"]["type"] == primary["type"] and _usable(r, primary["mode"]) for r in rows
    ):
        raise Refused(Reason.NOTHING_TO_SCORE)
    return rows, requests


def _usable(row, mode):
    return row["outcome"] == "scored" and all(
        scores[mode] is not None for scores in row["evidence"]["scores"].values()
    )


def _freeze(folder, options, treatments, rows, approval):
    primary = options["primary"]
    mode = primary["mode"]
    candidates = {t.name: t.kind for t in treatments}
    eligible = [
        r["evidence"]["scores"]
        for r in rows
        if r["evidence"]["type"] == primary["type"] and _usable(r, mode)
    ]
    scores = {name: [s[name][mode] for s in eligible] for name in candidates}
    chosen = analysis.choose(candidates, scores, primary["metric"])
    frozen = dict(
        **chosen,
        order=list(candidates),
        primary=primary,
        margin=options["margin"],
        minimum_queries=options["minimum_queries"],
        interval=dict(samples=10000, seed=0, percentiles=[2.5, 97.5]),
        digests=_approved(folder, approval),
    )
    path = folder / "frozen.json"
    expected = encode(frozen)
    _save(path, frozen)
    stored = strict_json(_checked(path, expected, Reason.FROZEN_DIFFERS))
    _approved(folder, approval)
    return stored, expected


def _mode(name, mode, rows, types, metrics, frozen, change):
    usable = [r for r in rows if _usable(r, mode)]
    excluded = sum(r["outcome"] == "excluded" for r in rows)
    tables = {}
    for kind in types:
        group = {r["id"]: r["evidence"]["scores"] for r in usable if r["evidence"]["type"] == kind}

        def values(arm, metric, group=group):
            return {
                key: analysis.measure(scores[arm][mode], metric) for key, scores in group.items()
            }

        tables[kind] = {
            metric: analysis.compare(values("production", metric), values(name, metric))
            for metric in metrics
        }
    p = frozen["primary"]
    primary = tables[p["type"]][p["metric"]]
    others = [t[p["metric"]] for key, t in tables.items() if key != p["type"]]
    # Only adoption requires evidence of adequate body coverage. First ask
    # whether even unchanged coverage would allow adoption on these scores.
    decision = analysis.decide(
        primary,
        others,
        change if change is not None else 0,
        frozen["margin"],
        frozen["minimum_queries"],
    )
    if change is None and decision["decision"] == "adopt":
        decision = dict(decision="unavailable", conditions=["no_characters"])
    return dict(
        types=tables,
        decision=decision,
        excluded=excluded,
        inapplicable=len(rows) - len(usable) - excluded,
    )


async def _describe(arms, provider, requests, limit):
    indexes = {}
    for name, arm in arms.items():
        indexes[name] = dict(
            lengths=await diagnostics.lengths(arm, provider),
            coverage=diagnostics.coverage(arm),
            cost=diagnostics.cost(arm),
            space=await diagnostics.space(arm),
        )
    displacement = arms["production"].service._config.lifecycle.displacement()
    dilution = {}
    timed = []
    ids = []
    for query, answer, filters in requests:
        if answer:
            dilution[query.id] = await diagnostics.dilution(
                arms, provider, query, answer, filters, displacement
            )
        (vector,) = await provider.embed([query.text])
        timed.append((vector, filters))
        ids.append(query.id)
    latency = await diagnostics.latency(arms, timed, limit, displacement)
    latency["queries"] = ids
    return dict(indexes=indexes, dilution=dilution, latency=latency)


def _share(arm):
    docs = arm.account["documents"].values()
    total = sum(d["total"] for d in docs)
    return Fraction(sum(d["embedded"] for d in docs), total) if total else None


async def run(context):
    approved, treatments = validate(context.settings, context.queries)
    folder = context.log._path.parent
    options = context.settings.parameters
    approval = (folder / "approval.json").read_bytes()
    async with comparing.open_arms(context, treatments) as (arms, provider, ids, total):
        arm_record = (folder / "treatments.json").read_bytes()
        now = datetime.now(UTC)
        tuning, _ = await _group(
            context, approved, arms, "tuning", now, ids, total, options["primary"]
        )
        frozen, frozen_record = _freeze(folder, options, treatments, tuning, approval)
        chosen = {
            k: v for k, v in arms.items() if k == "production" or k in frozen["choice"].values()
        }
        rows, requests = await _group(
            context, approved, chosen, "held_out", now, ids, total, frozen["primary"]
        )
        evidence = strict_json(_checked(folder / "treatments.json", arm_record))["arms"]
        settings = {k: v["settings"] for k, v in evidence.items() if k != "production"}
        types = list(dict.fromkeys(q.type for q in approved))
        results = dict(
            frozen=frozen,
            settings=settings,
            arms={},
            diagnostics=await _describe(chosen, provider, requests, options["limit"]),
        )
        control = _share(chosen["production"])
        for name in frozen["choice"].values():
            share = _share(chosen[name])
            change = float(share - control) if share is not None and control is not None else None
            results["arms"][name] = {
                mode.value: _mode(name, mode.value, rows, types, _metrics(options), frozen, change)
                for mode in Mode
            }
        result_record = encode(results)
        _save(folder / "results.json", results)
        saved = strict_json(_checked(folder / "results.json", result_record))
        report = reporting.render(saved).encode()
        write_new(folder / "report.md", report)

    # Check the run copies after closing the arms, before the harness seals them.
    _approved(folder, approval)
    _checked(folder / "frozen.json", frozen_record, Reason.FROZEN_DIFFERS)
    _checked(folder / "treatments.json", arm_record)
    _checked(folder / "results.json", result_record)
    _checked(folder / "report.md", report)
