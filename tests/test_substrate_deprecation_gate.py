"""A caller adaptation that withdraws something follows a deprecation (CAS-ADR-008 clause 8).

The change-record gate in ``scripts/substrate_changes.py check`` refuses a
removal, a narrowed input, or a changed default the contract comparison finds,
unless the change's record either follows a deprecation of its target or claims
an exemption. A deprecation counts only when a release after 3.0 published it, at
least 30 days before the check and in an earlier release than the adaptation.
The deprecation's date is the day its release was tagged, or, for a release in the
manifest's closed revision history, the date recorded there.

Every red arm below carries an otherwise valid minor ``caller-adaptation``
record, so the gate cannot pass the test by failing for an unrelated reason,
and each asserts the error that names the arm.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from scripts.substrate_changes import GitError, main, run_check
from tests.helpers.substrate_repo import (
    CATALOG,
    CORE_SPEC,
    MANIFEST,
    REAL_SUBSTRATE,
    SubstrateRepo,
    make_substrate_repo,
)

TODAY = dt.date(2026, 12, 1)
LIMIT = "paths//things/get/parameters/query:limit"
OPERATION = "paths//things/get"

DEPRECATION: dict[str, Any] = {
    "classification": "minor",
    "category": ["caller-adaptation"],
    "summary": "Deprecates the limit parameter of the things listing.",
    "for_callers": "limit is deprecated; use page_size. It may be removed from 2027-01-01.",
    "deprecates": [
        {
            "surface": "sage_core_api",
            "pointer": LIMIT,
            "replacement": "page_size",
            "earliest_adaptation": "2026-11-01",
        }
    ],
}


def _adaptation(**extra: Any) -> dict[str, Any]:
    return {
        "classification": "minor",
        "category": ["caller-adaptation"],
        "summary": "Removes the limit parameter deprecated in 3.1.",
        "for_callers": "limit is gone; use page_size.",
        **extra,
    }


def _follows(release: str = "3.1", pointer: str = LIMIT) -> list[dict[str, str]]:
    return [{"release": release, "surface": "sage_core_api", "pointer": pointer}]


def _waived() -> dict[str, Any]:
    return {**_follows()[0], "notice_waiver": {"reason": "Owner approved earlier withdrawal."}}


@pytest.mark.parametrize("waiver", [{}, {"reason": "  "}, {"reason": "ok", "other": True}])
def test_schema_rejects_invalid_notice_waivers(
    validator: jsonschema.Draft202012Validator, waiver: dict[str, Any]
) -> None:
    record = _adaptation(follows_deprecation=[{**_follows()[0], "notice_waiver": waiver}])
    assert any(
        list(error.path)[:3] == ["follows_deprecation", 0, "notice_waiver"]
        for error in validator.iter_errors(record)
    )


def _announced_repo(tmp_path: Path, age: int, *, paired: bool = False) -> SubstrateRepo:
    target = {**DEPRECATION["deprecates"][0], "earliest_adaptation": "2026-12-15"}
    targets = [target]
    if paired:
        targets.append({**target, "pointer": f"{LIMIT}/schema/default", "value": 10})
    repo = _deprecated_repo(tmp_path, age=age, deprecation={**DEPRECATION, "deprecates": targets})
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    refs = [_waived()]
    if paired:
        refs.extend(_follows(pointer=targets[1]["pointer"]))
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=refs))
    return repo


def test_a_waiver_sets_aside_the_announced_date(tmp_path: Path) -> None:
    assert not _check(_announced_repo(tmp_path, 30)).errors


def test_a_waiver_never_shortens_the_thirty_days(tmp_path: Path) -> None:
    result = _check(_announced_repo(tmp_path, 29))
    assert len(result.errors) == 1
    assert "may ship no sooner than 2026-12-02" in result.errors[0]


def test_a_waiver_covers_only_its_own_entry(tmp_path: Path) -> None:
    result = _check(_announced_repo(tmp_path, 30, paired=True))
    assert len(result.errors) == 1
    assert f"{LIMIT}/schema/default," in result.errors[0]
    assert "may ship no sooner than 2026-12-15" in result.errors[0]


def _mark_limit(spec: dict[str, Any]) -> None:
    spec["paths"]["/things"]["get"]["parameters"][0]["deprecated"] = True


def _remove_limit(spec: dict[str, Any]) -> None:
    spec["paths"]["/things"]["get"]["parameters"] = []


def _publish(
    repo: SubstrateRepo, release: str, date: dt.date, changes: list[dict[str, Any]]
) -> None:
    """Land ``changes`` on ``main`` and tag them as ``release``."""
    for index, change in enumerate(changes):
        repo.add_record(f"released-in-{release.replace('.', '-')}-{index}", **change)
    repo.commit(f"the changes of release {release}")
    repo.tag_release(release, date)


def _publish_in_history(
    repo: SubstrateRepo, release: str, date: dt.date, changes: list[dict[str, Any]]
) -> None:
    """A release from before tags carried the records: its entry lists them instead.

    The tag is dated today, so only the entry's own date can satisfy a window.
    """
    repo.edit_json(
        MANIFEST,
        lambda m: m["revision_history"].insert(
            0, {"release": release, "date": date.isoformat(), "changes": changes}
        ),
    )
    repo.commit(f"release {release}")
    repo.tag_release(release, TODAY)


def _deprecated_repo(
    tmp_path: Path,
    *,
    release: str = "3.1",
    age: int = 30,
    deprecation: dict[str, Any] | None = None,
) -> SubstrateRepo:
    """``limit`` marked deprecated and published ``age`` days before TODAY; branch ``feature``."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    _publish(repo, release, TODAY - dt.timedelta(days=age), [deprecation or DEPRECATION])
    repo.commit(f"release {release} deprecates limit")
    repo.checkout("feature", create=True)
    return repo


def _check(repo: SubstrateRepo) -> Any:
    return run_check(repo.root, base="main", today=TODAY)


def _errors(result: Any) -> str:
    return "\n".join(result.errors)


# ---------------------------------------------------------------------------
# The record schema
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def validator() -> jsonschema.Draft202012Validator:
    schema = json.loads((REAL_SUBSTRATE / "changes" / "change_record.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema)


@pytest.mark.parametrize(
    "record",
    [
        DEPRECATION,
        _adaptation(follows_deprecation=[_waived()]),
        _adaptation(follows_deprecation=_follows()),
        _adaptation(exemption={"kind": "never-served", "reason": "Never implemented."}),
        {
            **DEPRECATION,
            "deprecates": [
                {**DEPRECATION["deprecates"][0], "pointer": f"{LIMIT}/schema/default", "value": 10}
            ],
        },
    ],
    ids=["deprecates", "waiver", "follows", "exemption", "deprecated-default"],
)
def test_schema_accepts_the_deprecation_fields(
    validator: jsonschema.Draft202012Validator, record: dict[str, Any]
) -> None:
    assert list(validator.iter_errors(record)) == []


@pytest.mark.parametrize(
    "record",
    [
        {
            "classification": "patch",
            "summary": "S.",
            "exemption": {"kind": "never-served", "reason": "R."},
        },
        {**DEPRECATION, "category": ["capability"]},
        _adaptation(exemption={"kind": "convenience", "reason": "R."}),
        _adaptation(exemption={"kind": "data-integrity", "reason": "  "}),
        {
            **DEPRECATION,
            "deprecates": [{**DEPRECATION["deprecates"][0], "earliest_adaptation": "soon"}],
        },
        {
            **DEPRECATION,
            "deprecates": [{**DEPRECATION["deprecates"][0], "replacement": ""}],
        },
        _adaptation(follows_deprecation=[{"release": "3.1.0", "surface": "mcp", "pointer": "x"}]),
        _adaptation(follows_deprecation=[{"release": "3.1", "surface": "rest", "pointer": "x"}]),
    ],
    ids=[
        "on-a-patch",
        "without-caller-adaptation",
        "unknown-exemption",
        "blank-reason",
        "undated",
        "no-replacement",
        "release-not-major-minor",
        "unknown-surface",
    ],
)
def test_schema_refuses_malformed_deprecation_fields(
    validator: jsonschema.Draft202012Validator, record: dict[str, Any]
) -> None:
    assert list(validator.iter_errors(record)), "the schema accepted a malformed record"


# ---------------------------------------------------------------------------
# The adaptation arms
# ---------------------------------------------------------------------------


def test_a_removal_after_a_ripe_deprecation_passes(tmp_path: Path) -> None:
    repo = _deprecated_repo(tmp_path, age=30)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))

    result = _check(repo)

    assert result.errors == []
    assert [f.kind for f in result.findings] == ["parameter-removed"]


def test_releasing_a_change_does_not_alter_its_verdict(tmp_path: Path) -> None:
    """A repeated run on a released commit must not find its own record already released."""
    repo = _deprecated_repo(tmp_path, age=30)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))
    commit = repo.commit("limit is withdrawn")

    assert run_check(repo.root, base="main", head=commit, today=TODAY).errors == []
    repo.tag_release("3.2", TODAY)
    assert run_check(repo.root, base="main", head=commit, today=TODAY).errors == []


@pytest.mark.parametrize(("age", "ripe"), [(30, True), (29, False)])
def test_a_deprecation_in_the_closed_history_still_counts(
    tmp_path: Path, age: int, ripe: bool
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    _publish_in_history(repo, "3.1", TODAY - dt.timedelta(days=age), [DEPRECATION])
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))

    errors = _check(repo).errors

    assert errors == [] if ripe else "is not yet ripe" in "\n".join(errors), errors


def test_a_deprecation_belongs_to_the_first_release_that_contains_it(tmp_path: Path) -> None:
    """Its record is in every later tag too, which must not restart the window."""
    repo = _deprecated_repo(tmp_path, age=30)
    repo.checkout("main")
    _publish(repo, "3.2", TODAY, [PATCH])
    repo.checkout("later", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows("3.2")))

    assert "which no release after 3.0 deprecates" in _errors(_check(repo))

    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows("3.1")))

    assert _check(repo).errors == []


def test_a_release_tag_without_a_date_stops_the_check(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.add_record("deprecate-limit", **DEPRECATION)
    repo.commit("deprecate limit")
    repo.git("tag", "v3.1.0")
    repo.checkout("feature", create=True)

    with pytest.raises(GitError, match="not an annotated tag"):
        _check(repo)


def test_a_removal_never_deprecated_fails(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation())

    message = _errors(_check(repo))

    assert "no added record follows a deprecation of it or claims an exemption" in message
    assert f"parameter-removed at sage_core_api:{LIMIT}" in message


def test_a_deprecation_younger_than_30_days_fails(tmp_path: Path) -> None:
    repo = _deprecated_repo(tmp_path, age=29)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))

    message = _errors(_check(repo))

    assert "may ship no sooner than 2026-12-02" in message
    assert LIMIT in message


def test_a_deprecation_in_the_same_unreleased_window_fails(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.add_record("deprecate-limit", **DEPRECATION)
    repo.commit("deprecation lands, not yet released")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))

    message = _errors(_check(repo))

    assert "which no release after 3.0 deprecates" in message


@pytest.mark.parametrize(
    "follows",
    [_follows(release="3.2"), _follows(pointer=OPERATION)],
    ids=["wrong-release", "wrong-pointer"],
)
def test_following_a_deprecation_that_does_not_exist_fails(
    tmp_path: Path, follows: list[dict[str, str]]
) -> None:
    repo = _deprecated_repo(tmp_path, age=60)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=follows))

    message = _errors(_check(repo))

    assert "which no release after 3.0 deprecates" in message


def test_a_deprecated_operation_covers_the_removal_of_its_parameter(tmp_path: Path) -> None:
    deprecation = {
        **DEPRECATION,
        "deprecates": [{**DEPRECATION["deprecates"][0], "pointer": OPERATION}],
    }
    repo = _deprecated_repo(tmp_path, age=45, deprecation=deprecation)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows(pointer=OPERATION)))

    assert _check(repo).errors == []


def test_a_sibling_pointer_is_not_an_ancestor(tmp_path: Path) -> None:
    """``.../query:limit`` must not cover ``.../query:limit_old`` by string prefix."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__("name", "limit_old"),
    )
    _publish(repo, "3.1", TODAY - dt.timedelta(days=60), [DEPRECATION])
    repo.commit("release 3.1 deprecates limit, beside limit_old")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit-old", **_adaptation(follows_deprecation=_follows()))

    message = _errors(_check(repo))

    assert f"parameter-removed at sage_core_api:{LIMIT}_old" in message


@pytest.mark.parametrize("kind", ["security-exposure", "data-integrity", "never-served"])
def test_an_exemption_covers_an_undeprecated_removal(tmp_path: Path, kind: str) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record(
        "remove-limit",
        **_adaptation(exemption={"kind": kind, "reason": "Stated for the reviewer."}),
    )

    assert _check(repo).errors == []


@pytest.mark.parametrize("release", ["3.0", "2.7"])
def test_a_deprecation_at_or_before_3_0_does_not_count(tmp_path: Path, release: str) -> None:
    repo = _deprecated_repo(tmp_path, release=release, age=90)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows(release=release)))

    message = _errors(_check(repo))

    assert "which no release after 3.0 deprecates" in message


def test_the_recorded_earliest_date_holds_when_later_than_the_window(tmp_path: Path) -> None:
    deprecation = {
        **DEPRECATION,
        "deprecates": [{**DEPRECATION["deprecates"][0], "earliest_adaptation": "2026-12-15"}],
    }
    repo = _deprecated_repo(tmp_path, age=40, deprecation=deprecation)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))

    message = _errors(_check(repo))

    assert "may ship no sooner than 2026-12-15" in message


def test_an_adaptation_that_withdraws_nothing_needs_no_deprecation(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["responses"].__setitem__(
            "409", {"description": "Conflict."}
        ),
    )
    repo.add_record("things-may-conflict", **_adaptation())

    result = _check(repo)

    assert [f.kind for f in result.findings] == ["response-added"]
    assert result.errors == []


def test_an_override_to_patch_is_not_also_held_to_deprecation(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record(
        "limit-was-never-honoured",
        classification="patch",
        summary="The spec listed a parameter the server never read.",
        detector_override={"reason": "Declares behaviour the server already had."},
    )

    assert _check(repo).errors == []


# ---------------------------------------------------------------------------
# The contract and the records agree about deprecations
# ---------------------------------------------------------------------------


def test_marking_a_deprecation_needs_a_record_declaring_it(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.add_record("deprecate-limit", **_adaptation())

    message = _errors(_check(repo))

    assert "no added record's deprecates names it" in message
    assert f"deprecation-added at sage_core_api:{LIMIT}" in message


def test_a_deprecation_marked_and_declared_passes(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.add_record("deprecate-limit", **DEPRECATION)

    result = _check(repo)

    assert result.errors == []
    assert result.categories == ["caller-adaptation"]


def test_an_mcp_deprecation_marked_and_declared_passes(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_json(
        CATALOG,
        lambda c: c["surfaces"]["sage"][0].__setitem__("description", "Deprecated: use find."),
    )
    repo.add_record(
        "deprecate-search",
        **{
            **DEPRECATION,
            "deprecates": [
                {
                    "surface": "mcp",
                    "pointer": "sage/search",
                    "replacement": "find",
                    "earliest_adaptation": "2027-01-01",
                }
            ],
        },
    )

    assert _check(repo).errors == []


def test_declaring_a_deprecation_the_contract_does_not_mark_fails(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC, lambda s: s["paths"]["/things"]["get"].__setitem__("summary", "Reworded.")
    )
    repo.add_record("deprecate-limit", **DEPRECATION)

    message = _errors(_check(repo))

    assert "does not mark it deprecated" in message
    assert LIMIT in message


def test_a_deprecated_default_needs_no_contract_mark(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__(
            "description", "Page size. The default of 10 is deprecated."
        ),
    )
    repo.add_record(
        "deprecate-limit-default",
        **{
            **DEPRECATION,
            "deprecates": [
                {**DEPRECATION["deprecates"][0], "pointer": f"{LIMIT}/schema/default", "value": 10}
            ],
        },
    )

    assert _check(repo).errors == []


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def test_the_json_report_and_exit_status_carry_the_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation())

    code = main(["check", "--repo-root", str(repo.root), "--base", "main", "--format", "json"])
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert any("claims an exemption" in error for error in report["errors"])


def _require_kind(spec: dict[str, Any]) -> None:
    thing = spec["components"]["schemas"]["Thing"]
    thing["properties"]["kind"] = {"type": "string", "description": "Kind."}
    thing["required"].append("kind")


def _default_limit(spec: dict[str, Any]) -> None:
    spec["paths"]["/things"]["get"]["parameters"][0]["schema"]["default"] = 20


def _narrow_limit(spec: dict[str, Any]) -> None:
    spec["paths"]["/things"]["get"]["parameters"][0]["schema"]["maximum"] = 50


@pytest.mark.parametrize(
    ("mutate", "kind"),
    [
        (_require_kind, "required-added"),
        (_default_limit, "default-changed"),
        (_narrow_limit, "constraint-tightened"),
    ],
    ids=["new-requirement", "changed-default", "narrowed-input"],
)
def test_a_narrowing_or_changed_default_never_deprecated_fails(
    tmp_path: Path, mutate: Any, kind: str
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, mutate)
    repo.add_record("adapt", **_adaptation())

    result = _check(repo)

    assert kind in [f.kind for f in result.findings]
    assert f"{kind} at sage_core_api:" in _errors(result)


@pytest.mark.parametrize(
    "malformed",
    [
        {"follows_deprecation": "3.1"},
        {"follows_deprecation": ["3.1"]},
        {"deprecates": {"pointer": LIMIT}},
        {"exemption": "never-served"},
    ],
    ids=[
        "follows-a-string",
        "follows-list-of-strings",
        "deprecates-a-mapping",
        "exemption-a-string",
    ],
)
def test_a_malformed_record_is_refused_not_raised_on(
    tmp_path: Path, malformed: dict[str, Any]
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(**malformed))

    message = _errors(_check(repo))

    assert "remove-limit.yaml" in message, "the schema refusal is not reported"
    assert "claims an exemption" in message, "a malformed field was read as coverage"


def _post_things(schema: dict[str, Any]) -> Any:
    def mutate(spec: dict[str, Any]) -> None:
        spec["paths"]["/things"]["post"] = {
            "summary": "Create a thing.",
            "operationId": "create_thing",
            "requestBody": {
                "required": False,
                "content": {"application/json": {"schema": schema}},
            },
            "responses": {"201": {"description": "Created."}},
        }

    return mutate


_UNION = {"oneOf": [{"type": "string"}, {"type": "integer"}]}


@pytest.mark.parametrize(
    ("base", "mutate", "kind"),
    [
        (
            _post_things({"type": "object"}),
            lambda s: s["paths"]["/things"]["post"].pop("requestBody"),
            "request-body-removed",
        ),
        (
            None,
            lambda s: s["paths"]["/things"]["get"]["responses"].pop("200"),
            "response-removed",
        ),
        (
            _post_things(_UNION),
            lambda s: s["paths"]["/things"]["post"]["requestBody"]["content"]["application/json"][
                "schema"
            ]["oneOf"].pop(),
            "branch-removed",
        ),
    ],
    ids=["request-body-removed", "success-response-removed", "request-branch-removed"],
)
def test_every_withdrawal_shape_needs_a_deprecation(
    tmp_path: Path, base: Any, mutate: Any, kind: str
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    if base is not None:
        repo.edit_yaml(CORE_SPEC, base)
        repo.commit("the element exists on main")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, mutate)
    repo.add_record("adapt", **_adaptation())

    result = _check(repo)

    assert kind in [f.kind for f in result.findings]
    assert f"{kind} at sage_core_api:" in _errors(result)


def test_a_declared_earliest_date_that_is_not_a_date_fails(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.add_record(
        "deprecate-limit",
        **{
            **DEPRECATION,
            "deprecates": [{**DEPRECATION["deprecates"][0], "earliest_adaptation": "2026-02-30"}],
        },
    )

    message = _errors(_check(repo))

    assert "'2026-02-30', which is not a date" in message


def test_an_mcp_flag_and_prefix_together_are_one_undeclared_deprecation(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)

    def mark(catalog: dict[str, Any]) -> None:
        query = catalog["surfaces"]["sage"][0]["inputSchema"]["properties"]["query"]
        query["deprecated"] = True
        query["description"] = "Deprecated: use text."

    repo.edit_json(CATALOG, mark)
    repo.add_record("deprecate-query", **_adaptation())

    result = _check(repo)

    undeclared = [e for e in result.errors if "no added record's deprecates names it" in e]
    assert len(undeclared) == 1, result.errors


def _mode_enum(spec: dict[str, Any]) -> None:
    spec["paths"]["/things"]["get"]["parameters"][0]["schema"] = {
        "type": "string",
        "enum": ["keyword", "semantic"],
    }


MODE = "paths//things/get/parameters/query:limit/schema/enum"


@pytest.mark.parametrize(
    ("removed", "passes"),
    [("keyword", True), ("semantic", False)],
    ids=["the-deprecated-value", "another-value"],
)
def test_a_value_deprecation_covers_that_value_only(
    tmp_path: Path, removed: str, passes: bool
) -> None:
    deprecation = {
        **DEPRECATION,
        "deprecates": [{**DEPRECATION["deprecates"][0], "pointer": f"{MODE}/keyword"}],
    }
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mode_enum)
    _publish(repo, "3.1", TODAY - dt.timedelta(days=60), [deprecation])
    repo.commit("release 3.1 deprecates the keyword value")
    repo.checkout("feature", create=True)

    def remove(spec: dict[str, Any]) -> None:
        spec["paths"]["/things"]["get"]["parameters"][0]["schema"]["enum"].remove(removed)

    repo.edit_yaml(CORE_SPEC, remove)
    repo.add_record(
        "remove-value",
        **_adaptation(follows_deprecation=_follows(pointer=f"{MODE}/keyword")),
    )

    result = _check(repo)

    assert [f.pointer for f in result.findings] == [f"{MODE}/{removed}"]
    assert (result.errors == []) is passes, result.errors


def _post_without_body(spec: dict[str, Any]) -> None:
    _post_things({"type": "object"})(spec)
    spec["paths"]["/things"]["post"].pop("requestBody")


def _add_body(required: bool) -> Any:
    def mutate(spec: dict[str, Any]) -> None:
        spec["paths"]["/things"]["post"]["requestBody"] = {
            "required": required,
            "content": {"application/json": {"schema": {"type": "object"}}},
        }

    return mutate


@pytest.mark.parametrize(
    ("required", "category", "held"),
    [(False, "capability", False), (True, "caller-adaptation", True)],
    ids=["optional-body-is-a-capability", "required-body-is-held"],
)
def test_an_added_request_body_is_held_only_when_required(
    tmp_path: Path, required: bool, category: str, held: bool
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _post_without_body)
    repo.commit("a bodiless create exists on main")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _add_body(required))
    repo.add_record("body", **_adaptation(category=["capability", "caller-adaptation"]))

    result = _check(repo)

    assert [(f.kind, f.category) for f in result.findings] == [("request-body-added", category)]
    assert ("request-body-added at sage_core_api:" in _errors(result)) is held, result.errors


def test_a_value_less_enum_deprecation_is_refused(tmp_path: Path) -> None:
    """A bare ``.../enum`` would cover every value's removal, so it must name one."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mode_enum)
    repo.commit("the enum exists on main")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__(
            "description", "Page size. Some values are deprecated."
        ),
    )
    repo.add_record(
        "deprecate-enum",
        **{**DEPRECATION, "deprecates": [{**DEPRECATION["deprecates"][0], "pointer": MODE}]},
    )

    message = _errors(_check(repo))

    assert f"deprecates names sage_core_api:{MODE}, but" in message


def test_a_deprecated_value_needs_no_contract_mark(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mode_enum)
    repo.commit("the enum exists on main")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__(
            "description", "Page size. The keyword value is deprecated."
        ),
    )
    repo.add_record(
        "deprecate-keyword",
        **{
            **DEPRECATION,
            "deprecates": [
                {**DEPRECATION["deprecates"][0], "pointer": f"{MODE}/keyword", "value": "keyword"}
            ],
        },
    )

    assert _check(repo).errors == []


def test_a_deprecated_value_format_needs_no_contract_mark(tmp_path: Path) -> None:
    """A format is a class of values, stated only in its parameter's description."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__(
            "description", "Page size. A timestamp value is deprecated."
        ),
    )
    repo.add_record(
        "deprecate-limit-timestamps",
        **{
            **DEPRECATION,
            "deprecates": [
                {**DEPRECATION["deprecates"][0], "pointer": f"{LIMIT}/schema/format/timestamp"}
            ],
        },
    )

    assert _check(repo).errors == []


def test_a_format_less_deprecation_is_refused(tmp_path: Path) -> None:
    """A bare ``.../format`` names no class of values, so it is held to a mark."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__(
            "description", "Page size. Some values are deprecated."
        ),
    )
    pointer = f"{LIMIT}/schema/format"
    repo.add_record(
        "deprecate-limit-format",
        **{**DEPRECATION, "deprecates": [{**DEPRECATION["deprecates"][0], "pointer": pointer}]},
    )

    message = _errors(_check(repo))

    assert f"deprecates names sage_core_api:{pointer}, but" in message


# ---------------------------------------------------------------------------
# Withdrawing a value format or default
#
# A deprecated value format or default is stated in its parameter's
# description, which the contract comparison does not read, so its withdrawal
# yields no finding. The gate reads the withdrawal from the description: one
# that stated the deprecation and no longer does withdraws the form, and an
# added record must follow each such deprecation by name.
# ---------------------------------------------------------------------------

TIMESTAMP = f"{LIMIT}/schema/format/timestamp"
LIMIT_DEFAULT = f"{LIMIT}/schema/default"
QUERY = "sage/search/inputSchema/properties/query"
QUERY_TIMESTAMP = f"{QUERY}/format/timestamp"
LIMIT_STATED = "Page size. A timestamp value is deprecated and may stop being accepted."
QUERY_STATED = "Query text. A timestamp value is deprecated and may stop being accepted."
PATCH: dict[str, Any] = {"classification": "patch", "summary": "Rewords a description."}


def _describe_limit(text: str) -> Any:
    return lambda s: s["paths"]["/things"]["get"]["parameters"][0].__setitem__("description", text)


def _describe_query(text: str) -> Any:
    return lambda c: c["surfaces"]["sage"][0]["inputSchema"]["properties"]["query"].__setitem__(
        "description", text
    )


def _value_deprecation(*targets: tuple[str, str]) -> dict[str, Any]:
    return {
        **DEPRECATION,
        "summary": "Deprecates the timestamp form.",
        "for_callers": "A timestamp value is deprecated.",
        "deprecates": [
            {
                "surface": surface,
                "pointer": pointer,
                "replacement": "an integer",
                "earliest_adaptation": "2026-11-01",
            }
            for surface, pointer in targets
        ],
    }


def _ref(surface: str, pointer: str, release: str = "3.1") -> dict[str, str]:
    return {"release": release, "surface": surface, "pointer": pointer}


BOTH: tuple[tuple[str, str], ...] = (("sage_core_api", TIMESTAMP), ("mcp", QUERY_TIMESTAMP))


def _value_deprecated_repo(
    tmp_path: Path,
    targets: tuple[tuple[str, str], ...] = BOTH,
    *,
    age: int = 60,
    followed_in: str | None = None,
) -> SubstrateRepo:
    """Both descriptions state the deprecation 3.1 published ``age`` days ago; branch ``feature``.

    ``followed_in`` names a later release whose record already followed every target.
    """
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _describe_limit(LIMIT_STATED))
    repo.edit_json(CATALOG, _describe_query(QUERY_STATED))
    _publish(repo, "3.1", TODAY - dt.timedelta(days=age), [_value_deprecation(*targets)])
    if followed_in is not None:
        _publish(
            repo,
            followed_in,
            TODAY - dt.timedelta(days=10),
            [_adaptation(follows_deprecation=[_ref(s, p) for s, p in targets])],
        )
    repo.commit("release 3.1 deprecates the timestamp forms")
    repo.checkout("feature", create=True)
    return repo


def _withdraw(repo: SubstrateRepo) -> None:
    """Drop the deprecation statement from both descriptions."""
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.edit_json(CATALOG, _describe_query("Query text."))


UNFOLLOWED = "no added record follows it or claims an exemption"


def test_withdrawing_a_value_format_with_no_follows_block_fails(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path, (("sage_core_api", TIMESTAMP),))
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("withdraw-timestamp", **_adaptation())

    result = _check(repo)

    assert result.findings == []
    assert len(result.errors) == 1, result.errors
    assert f"sage_core_api:{TIMESTAMP}" in result.errors[0]
    assert "release 3.1" in result.errors[0]
    assert UNFOLLOWED in result.errors[0]


@pytest.mark.parametrize(
    ("named", "omitted"),
    [(BOTH[0], BOTH[1]), (BOTH[1], BOTH[0])],
    ids=["mcp-entry-omitted", "rest-entry-omitted"],
)
def test_omitting_one_entry_fails_for_that_entry_alone(
    tmp_path: Path, named: tuple[str, str], omitted: tuple[str, str]
) -> None:
    repo = _value_deprecated_repo(tmp_path)
    _withdraw(repo)
    repo.add_record("withdraw-timestamp", **_adaptation(follows_deprecation=[_ref(*named)]))

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"{omitted[0]}:{omitted[1]}" in errors[0]
    assert UNFOLLOWED in errors[0]


def test_withdrawing_a_deprecated_default_without_following_it_fails(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size. Omitting it is deprecated."))
    _publish(
        repo,
        "3.1",
        TODAY - dt.timedelta(days=60),
        [_value_deprecation(("sage_core_api", LIMIT_DEFAULT))],
    )
    repo.commit("release 3.1 deprecates omitting limit")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size. Required in practice."))
    repo.add_record("withdraw-default", **_adaptation())

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{LIMIT_DEFAULT}" in errors[0]
    assert UNFOLLOWED in errors[0]


def test_a_patch_record_does_not_hide_a_value_withdrawal(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path)
    _withdraw(repo)
    repo.add_record("withdraw-timestamp", **PATCH)

    message = _errors(_check(repo))

    assert f"sage_core_api:{TIMESTAMP}" in message
    assert f"mcp:{QUERY_TIMESTAMP}" in message


def test_a_complete_follows_block_passes(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path)
    _withdraw(repo)
    repo.add_record(
        "withdraw-timestamp", **_adaptation(follows_deprecation=[_ref(*t) for t in BOTH])
    )

    assert _check(repo).errors == []


def test_an_exemption_covers_a_value_withdrawal(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path)
    _withdraw(repo)
    repo.add_record(
        "withdraw-timestamp",
        **_adaptation(exemption={"kind": "data-integrity", "reason": "Stated for the reviewer."}),
    )

    assert _check(repo).errors == []


def test_rewording_that_keeps_the_statement_withdraws_nothing(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Rows per page. A timestamp is deprecated."))
    repo.edit_json(CATALOG, _describe_query("Search text. Timestamps: Deprecated."))
    repo.add_record("reword", **PATCH)

    assert _check(repo).errors == []


def test_a_deprecation_an_earlier_release_already_followed_needs_nothing(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path, followed_in="3.2")
    _withdraw(repo)
    repo.add_record("reword", **PATCH)

    assert _check(repo).errors == []


def test_a_named_but_unripe_value_withdrawal_reports_ripeness_only(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path, age=20)
    _withdraw(repo)
    repo.add_record(
        "withdraw-timestamp", **_adaptation(follows_deprecation=[_ref(*t) for t in BOTH])
    )

    message = _errors(_check(repo))

    assert "is not yet ripe" in message
    assert UNFOLLOWED not in message


def test_a_path_level_parameter_statement_is_read(tmp_path: Path) -> None:
    """A parameter declared on the path item is named under each operation's pointer."""

    def hoist(spec: dict[str, Any]) -> None:
        item = spec["paths"]["/things"]
        item["parameters"] = item["get"].pop("parameters")

    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, hoist)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["parameters"][0].__setitem__("description", LIMIT_STATED),
    )
    _publish(
        repo,
        "3.1",
        TODAY - dt.timedelta(days=60),
        [_value_deprecation(("sage_core_api", TIMESTAMP))],
    )
    repo.commit("release 3.1 deprecates the timestamp form of a path-level limit")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["paths"]["/things"]["parameters"][0].__setitem__("description", "Page size."),
    )
    repo.add_record("withdraw-timestamp", **_adaptation())

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{TIMESTAMP}" in errors[0]


@pytest.mark.parametrize(
    ("site", "pointer"),
    [
        ("Thing", "components/schemas/Thing/properties/id/format/timestamp"),
        ("Stamp", "components/schemas/Thing/properties/stamp/format/timestamp"),
    ],
    ids=["component-property", "referenced-schema"],
)
def test_a_component_statement_is_read_through_references(
    tmp_path: Path, site: str, pointer: str
) -> None:
    """The nearest description may be an enclosing schema's, or one a ``$ref`` reaches."""

    def stamp(spec: dict[str, Any]) -> None:
        schemas = spec["components"]["schemas"]
        schemas["Thing"]["properties"]["stamp"] = {"$ref": "#/components/schemas/Stamp"}
        schemas["Stamp"] = {"type": "string", "description": "A stamp."}
        schemas["Thing"]["properties"]["id"].pop("description")

    def describe(text: str) -> Any:
        return lambda s: s["components"]["schemas"][site].__setitem__("description", text)

    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, stamp)
    repo.edit_yaml(CORE_SPEC, describe("A timestamp value is deprecated."))
    _publish(
        repo, "3.1", TODAY - dt.timedelta(days=60), [_value_deprecation(("sage_core_api", pointer))]
    )
    repo.commit("release 3.1 deprecates a component's timestamp form")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, describe("Plain."))
    repo.add_record("withdraw-timestamp", **_adaptation())

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{pointer}" in errors[0]


def _single_deprecation_repo(
    tmp_path: Path,
    pointer: str,
    prepare: Any,
    *,
    releases: tuple[tuple[str, int, list[dict[str, Any]]], ...] = (),
) -> SubstrateRepo:
    """``prepare`` applied to the core spec, then 3.1 deprecates ``pointer`` 60 days ago."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, prepare)
    _publish(
        repo, "3.1", TODAY - dt.timedelta(days=60), [_value_deprecation(("sage_core_api", pointer))]
    )
    for release, age, changes in releases:
        _publish(repo, release, TODAY - dt.timedelta(days=age), changes)
    repo.commit("released deprecation history")
    repo.checkout("feature", create=True)
    return repo


def test_a_default_on_a_property_named_format_is_read(tmp_path: Path) -> None:
    pointer = "components/schemas/Thing/properties/format/default"

    def prepare(spec: dict[str, Any]) -> None:
        spec["components"]["schemas"]["Thing"]["properties"]["format"] = {
            "type": "string",
            "description": "Encoding. Omitting it is deprecated.",
        }

    repo = _single_deprecation_repo(tmp_path, pointer, prepare)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["components"]["schemas"]["Thing"]["properties"]["format"].__setitem__(
            "description", "Encoding."
        ),
    )
    repo.add_record("withdraw-default", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{pointer}" in errors[0]


def test_a_path_ending_in_a_method_name_does_not_shadow_the_operation(tmp_path: Path) -> None:
    def prepare(spec: dict[str, Any]) -> None:
        _describe_limit(LIMIT_STATED)(spec)
        spec["paths"]["/things/get"] = {
            "get": {"operationId": "get_things_get", "responses": {"200": {"description": "OK."}}}
        }

    repo = _single_deprecation_repo(tmp_path, TIMESTAMP, prepare)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{TIMESTAMP}" in errors[0]


def test_following_an_earlier_deprecation_does_not_spend_a_later_one(tmp_path: Path) -> None:
    """3.1 deprecates, 3.2 follows, 3.3 deprecates the same form again."""
    repo = _single_deprecation_repo(
        tmp_path,
        TIMESTAMP,
        _describe_limit(LIMIT_STATED),
        releases=(
            ("3.2", 50, [_adaptation(follows_deprecation=[_ref("sage_core_api", TIMESTAMP)])]),
            ("3.3", 40, [_value_deprecation(("sage_core_api", TIMESTAMP))]),
        ),
    )
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert "deprecated in release 3.3" in errors[0]


def test_a_nearer_description_added_beneath_the_statement_withdraws_nothing(
    tmp_path: Path,
) -> None:
    pointer = "components/schemas/Thing/properties/id/format/timestamp"

    def prepare(spec: dict[str, Any]) -> None:
        thing = spec["components"]["schemas"]["Thing"]
        thing["description"] = "A thing. A timestamp id is deprecated."
        thing["properties"]["id"].pop("description")

    repo = _single_deprecation_repo(tmp_path, pointer, prepare)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["components"]["schemas"]["Thing"]["properties"]["id"].__setitem__(
            "description", "Identifier."
        ),
    )
    repo.add_record("describe-id", **PATCH)

    assert _check(repo).errors == []


def test_a_description_that_never_stated_the_deprecation_withdraws_nothing(
    tmp_path: Path,
) -> None:
    repo = _single_deprecation_repo(tmp_path, TIMESTAMP, lambda s: None)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Rows per page."))
    repo.add_record("reword", **PATCH)

    assert _check(repo).errors == []


def test_following_the_pointer_on_another_surface_does_not_count(tmp_path: Path) -> None:
    repo = _value_deprecated_repo(tmp_path)
    _withdraw(repo)
    repo.add_record(
        "withdraw-timestamp",
        **_adaptation(follows_deprecation=[_ref("mcp", TIMESTAMP), _ref("mcp", QUERY_TIMESTAMP)]),
    )

    unfollowed = [e for e in _check(repo).errors if UNFOLLOWED in e]

    assert len(unfollowed) == 1, unfollowed
    assert f"sage_core_api:{TIMESTAMP}" in unfollowed[0]


def _limit_and_timestamp_repo(tmp_path: Path) -> SubstrateRepo:
    """3.1 deprecates the limit parameter itself and its timestamp form."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.edit_yaml(CORE_SPEC, _describe_limit(LIMIT_STATED))
    _publish(
        repo,
        "3.1",
        TODAY - dt.timedelta(days=60),
        [DEPRECATION, _value_deprecation(("sage_core_api", TIMESTAMP))],
    )
    repo.commit("release 3.1 deprecates limit and its timestamp form")
    repo.checkout("feature", create=True)
    return repo


def test_removing_the_element_is_held_by_the_removal_rule_alone(tmp_path: Path) -> None:
    repo = _limit_and_timestamp_repo(tmp_path)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **_adaptation(follows_deprecation=_follows()))

    assert _check(repo).errors == []


def test_following_the_enclosing_deprecation_covers_the_form(tmp_path: Path) -> None:
    repo = _limit_and_timestamp_repo(tmp_path)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("withdraw-timestamp", **_adaptation(follows_deprecation=_follows()))

    assert _check(repo).errors == []


def test_dropping_prose_about_a_marked_deprecation_withdraws_no_value(tmp_path: Path) -> None:
    """An element deprecated by its mark is not a value form, whatever its prose says."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _mark_limit)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size. Deprecated; use page_size."))
    _publish(repo, "3.1", TODAY - dt.timedelta(days=60), [DEPRECATION])
    repo.commit("release 3.1 deprecates limit")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("reword", **PATCH)

    assert _check(repo).errors == []


def test_a_statement_inside_a_composition_branch_is_read(tmp_path: Path) -> None:
    pointer = f"{LIMIT}/schema/anyOf/0/format/timestamp"

    def branch(text: str) -> Any:
        def mutate(spec: dict[str, Any]) -> None:
            spec["paths"]["/things"]["get"]["parameters"][0]["schema"] = {
                "anyOf": [{"type": "string", "description": text}, {"type": "integer"}]
            }

        return mutate

    repo = _single_deprecation_repo(tmp_path, pointer, branch("A timestamp is deprecated."))
    repo.edit_yaml(CORE_SPEC, branch("A string page token."))
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{pointer}" in errors[0]


def test_an_element_description_beside_a_reference_is_its_own(tmp_path: Path) -> None:
    pointer = "components/schemas/Thing/properties/stamp/format/timestamp"

    def stamp(text: str) -> Any:
        def mutate(spec: dict[str, Any]) -> None:
            schemas = spec["components"]["schemas"]
            schemas["Stamp"] = {"type": "string", "description": "A stamp."}
            schemas["Thing"]["properties"]["stamp"] = {
                "$ref": "#/components/schemas/Stamp",
                "description": text,
            }

        return mutate

    repo = _single_deprecation_repo(tmp_path, pointer, stamp("A timestamp is deprecated."))
    repo.edit_yaml(CORE_SPEC, stamp("When it happened."))
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{pointer}" in errors[0]


@pytest.mark.parametrize(
    ("pointer", "description", "expected"),
    [
        (TIMESTAMP, "Page size.", "does not state the deprecation"),
        (TIMESTAMP, "Page size. A timestamp value is legacy.", "does not state the deprecation"),
        (f"{LIMIT}x/schema/format/timestamp", LIMIT_STATED, "has no element at"),
        (TIMESTAMP, LIMIT_STATED, None),
    ],
    ids=["no-statement", "other-wording", "no-such-element", "stated"],
)
def test_a_declared_value_deprecation_must_be_readable(
    tmp_path: Path, pointer: str, description: str, expected: str | None
) -> None:
    """The withdrawal is read from the statement, so the declaration must leave one to read."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _describe_limit(description))
    repo.add_record("deprecate-timestamp", **_value_deprecation(("sage_core_api", pointer)))

    errors = _check(repo).errors

    if expected is None:
        assert errors == []
    else:
        assert len(errors) == 1, errors
        assert expected in errors[0] and pointer in errors[0]


def test_a_statement_moved_beneath_its_site_withdraws_nothing(tmp_path: Path) -> None:
    pointer = "components/schemas/Thing/properties/id/format/timestamp"

    def prepare(spec: dict[str, Any]) -> None:
        thing = spec["components"]["schemas"]["Thing"]
        thing["description"] = "A thing. A timestamp id is deprecated."
        thing["properties"]["id"].pop("description")

    def move(spec: dict[str, Any]) -> None:
        thing = spec["components"]["schemas"]["Thing"]
        thing["description"] = "A thing."
        thing["properties"]["id"]["description"] = "Identifier. A timestamp is deprecated."

    repo = _single_deprecation_repo(tmp_path, pointer, prepare)
    repo.edit_yaml(CORE_SPEC, move)
    repo.add_record("move-statement", **PATCH)

    assert _check(repo).errors == []


def test_a_removal_under_a_patch_record_is_not_also_a_value_withdrawal(tmp_path: Path) -> None:
    repo = _limit_and_timestamp_repo(tmp_path)
    repo.edit_yaml(CORE_SPEC, _remove_limit)
    repo.add_record("remove-limit", **PATCH)

    message = _errors(_check(repo))

    assert "every added record classifies it patch" in message
    assert UNFOLLOWED not in message


def test_a_silent_nearer_description_does_not_hide_a_later_withdrawal(tmp_path: Path) -> None:
    """One change adds a description beneath the statement; a later one drops the statement."""
    pointer = "components/schemas/Thing/properties/id/format/timestamp"

    def prepare(spec: dict[str, Any]) -> None:
        thing = spec["components"]["schemas"]["Thing"]
        thing["description"] = "A thing. A timestamp id is deprecated."
        thing["properties"]["id"].pop("description")

    repo = _single_deprecation_repo(tmp_path, pointer, prepare)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["components"]["schemas"]["Thing"]["properties"]["id"].__setitem__(
            "description", "Identifier."
        ),
    )
    repo.commit("describe id")
    repo.squash_merge("feature", "describe id")
    repo.checkout("later", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["components"]["schemas"]["Thing"].__setitem__("description", "A thing."),
    )
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{pointer}" in errors[0] and UNFOLLOWED in errors[0]


def test_a_statement_moved_above_its_site_withdraws_the_form(tmp_path: Path) -> None:
    pointer = "components/schemas/Thing/properties/id/format/timestamp"

    def prepare(spec: dict[str, Any]) -> None:
        spec["components"]["schemas"]["Thing"]["properties"]["id"]["description"] = (
            "Identifier. A timestamp is deprecated."
        )

    def move(spec: dict[str, Any]) -> None:
        thing = spec["components"]["schemas"]["Thing"]
        thing["description"] = "A thing. A timestamp id is deprecated."
        thing["properties"]["id"]["description"] = "Identifier."

    repo = _single_deprecation_repo(tmp_path, pointer, prepare)
    repo.edit_yaml(CORE_SPEC, move)
    repo.add_record("move-statement", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{pointer}" in errors[0] and UNFOLLOWED in errors[0]


def test_dropping_the_statement_of_an_unreleased_deprecation_fails(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _describe_limit(LIMIT_STATED))
    repo.add_record("deprecate-timestamp", **_value_deprecation(("sage_core_api", TIMESTAMP)))
    repo.commit("deprecate the timestamp form")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("reword", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert "does not state the deprecation" in errors[0] and TIMESTAMP in errors[0]


def _redeprecated_repo(tmp_path: Path) -> SubstrateRepo:
    """3.1 deprecates the form, 3.2 follows it, 3.3 deprecates it again."""
    repo = _single_deprecation_repo(
        tmp_path,
        TIMESTAMP,
        _describe_limit(LIMIT_STATED),
        releases=(
            ("3.2", 50, [_adaptation(follows_deprecation=[_ref("sage_core_api", TIMESTAMP)])]),
            ("3.3", 40, [_value_deprecation(("sage_core_api", TIMESTAMP))]),
        ),
    )
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    return repo


def test_following_a_spent_deprecation_does_not_cover_a_later_one(tmp_path: Path) -> None:
    repo = _redeprecated_repo(tmp_path)
    repo.add_record(
        "withdraw-timestamp",
        **_adaptation(follows_deprecation=[_ref("sage_core_api", TIMESTAMP, "3.1")]),
    )

    message = _errors(_check(repo))

    assert "deprecated in release 3.3" in message and UNFOLLOWED in message
    assert "which a released record has already followed" in message


def test_following_the_live_deprecation_of_a_reissued_form_passes(tmp_path: Path) -> None:
    repo = _redeprecated_repo(tmp_path)
    repo.add_record(
        "withdraw-timestamp",
        **_adaptation(follows_deprecation=[_ref("sage_core_api", TIMESTAMP, "3.3")]),
    )

    assert _check(repo).errors == []


@pytest.mark.parametrize(
    ("followed", "spent"),
    [
        (_ref("mcp", TIMESTAMP), False),
        (_ref("sage_core_api", LIMIT), True),
    ],
    ids=["other-surface", "enclosing-element"],
)
def test_a_released_follow_spends_what_it_covers_on_its_surface(
    tmp_path: Path, followed: dict[str, str], spent: bool
) -> None:
    repo = _single_deprecation_repo(
        tmp_path,
        TIMESTAMP,
        _describe_limit(LIMIT_STATED),
        releases=(("3.2", 50, [_adaptation(follows_deprecation=[followed])]),),
    )
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("reword", **PATCH)

    unfollowed = [e for e in _check(repo).errors if UNFOLLOWED in e]

    assert unfollowed == [] if spent else len(unfollowed) == 1, unfollowed


def test_a_form_whose_element_the_base_lacks_withdraws_nothing(tmp_path: Path) -> None:
    pointer = "components/schemas/Thing/properties/stamp/format/timestamp"
    repo = _single_deprecation_repo(tmp_path, pointer, lambda s: None)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["components"]["schemas"]["Thing"]["properties"].__setitem__(
            "stamp", {"type": "string", "description": "When it happened."}
        ),
    )
    repo.add_record("add-stamp", **_adaptation())

    assert [e for e in _check(repo).errors if UNFOLLOWED in e] == []


def test_an_operation_parameter_is_read_beside_path_level_ones(tmp_path: Path) -> None:
    def prepare(spec: dict[str, Any]) -> None:
        _describe_limit(LIMIT_STATED)(spec)
        spec["paths"]["/things"]["parameters"] = [
            {"name": "tenant", "in": "header", "schema": {"type": "string"}}
        ]

    repo = _single_deprecation_repo(tmp_path, TIMESTAMP, prepare)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{TIMESTAMP}" in errors[0]


def test_a_path_item_parameter_is_not_named_without_its_operation(tmp_path: Path) -> None:
    """``/things/get`` declaring ``limit`` on its path item does not shadow ``/things`` GET."""

    def prepare(spec: dict[str, Any]) -> None:
        _describe_limit(LIMIT_STATED)(spec)
        spec["paths"]["/things/get"] = {
            "parameters": [{"name": "limit", "in": "query", "description": "Rows.", "schema": {}}],
            "get": {"operationId": "get_things_get", "responses": {"200": {"description": "OK."}}},
        }

    repo = _single_deprecation_repo(tmp_path, TIMESTAMP, prepare)
    repo.edit_yaml(CORE_SPEC, _describe_limit("Page size."))
    repo.add_record("withdraw-timestamp", **PATCH)

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert f"sage_core_api:{TIMESTAMP}" in errors[0]


def test_reordering_composition_branches_withdraws_nothing(tmp_path: Path) -> None:
    pointer = f"{LIMIT}/schema/anyOf/0/format/timestamp"
    stated = {"type": "string", "description": "A timestamp is deprecated."}

    def branches(*items: dict[str, Any]) -> Any:
        def mutate(spec: dict[str, Any]) -> None:
            spec["paths"]["/things"]["get"]["parameters"][0]["schema"] = {"anyOf": list(items)}

        return mutate

    repo = _single_deprecation_repo(tmp_path, pointer, branches(stated, {"type": "integer"}))
    repo.edit_yaml(CORE_SPEC, branches({"type": "integer"}, stated))
    repo.add_record("reorder", **PATCH)

    assert _check(repo).errors == []


def test_a_declaration_stated_only_above_a_nearer_description_fails(tmp_path: Path) -> None:
    """The element's own description is the one read, so a statement above it does not count."""
    pointer = "components/schemas/Thing/properties/id/format/timestamp"
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.edit_yaml(
        CORE_SPEC,
        lambda s: s["components"]["schemas"]["Thing"].__setitem__(
            "description", "A thing. A timestamp id is deprecated."
        ),
    )
    repo.add_record("deprecate-timestamp", **_value_deprecation(("sage_core_api", pointer)))

    errors = _check(repo).errors

    assert len(errors) == 1, errors
    assert "does not state the deprecation" in errors[0] and pointer in errors[0]
