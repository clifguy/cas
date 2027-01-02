"""Every contract change carries a change record, and the record's claim holds.

CAS-ADR-008 retires the hand-assigned substrate counters in favour of per-change
records that carry a patch or minor classification and no number. The gate in
``scripts/substrate_changes.py check`` makes that concrete, and each of its duties
is tested here against a disposable repository:

- a change touching a manifest-listed substrate file, either OpenAPI
  specification, or the MCP tool catalog must add a record;
- a record must be well formed, and a ``patch`` claim must survive the contract
  comparison unless the owner's override says why;
- a change may not rewrite the closed revision history, delete a record, or edit
  a record a release has published.

Most cases come in pairs differing by one file or one field, so a gate that
always passes, or always fails, is caught by one side of the pair.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from scripts.substrate_changes import GitError, main, release_status, run_check
from tests.helpers.substrate_repo import (
    APP_SPEC,
    CATALOG,
    CORE_SPEC,
    MANIFEST,
    OTHER_SCHEMA,
    REAL_SUBSTRATE,
    RECORDS_DIR,
    SubstrateRepo,
    make_substrate_repo,
)

MINOR_CAPABILITY: dict[str, Any] = {
    "classification": "minor",
    "category": ["capability"],
    "summary": "Things carry a size.",
    "for_callers": "Thing responses now include size.",
}
PATCH: dict[str, Any] = {"classification": "patch", "summary": "Clarify the list description."}


@pytest.fixture
def repo(tmp_path: Path) -> SubstrateRepo:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    return repo


def _add_property(spec: dict[str, Any]) -> None:
    spec["components"]["schemas"]["Thing"]["properties"]["size"] = {
        "type": "integer",
        "description": "Size.",
    }


def _require_property(spec: dict[str, Any]) -> None:
    spec["components"]["schemas"]["Thing"]["properties"]["kind"] = {
        "type": "string",
        "description": "Kind.",
    }
    spec["components"]["schemas"]["Thing"]["required"].append("kind")


def _reword(spec: dict[str, Any]) -> None:
    spec["paths"]["/things"]["get"]["summary"] = "Enumerate things."


def _check(repo: SubstrateRepo, **kwargs: Any):
    return run_check(repo.root, base="main", **kwargs)


# ---------------------------------------------------------------------------
# The record requirement
# ---------------------------------------------------------------------------


def test_contract_change_without_a_record_fails(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)

    result = _check(repo)

    assert result.errors, "a spec change with no change record passed the gate"
    message = "\n".join(result.errors)
    assert "change record" in message
    assert CORE_SPEC in message


def test_the_same_change_with_a_record_passes(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("things-carry-a-size", **MINOR_CAPABILITY)

    result = _check(repo)

    assert result.errors == []
    assert result.classification == "minor"
    assert result.categories == ["capability"]


def test_description_only_change_needs_a_patch_record_and_nothing_more(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _reword)
    assert _check(repo).errors, "a description-only spec edit passed with no record"

    repo.add_record("clarify-list", **PATCH)
    result = _check(repo)

    assert result.errors == []
    assert result.findings == []
    assert result.classification == "patch"


@pytest.mark.parametrize(
    ("rel", "mutate"),
    [
        (
            OTHER_SCHEMA,
            lambda d: d["properties"].__setitem__("x", {"type": "string", "description": "X."}),
        ),
        (APP_SPEC, lambda d: d["info"].__setitem__("description", "Reworded.")),
        (CATALOG, lambda d: d["surfaces"]["sage"][0].__setitem__("description", "Reworded.")),
    ],
    ids=["manifest-listed-schema", "application-spec", "mcp-catalog"],
)
def test_every_contract_artifact_triggers_the_requirement(
    repo: SubstrateRepo, rel: str, mutate: Any
) -> None:
    if rel.endswith(".yaml"):
        repo.edit_yaml(rel, mutate)
    else:
        repo.edit_json(rel, mutate)

    unrecorded = _check(repo)
    repo.add_record("reword", **PATCH)
    recorded = _check(repo)

    assert any(rel in error for error in unrecorded.errors), unrecorded.errors
    assert recorded.errors == []


def test_a_change_outside_the_contract_needs_no_record(repo: SubstrateRepo) -> None:
    repo.write_text("sage/app.py", "VALUE = 2\n")

    result = _check(repo)

    assert result.errors == []
    assert result.classification == "patch"
    assert result.records_added == []


def test_a_record_already_on_the_base_does_not_satisfy_a_new_change(tmp_path: Path) -> None:
    """The requirement is a record this change adds, not any record in the tree."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _reword)
    repo.add_record("landed-earlier", **PATCH)
    repo.commit("an earlier change lands with its record")
    repo.checkout("feature", create=True)
    repo.edit_yaml(CORE_SPEC, _add_property)
    assert repo.path(f"{RECORDS_DIR}/landed-earlier.yaml").exists()

    result = _check(repo)

    assert any("change record" in error for error in result.errors), result.errors


def test_delisting_and_deleting_an_artifact_needs_a_record(repo: SubstrateRepo) -> None:
    """An artifact the change removes is listed only in the base manifest."""
    repo.edit_json(MANIFEST, lambda m: m["schemas"].pop(3))
    repo.delete(OTHER_SCHEMA)

    unrecorded = _check(repo)
    repo.add_record("retire-other-schema", **PATCH)
    recorded = _check(repo)

    assert any(OTHER_SCHEMA in error for error in unrecorded.errors), unrecorded.errors
    assert recorded.errors == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m["schemas"].pop(3),
        lambda m: m["schemas"][3].__setitem__("role", "Reworded role."),
    ],
    ids=["delist-without-deleting", "reword-an-entry"],
)
def test_a_manifest_only_edit_needs_a_record(repo: SubstrateRepo, mutate: Any) -> None:
    """The manifest is published inventory; editing it is a substrate change."""
    repo.edit_json(MANIFEST, mutate)
    assert repo.path(OTHER_SCHEMA).exists(), "control: the artifact file itself is untouched"

    unrecorded = _check(repo)
    repo.add_record("manifest-inventory-edit", **PATCH)
    recorded = _check(repo)

    assert any(MANIFEST in error for error in unrecorded.errors), unrecorded.errors
    assert recorded.errors == []


def test_the_comparison_uses_the_merge_base_when_the_base_branch_moves_on(
    repo: SubstrateRepo,
) -> None:
    """Changes landing on the base after this branch forked are not this change's."""
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("things-carry-a-size", **MINOR_CAPABILITY)
    repo.commit("feature work")
    repo.checkout("main")
    repo.edit_yaml(APP_SPEC, lambda s: s["info"].__setitem__("description", "Reworded."))
    repo.add_record("reword-app", **PATCH)
    repo.commit("another change lands on main")
    repo.checkout("feature")

    result = run_check(repo.root, base="main", head="HEAD")

    assert result.errors == []
    assert result.records_added == [f"{RECORDS_DIR}/things-carry-a-size.yaml"]
    assert [f.kind for f in result.findings] == ["property-added"]


# ---------------------------------------------------------------------------
# Record validity and the patch claim
# ---------------------------------------------------------------------------


def test_patch_claim_against_a_minor_finding_fails(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("things-carry-a-size", **PATCH)

    result = _check(repo)

    message = "\n".join(result.errors)
    assert "property-added" in message
    assert "patch" in message


def test_owner_override_with_a_reason_admits_the_patch_claim(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record(
        "declare-size",
        **PATCH,
        detector_override={"reason": "The server already returned size; this declares it."},
    )

    result = _check(repo)

    assert result.errors == []
    assert result.classification == "patch"
    assert [f.kind for f in result.findings] == ["property-added"]
    assert not [w for w in result.warnings if "detector_override" in w], (
        "an override with a finding to cover was reported stale"
    )


def test_an_override_with_nothing_to_override_warns(repo: SubstrateRepo) -> None:
    """An override that outlived the finding it justified is flagged, not failed."""
    repo.edit_yaml(CORE_SPEC, _reword)
    repo.add_record(
        "clarify-list",
        **PATCH,
        detector_override={"reason": "Written for a finding since removed."},
    )

    result = _check(repo)

    assert result.errors == []
    assert result.findings == []
    assert [w for w in result.warnings if "detector_override" in w], result.warnings


def test_override_without_a_reason_is_refused(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("declare-size", **PATCH, detector_override={"reason": "  "})

    result = _check(repo)

    assert any("declare-size" in error for error in result.errors), result.errors


@pytest.mark.parametrize(
    "fields",
    [
        {"classification": "minor", "summary": "No category.", "for_callers": "Text."},
        {"classification": "minor", "category": ["capability"], "summary": "S.", "for_callers": ""},
        {"classification": "patch", "category": ["capability"], "summary": "Patch with category."},
        {"classification": "major", "summary": "Not a classification."},
        {"classification": "patch", "summary": "S.", "version": "1.2"},
    ],
    ids=[
        "minor-without-category",
        "minor-without-for-callers",
        "patch-with-category",
        "bad-classification",
        "carries-a-version",
    ],
)
def test_malformed_record_is_refused(repo: SubstrateRepo, fields: dict[str, Any]) -> None:
    repo.edit_yaml(CORE_SPEC, _reword)
    repo.add_record("malformed", **fields)

    result = _check(repo)

    assert any("malformed" in error for error in result.errors), result.errors


@pytest.mark.parametrize("name", ["Upper-Case.yaml", "record.yml", "under_score.yaml"])
def test_record_file_name_is_a_kebab_slug_with_yaml_suffix(repo: SubstrateRepo, name: str) -> None:
    repo.edit_yaml(CORE_SPEC, _reword)
    repo.write_yaml(f"{RECORDS_DIR}/{name}", PATCH)

    result = _check(repo)

    assert any(name in error for error in result.errors), result.errors


def test_category_disagreement_warns_without_failing(repo: SubstrateRepo) -> None:
    # An added refusal: a caller adaptation that withdraws nothing, so no
    # deprecation is owed and the category disagreement is all that is wrong.
    repo.edit_yaml(CORE_SPEC, _add_response("409"))
    repo.add_record("things-carry-a-kind", **MINOR_CAPABILITY)

    result = _check(repo)

    assert result.errors == []
    assert any("caller-adaptation" in warning for warning in result.warnings), result.warnings


def _add_response(status: str) -> Any:
    def mutate(spec: dict[str, Any]) -> None:
        spec["paths"]["/things"]["get"]["responses"][status] = {"description": "Added."}

    return mutate


MINOR_CALLER_ADAPTATION: dict[str, Any] = {
    "classification": "minor",
    "category": ["caller-adaptation"],
    "summary": "Listing things requires a session.",
    "for_callers": "Listing things now answers 401 without a session; sign in and retry.",
}


def test_added_refusal_classified_caller_adaptation_passes_without_warning(
    repo: SubstrateRepo,
) -> None:
    """A newly declared refusal is a caller adaptation, and a record saying so is not warned."""
    repo.edit_yaml(CORE_SPEC, _add_response("401"))
    repo.add_record("things-require-a-session", **MINOR_CALLER_ADAPTATION)

    result = _check(repo)

    assert [(f.kind, f.category) for f in result.findings] == [
        ("response-added", "caller-adaptation")
    ]
    assert result.errors == []
    assert result.warnings == []


def test_added_success_response_still_wants_capability(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_response("201"))
    repo.add_record("things-can-be-created", **MINOR_CALLER_ADAPTATION)

    result = _check(repo)

    assert result.errors == []
    assert any("capability" in warning for warning in result.warnings), result.warnings


def test_added_refusal_declared_as_patch_needs_override(repo: SubstrateRepo) -> None:
    """Declaring a refusal the server already returned is a patch only by the owner's override."""
    repo.edit_yaml(CORE_SPEC, _add_response("422"))
    repo.add_record("declare-the-refusal", **PATCH)

    refused = _check(repo)

    assert any("patch" in error for error in refused.errors), refused.errors

    repo.add_record(
        "declare-the-refusal",
        **PATCH,
        detector_override={"reason": "The server already answered 422; this declares it."},
    )

    admitted = _check(repo)

    assert admitted.errors == []
    assert admitted.classification == "patch"


# ---------------------------------------------------------------------------
# What a change may not touch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m["revision_history"].insert(0, {"release": "1.1", "date": "2026-01-02"}),
        lambda m: m["revision_history"][0].__setitem__("summary", "Rewritten."),
        lambda m: m["revision_history"].clear(),
    ],
    ids=["entry-added", "entry-rewritten", "emptied"],
)
def test_the_revision_history_is_closed(repo: SubstrateRepo, mutate: Any) -> None:
    repo.add_record("clarify-list", **PATCH)
    assert _check(repo).errors == [], "control: the recorded change alone must pass"
    repo.edit_json(MANIFEST, mutate)

    result = _check(repo)

    assert any("revision_history changed" in error for error in result.errors), result.errors


@pytest.fixture
def landed(tmp_path: Path) -> SubstrateRepo:
    """``main`` holds one released record and one unreleased; ``feature`` is checked out."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.add_record("released", **PATCH)
    repo.commit("a change lands")
    repo.git("tag", "-a", "v1.1.0", "-m", "Fixture 1.1.0")
    repo.add_record("waiting", **PATCH)
    repo.commit("another change lands")
    repo.checkout("feature", create=True)
    return repo


@pytest.mark.parametrize("slug", ["released", "waiting"])
def test_a_landed_record_is_never_deleted(landed: SubstrateRepo, slug: str) -> None:
    landed.delete(f"{RECORDS_DIR}/{slug}.yaml")

    result = _check(landed)

    assert result.errors == [f"{RECORDS_DIR}/{slug}.yaml: a change record is never deleted"]


@pytest.mark.parametrize(
    "name",
    [
        "unreleased/misplaced.yaml",
        "misplaced.yaml",
        "records/nested/misplaced.yaml",
        "unreleased/déplacé.yaml",
    ],
)
def test_a_record_where_nothing_reads_it_is_refused(landed: SubstrateRepo, name: str) -> None:
    """The change touches nothing else, so no other rule would mention it."""
    path = f"docs/fs/changes/{name}"
    landed.write_yaml(path, PATCH)

    result = _check(landed)

    assert result.errors == [f"{path}: nothing reads a record here; move it to {RECORDS_DIR}/"]


def test_a_nested_record_covers_no_contract_change_and_can_be_moved(landed: SubstrateRepo) -> None:
    """CI reads the working tree and a release reads the commit; neither may miss it."""
    landed.edit_yaml(CORE_SPEC, lambda s: s["info"].__setitem__("description", "Reworded."))
    nested = f"{RECORDS_DIR}/nested/reword.yaml"
    landed.write_yaml(nested, PATCH)

    for head in (None, landed.commit("a nested record")):
        errors = "\n".join(run_check(landed.root, base="main", head=head).errors)
        assert "change record required" in errors
        assert f"{nested}: nothing reads a record here" in errors

    landed.checkout("repair", create=True)
    landed.delete(nested)
    landed.add_record("reword", **PATCH)
    landed.commit("move it up")
    assert run_check(landed.root, base="feature", head="HEAD").errors == []


def test_a_directory_beside_the_records_is_not_a_record(landed: SubstrateRepo) -> None:
    landed.write_text(f"{RECORDS_DIR}/nested/notes.txt", "Not a record.\n")
    commit = landed.commit("a stray file")

    assert release_status(landed.root, commit).record_errors == []


@pytest.mark.parametrize(("slug", "refused"), [("released", True), ("waiting", False)])
def test_a_record_may_be_corrected_only_until_it_is_released(
    landed: SubstrateRepo, slug: str, refused: bool
) -> None:
    landed.add_record(slug, classification="patch", summary="Corrected.")

    result = _check(landed)

    expected = [f"{RECORDS_DIR}/{slug}.yaml: a released change record is never edited"]
    assert result.errors == (expected if refused else [])


def test_a_repository_without_its_release_tags_is_an_error(repo: SubstrateRepo) -> None:
    """Without tags every released record would read as waiting, and none as published."""
    repo.git("tag", "-d", "v1.0.0")

    with pytest.raises(GitError, match="fetch the repository's tags"):
        _check(repo)


def test_a_tag_older_than_the_closed_history_is_an_error(tmp_path: Path) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_json(
        MANIFEST,
        lambda m: m["revision_history"].insert(
            0, {"release": "1.10", "date": "2026-01-02", "changes": [PATCH]}
        ),
    )
    repo.commit("release 1.10")
    repo.git("tag", "-a", "v1.9.0", "-m", "Fixture 1.9.0")
    repo.checkout("feature", create=True)

    with pytest.raises(GitError, match="v1.10.0 is not reachable"):
        _check(repo)

    repo.git("tag", "-a", "v1.10.0", "-m", "Fixture 1.10.0")
    assert _check(repo).errors == []


# ---------------------------------------------------------------------------
# The base used when none is given
# ---------------------------------------------------------------------------


@pytest.fixture
def two_branches(tmp_path: Path) -> SubstrateRepo:
    """``v4`` cut from ``main``, then one recorded contract change landed on each."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.git("branch", "v4")
    repo.edit_yaml(APP_SPEC, lambda s: s["info"].__setitem__("description", "Reworded."))
    repo.add_record("landed-on-main", **PATCH)
    repo.commit("a change lands on main")
    repo.checkout("v4")
    repo.edit_yaml(CORE_SPEC, _reword)
    repo.add_record("landed-on-v4", **PATCH)
    repo.commit("a change lands on v4")
    return repo


@pytest.mark.parametrize("remote_only", [False, True], ids=["local-branches", "origin-only"])
@pytest.mark.parametrize("branch", ["main", "v4"])
def test_the_default_base_is_the_branch_the_change_came_from(
    two_branches: SubstrateRepo, branch: str, remote_only: bool
) -> None:
    repo = two_branches
    fork = repo.rev(branch)
    repo.checkout("elsewhere", create=True, start="main" if branch == "v4" else "v4")
    repo.checkout("feature", create=True, start=branch)
    if remote_only:
        for name in ("main", "v4"):
            repo.git("update-ref", f"refs/remotes/origin/{name}", name)
            repo.git("branch", "-D", name)
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("things-carry-a-size", **MINOR_CAPABILITY)
    repo.commit("feature work")

    checked_out = run_check(repo.root)
    repo.checkout("elsewhere")
    named = run_check(repo.root, head="feature")

    for result in (checked_out, named):
        assert result.base == fork
        assert result.errors == []
        assert result.records_added == [f"{RECORDS_DIR}/things-carry-a-size.yaml"]


def test_a_branch_holding_new_commits_of_both_needs_an_explicit_base(
    two_branches: SubstrateRepo,
) -> None:
    """Neither branch's base would leave out the other's landed changes."""
    repo = two_branches
    repo.checkout("both", create=True, start="v4")
    repo.git("merge", "-q", "--no-edit", "main")

    with pytest.raises(GitError, match="--base"):
        run_check(repo.root)

    result = run_check(repo.root, base="main")
    assert result.base == repo.rev("main")
    assert result.errors == []
    assert result.records_added == [f"{RECORDS_DIR}/landed-on-v4.yaml"]


# ---------------------------------------------------------------------------
# Working tree, commit range, and the machine-readable report
# ---------------------------------------------------------------------------


def test_working_tree_and_commit_range_agree(repo: SubstrateRepo) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("things-carry-a-size", **MINOR_CAPABILITY)
    assert repo.git("status", "--porcelain", "--", RECORDS_DIR).stdout.startswith("??"), (
        "control: the record must be untracked for this case to mean anything"
    )

    working_tree = _check(repo)
    repo.commit("record the change")
    committed = run_check(repo.root, base="main", head="HEAD")

    assert working_tree.errors == [] and committed.errors == []
    assert (
        working_tree.records_added
        == committed.records_added
        == [f"{RECORDS_DIR}/things-carry-a-size.yaml"]
    )
    assert working_tree.classification == committed.classification == "minor"


def test_json_report_aggregates_the_added_records(
    repo: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.edit_yaml(CORE_SPEC, _add_response("409"))
    repo.add_record(
        "things-carry-a-kind",
        classification="minor",
        category=["caller-adaptation"],
        summary="Kind is required.",
        for_callers="Send kind.",
    )
    repo.add_record("docs", **PATCH)
    repo.add_record(
        "also-new",
        classification="minor",
        category=["capability", "caller-adaptation"],
        summary="S.",
        for_callers="T.",
    )

    code = main(["check", "--repo-root", str(repo.root), "--base", "main", "--format", "json"])
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    assert report["classification"] == "minor"
    assert report["categories"] == ["capability", "caller-adaptation"]
    assert len(report["records"]) == 3
    assert report["errors"] == []


def test_cli_reports_an_unresolvable_base_without_a_traceback(
    repo: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["check", "--repo-root", str(repo.root), "--base", "no-such-revision"])
    captured = capsys.readouterr()

    assert code == 1
    assert captured.err.startswith("error: ")
    assert "no-such-revision" in captured.err


def test_cli_exit_status_follows_the_verdict(
    repo: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.edit_yaml(CORE_SPEC, _add_property)
    failing = main(["check", "--repo-root", str(repo.root), "--base", "main"])
    repo.add_record("things-carry-a-size", **MINOR_CAPABILITY)
    passing = main(["check", "--repo-root", str(repo.root), "--base", "main"])
    out = capsys.readouterr().out

    assert (failing, passing) == (1, 0)
    assert "Release classification: minor (capability)" in out


# ---------------------------------------------------------------------------
# The real substrate
# ---------------------------------------------------------------------------


def test_every_committed_record_is_valid() -> None:
    schema = json.loads((REAL_SUBSTRATE / "changes" / "change_record.schema.json").read_text())
    validator = jsonschema.Draft202012Validator(schema)

    records = sorted((REAL_SUBSTRATE / "changes" / "records").glob("*.yaml"))
    for path in records:
        errors = sorted(validator.iter_errors(yaml.safe_load(path.read_text())), key=str)
        assert not errors, f"{path.name}: {[e.message for e in errors]}"
