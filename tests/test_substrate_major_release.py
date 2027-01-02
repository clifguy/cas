"""A declared major release carries changes no minor release may (CAS-ADR-008).

The project owner declares a major release in ``docs/fs/changes/major_releases.yaml``,
and may waive deprecation for it. A change record then names the release that carries
its change and claims the waiver as its exemption. These tests hold four things: every
withdrawing change the gate knows can be carried, a claim the declaration does not
support is refused with its own message, a carried change makes no minor release due,
and no minor release publishes one.

Each case runs against a throwaway repository whose contract has something to withdraw
of every kind.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import jsonschema
import pytest
import yaml

from deploy import source_ci
from scripts.contract_diff import DEPRECATION_REQUIRED_KINDS
from scripts.substrate_changes import main, release_status, run_check
from tests.helpers.substrate_repo import (
    CATALOG,
    CORE_SPEC,
    MAJOR_RELEASES,
    REAL_SUBSTRATE,
    RECORDS_DIR,
    SubstrateRepo,
    make_substrate_repo,
)

WAIVED: Final[str] = "4.0.0"
NOT_WAIVED: Final[str] = "5.0.0"
UNDECLARED: Final[str] = "6.0.0"
CLAIM: Final[str] = "declared-major-release"

DECLARED: Final[list[dict[str, Any]]] = [
    {
        "version": version,
        "replaces": "The published contract.",
        "deprecation_waived": waived,
        "announced": ["The fixture's release page"],
    }
    for version, waived in ((WAIVED, True), (NOT_WAIVED, False))
]

ORDINARY_MINOR: Final[dict[str, Any]] = {
    "classification": "minor",
    "category": ["capability"],
    "summary": "Things carry a size.",
    "for_callers": "Thing responses now include size.",
}


def _claim(major: str | None = WAIVED, exemption: str | None = CLAIM) -> dict[str, Any]:
    """A record of a withdrawal, naming ``major`` and claiming ``exemption``."""
    record: dict[str, Any] = {
        "classification": "minor",
        "category": ["caller-adaptation"],
        "summary": "Withdraws part of the contract under the major release's waiver.",
        "for_callers": "Part of the contract is gone without a deprecation.",
    }
    if major is not None:
        record["major_release"] = major
    if exemption is not None:
        record["exemption"] = {"kind": exemption, "reason": "The declared release waives it."}
    return record


# ---------------------------------------------------------------------------
# The contract, and one change of each kind
# ---------------------------------------------------------------------------


def _error_envelope(code: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"code": {"type": "string", "const": code}},
        "required": ["code"],
    }


def _enrich_spec(spec: dict[str, Any]) -> None:
    thing = {"$ref": "#/components/schemas/Thing"}
    refusal = {"$ref": "#/components/schemas/ErrorResponse"}
    things = spec["paths"]["/things"]
    get = things["get"]
    get["parameters"].append(
        {
            "name": "sort",
            "in": "query",
            "schema": {"type": "string", "enum": ["name", "date"], "default": "name"},
        }
    )
    get["responses"]["200"]["headers"] = {"X-Total": {"schema": {"type": "integer"}}}
    get["responses"]["200"]["content"]["text/csv"] = {"schema": {"type": "string"}}
    get["responses"]["409"] = {
        "description": "Refused.",
        "content": {"application/json": {"schema": refusal}},
    }
    things["post"] = {
        "operationId": "create_thing",
        "requestBody": {"content": {"application/json": {"schema": thing}}},
        "responses": {"204": {"description": "Created."}},
    }
    things["delete"] = {
        "operationId": "delete_things",
        "responses": {"204": {"description": "Deleted."}},
    }
    schemas = spec["components"]["schemas"]
    schemas["Thing"]["properties"]["note"] = {"type": ["string", "integer"]}
    schemas["Spare"] = {"type": "object"}
    schemas["BusyError"] = _error_envelope("busy")
    schemas["StaleError"] = _error_envelope("stale")
    schemas["ErrorResponse"] = {
        "oneOf": [
            {"$ref": "#/components/schemas/BusyError"},
            {"$ref": "#/components/schemas/StaleError"},
        ],
        "discriminator": {
            "propertyName": "code",
            "mapping": {
                "busy": "#/components/schemas/BusyError",
                "stale": "#/components/schemas/StaleError",
            },
        },
    }


def _enrich_catalog(catalog: dict[str, Any]) -> None:
    tools = catalog["surfaces"]["sage"]
    tools[0]["outputSchema"] = {"type": "object"}
    tools[0]["_meta"] = {
        "org.sage/errorSchema": {"discriminator": {"mapping": {"busy": "#/a", "stale": "#/b"}}}
    }
    tools.append({"name": "fetch", "description": "Fetch.", "inputSchema": {"type": "object"}})


Change = Callable[[SubstrateRepo], None]


def _spec(mutate: Callable[[dict[str, Any]], Any]) -> Change:
    return lambda repo: repo.edit_yaml(CORE_SPEC, mutate)


def _get(mutate: Callable[[dict[str, Any]], Any]) -> Change:
    return _spec(lambda spec: mutate(spec["paths"]["/things"]["get"]))


def _schemas(mutate: Callable[[dict[str, Any]], Any]) -> Change:
    return _spec(lambda spec: mutate(spec["components"]["schemas"]))


def _sage_tools(mutate: Callable[[list[dict[str, Any]]], Any]) -> Change:
    return lambda repo: repo.edit_json(CATALOG, lambda c: mutate(c["surfaces"]["sage"]))


def _move_fetch(catalog: dict[str, Any]) -> None:
    catalog["surfaces"]["sage_maint"].append(catalog["surfaces"]["sage"].pop())


def _change_status(get: dict[str, Any]) -> None:
    get["responses"]["410"] = get["responses"].pop("409")


def _remove_rest_code(schemas: dict[str, Any]) -> None:
    del schemas["StaleError"]
    schemas["ErrorResponse"]["oneOf"].pop()
    del schemas["ErrorResponse"]["discriminator"]["mapping"]["stale"]


@dataclass(frozen=True)
class Case:
    """One change, and a finding the contract comparison must report for it."""

    change: Change
    kind: str
    # A lost MCP error code is reported and left to review, so nothing holds it.
    held: bool = True


_BODY: Final[dict[str, Any]] = {
    "required": True,
    "content": {"application/json": {"schema": {"type": "object"}}},
}

# One change for each kind the gate holds to a deprecation.
HELD_CHANGES: Final[dict[str, Change]] = {
    "artifact-removed": lambda repo: repo.delete(CATALOG),
    "operation-removed": _spec(lambda s: s["paths"]["/things"].pop("delete")),
    "tool-removed": _sage_tools(lambda tools: tools.pop()),
    "tool-moved": lambda repo: repo.edit_json(CATALOG, _move_fetch),
    "parameter-removed": _get(lambda get: get["parameters"].pop(0)),
    "property-removed": _schemas(lambda s: s["Thing"]["properties"].pop("note")),
    "component-removed": _schemas(lambda s: s.pop("Spare")),
    "media-type-removed": _get(lambda get: get["responses"]["200"]["content"].pop("text/csv")),
    "header-removed": _get(lambda get: get["responses"]["200"].pop("headers")),
    "request-body-removed": _spec(lambda s: s["paths"]["/things"]["post"].pop("requestBody")),
    "request-body-added": _spec(
        lambda s: s["paths"]["/things"]["delete"].update(requestBody=_BODY)
    ),
    "response-removed": _get(lambda get: get["responses"].pop("409")),
    "output-schema-removed": _sage_tools(lambda tools: tools[0].update(outputSchema=None)),
    "branch-removed": _schemas(lambda s: s["ErrorResponse"]["oneOf"].pop()),
    "required-parameter-added": _get(
        lambda get: get["parameters"].append(
            {"name": "owner", "in": "query", "required": True, "schema": {"type": "string"}}
        )
    ),
    "parameter-made-required": _get(lambda get: get["parameters"][0].update(required=True)),
    "request-body-made-required": _spec(
        lambda s: s["paths"]["/things"]["post"]["requestBody"].update(required=True)
    ),
    "required-added": _schemas(lambda s: s["Thing"]["required"].append("note")),
    "type-narrowed": _schemas(lambda s: s["Thing"]["properties"]["note"].update(type="string")),
    "enum-value-removed": _get(lambda get: get["parameters"][1]["schema"]["enum"].remove("date")),
    "constraint-tightened": _get(lambda get: get["parameters"][0]["schema"].update(maximum=10)),
    "default-changed": _get(lambda get: get["parameters"][1]["schema"].update(default="date")),
}

CASES: Final[dict[str, Case]] = {
    **{kind: Case(change, kind) for kind, change in HELD_CHANGES.items()},
    "rest-status-changed": Case(_get(_change_status), "response-removed"),
    "rest-code-removed": Case(_schemas(_remove_rest_code), "component-removed"),
    "rest-code-changed": Case(
        _schemas(lambda s: s["StaleError"]["properties"]["code"].update(const="outdated")),
        "constraint-tightened",
    ),
    "mcp-code-removed": Case(
        _sage_tools(
            lambda t: t[0]["_meta"]["org.sage/errorSchema"]["discriminator"]["mapping"].pop("stale")
        ),
        "error-code-removed",
        held=False,
    ),
}


# ---------------------------------------------------------------------------
# Repositories
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The contract with something of every kind to withdraw, and two declared majors."""
    root = tmp_path_factory.mktemp("major") / "repo"
    repo = make_substrate_repo(root)
    repo.edit_yaml(CORE_SPEC, _enrich_spec)
    repo.edit_json(CATALOG, _enrich_catalog)
    repo.write_yaml(MAJOR_RELEASES, DECLARED)
    repo.commit("the contract and the declared releases")
    repo.git("tag", "-f", "-a", "v1.0.0", "-m", "Fixture 1.0.0")
    return root


@pytest.fixture
def repo(template: Path, tmp_path: Path) -> SubstrateRepo:
    """A copy of the template with ``feature`` checked out."""
    shutil.copytree(template, tmp_path / "repo")
    repo = SubstrateRepo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    return repo


def _errors(repo: SubstrateRepo) -> list[str]:
    return run_check(repo.root, base="main").errors


def _land(repo: SubstrateRepo, slug: str, **record: Any) -> str:
    repo.checkout("main")
    repo.add_record(slug, **record)
    return repo.commit(slug)


# ---------------------------------------------------------------------------
# What a declared major release carries
# ---------------------------------------------------------------------------


def test_every_held_kind_has_a_case() -> None:
    assert set(HELD_CHANGES) == DEPRECATION_REQUIRED_KINDS


@pytest.mark.parametrize("name", CASES)
def test_the_declared_major_carries_each_kind(repo: SubstrateRepo, name: str) -> None:
    case = CASES[name]
    case.change(repo)

    repo.add_record("withdrawal", **_claim(exemption=None))
    unclaimed = run_check(repo.root, base="main")
    assert case.kind in {finding.kind for finding in unclaimed.findings}
    held = [e for e in unclaimed.errors if "withdraws or changes something callers use" in e]
    assert bool(held) is case.held

    repo.add_record("withdrawal", **_claim())
    assert _errors(repo) == []


BAD_CLAIMS: Final[dict[str, tuple[dict[str, Any], str]]] = {
    "no-release": (_claim(major=None), "names no major_release"),
    "undeclared-release": (_claim(major=UNDECLARED), f"{MAJOR_RELEASES} does not declare"),
    "release-without-waiver": (_claim(major=NOT_WAIVED), "does not waive deprecation"),
    "another-exemption": (_claim(exemption="never-served"), f"so claim {CLAIM}"),
}


@pytest.mark.parametrize("claim", BAD_CLAIMS)
@pytest.mark.parametrize("name", CASES)
def test_each_bad_claim_has_its_own_message(repo: SubstrateRepo, name: str, claim: str) -> None:
    record, message = BAD_CLAIMS[claim]
    CASES[name].change(repo)
    repo.add_record("withdrawal", **record)

    (error,) = _errors(repo)

    assert error.startswith(f"{RECORDS_DIR}/withdrawal.yaml: ")
    assert [text for _, text in BAD_CLAIMS.values() if text in error] == [message]


@pytest.mark.parametrize("released", ["4.0", "4.1"])
def test_a_shipped_major_carries_nothing_more(repo: SubstrateRepo, released: str) -> None:
    repo.tag_release(released, dt.date(2026, 2, 1))
    CASES["parameter-removed"].change(repo)
    repo.add_record("withdrawal", **_claim())

    (error,) = _errors(repo)

    assert f"v{released}.0 is already released" in error


def test_a_released_claim_is_not_judged_again(repo: SubstrateRepo) -> None:
    """The release a claim names publishes it, and later changes are not held to it."""
    _land(repo, "withdrawal", **_claim())
    repo.tag_release("4.0", dt.date(2026, 2, 1))
    repo.checkout("later", create=True)
    repo.add_record("things-carry-a-size", **ORDINARY_MINOR)

    assert _errors(repo) == []


def _drop_declaration(repo: SubstrateRepo) -> None:
    repo.edit_yaml(MAJOR_RELEASES, lambda declared: declared.pop(0))


def _drop_waiver(repo: SubstrateRepo) -> None:
    repo.edit_yaml(MAJOR_RELEASES, lambda declared: declared[0].update(deprecation_waived=False))


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_drop_declaration, "does not declare"),
        (lambda repo: repo.delete(MAJOR_RELEASES), "does not declare"),
        (_drop_waiver, "does not waive deprecation"),
    ],
    ids=["entry-removed", "list-removed", "waiver-withdrawn"],
)
def test_a_landed_claim_holds_the_declaration(
    repo: SubstrateRepo, edit: Change, message: str
) -> None:
    """The declaration cannot be withdrawn from under a record that relies on it."""
    _land(repo, "withdrawal", **_claim())
    repo.checkout("undeclare", create=True)
    edit(repo)

    (error,) = _errors(repo)

    assert error.startswith(f"{RECORDS_DIR}/withdrawal.yaml: ")
    assert message in error
    assert release_status(repo.root).record_errors == [error]


def _edit_landed(repo: SubstrateRepo, landed: dict[str, Any], edited: dict[str, Any]) -> list[str]:
    """What the gate says of a later change that rewrites an unreleased record."""
    _land(repo, "withdrawal", **landed)
    repo.checkout("edit", create=True)
    repo.add_record("withdrawal", **edited)
    return _errors(repo)


@pytest.mark.parametrize("exemption", [CLAIM, None], ids=["claimed", "unclaimed"])
def test_a_landed_record_keeps_its_major_release(
    repo: SubstrateRepo, exemption: str | None
) -> None:
    """Without the name, a minor release could publish what only the major may carry."""
    (error,) = _edit_landed(repo, _claim(exemption=exemption), _claim(major=None, exemption=None))

    assert error.startswith(f"{RECORDS_DIR}/withdrawal.yaml: drops major_release {WAIVED}")


@pytest.mark.parametrize(
    ("landed", "edited"),
    [
        (_claim(), {**_claim(), "for_callers": "Reworded."}),
        (_claim(), _claim(major=NOT_WAIVED, exemption=None)),
        (ORDINARY_MINOR, {**ORDINARY_MINOR, "major_release": WAIVED}),
        (ORDINARY_MINOR, {**ORDINARY_MINOR, "for_callers": "Reworded."}),
    ],
    ids=["reworded", "moved-to-another-major", "major-added", "ordinary-record"],
)
def test_an_unreleased_record_can_still_be_corrected(
    repo: SubstrateRepo, landed: dict[str, Any], edited: dict[str, Any]
) -> None:
    assert _edit_landed(repo, landed, edited) == []


def test_an_unreadable_landed_record_can_be_repaired(repo: SubstrateRepo) -> None:
    repo.checkout("main")
    repo.write_text(f"{RECORDS_DIR}/withdrawal.yaml", "summary: [unclosed\n")
    repo.commit("a malformed record lands")
    repo.checkout("repair", create=True)
    repo.add_record("withdrawal", **_claim())

    assert _errors(repo) == []


def test_the_release_that_carries_a_claim_passes_its_own_check(repo: SubstrateRepo) -> None:
    """Whether a major has shipped is read from before the change, not from its own tag."""
    _land(repo, "withdrawal", **_claim())
    repo.tag_release("4.0", dt.date(2026, 2, 1))

    assert run_check(repo.root, base="main~1", head="v4.0.0").errors == []


def test_the_declaration_is_read_from_the_revision_asked_about(repo: SubstrateRepo) -> None:
    _land(repo, "withdrawal", **_claim())
    repo.delete(MAJOR_RELEASES)

    assert run_check(repo.root, base="main~1", head="main").errors == []
    assert release_status(repo.root, "main").record_errors == []
    (error,) = release_status(repo.root).record_errors
    assert "does not declare" in error


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda d: d[0].pop("deprecation_waived"), "'deprecation_waived' is a required property"),
        (lambda d: d[0].update(deprecation_waived="no"), "'no' is not of type 'boolean'"),
        (lambda d: d[0].update(announced=[]), "0/announced: "),
        (lambda d: d[0].update(version="4.1.0"), "'4.1.0' does not match"),
        (lambda d: d[1].update(version=WAIVED), "a version is declared more than once"),
    ],
    ids=["no-waiver-stated", "waiver-not-boolean", "not-announced", "not-a-major", "duplicate"],
)
def test_a_malformed_list_is_refused(
    repo: SubstrateRepo, edit: Callable[[Any], Any], message: str
) -> None:
    repo.edit_yaml(MAJOR_RELEASES, edit)

    (error,) = _errors(repo)

    assert error.startswith(f"{MAJOR_RELEASES}: ")
    assert message in error
    assert release_status(repo.root).record_errors == [error]


def test_a_list_that_is_not_yaml_is_refused(repo: SubstrateRepo) -> None:
    repo.write_text(MAJOR_RELEASES, "- version: [4.0.0\n")

    (error,) = _errors(repo)

    assert error.startswith(f"{MAJOR_RELEASES}: not valid YAML")


def test_the_list_may_be_added_beside_the_records(tmp_path: Path) -> None:
    """It is the one YAML file there that is not a record; any other is a misplaced one."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.checkout("feature", create=True)
    repo.write_yaml(MAJOR_RELEASES, DECLARED)
    assert _errors(repo) == []

    misnamed = MAJOR_RELEASES.replace(".yaml", ".yml")
    repo.write_yaml(misnamed, DECLARED)
    (error,) = _errors(repo)
    assert error.startswith(f"{misnamed}: nothing reads a record here")


def test_the_committed_list() -> None:
    """One major release is declared, and no committed record names another."""
    changes = REAL_SUBSTRATE / "changes"
    declared = yaml.safe_load((changes / "major_releases.yaml").read_text(encoding="utf-8"))
    schema = json.loads((changes / "major_releases.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.Draft202012Validator(schema).validate(declared)
    assert [(entry["version"], entry["deprecation_waived"]) for entry in declared] == [
        (WAIVED, True)
    ]

    records = [yaml.safe_load(p.read_text("utf-8")) for p in (changes / "records").glob("*.yaml")]
    assert records
    assert {r["major_release"] for r in records if "major_release" in r} <= {WAIVED}


@pytest.mark.parametrize(
    ("fields", "at", "keyword"),
    [
        ({"classification": "patch"}, "classification", "const"),
        ({"major_release": "4.0"}, "major_release", "pattern"),
        ({"major_release": "4.1.0"}, "major_release", "pattern"),
    ],
    ids=["patch", "no-patch-number", "not-a-major"],
)
def test_a_record_names_a_major_release_only_on_a_minor(
    fields: dict[str, Any], at: str, keyword: str
) -> None:
    path = REAL_SUBSTRATE / "changes" / "change_record.schema.json"
    validator = jsonschema.Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))
    record = {**ORDINARY_MINOR, "major_release": WAIVED}
    assert list(validator.iter_errors(record)) == []

    errors = validator.iter_errors({**record, **fields})

    assert (at, keyword) in {("/".join(map(str, e.absolute_path)), e.validator) for e in errors}


# ---------------------------------------------------------------------------
# Releasing
# ---------------------------------------------------------------------------


def test_a_carried_record_makes_no_minor_due(repo: SubstrateRepo) -> None:
    _land(repo, "things-carry-a-size", **ORDINARY_MINOR)
    assert release_status(repo.root, "main").minor_due

    repo.tag_release("1.1", dt.date(2026, 2, 1))
    _land(repo, "withdrawal", **_claim())

    status = release_status(repo.root, "main")
    assert list(status.records) == ["withdrawal.yaml"]
    assert not status.minor_due
    assert "withdrawal.yaml: minor, carried by 4.0.0" in status.render()
    assert "minor release due: no" in status.render()


@pytest.mark.parametrize("exemption", [CLAIM, None], ids=["claimed", "unclaimed"])
def test_a_minor_release_stops_before_the_major(
    repo: SubstrateRepo,
    exemption: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A change that needs no exemption, such as a capability, is carried all the same."""
    monkeypatch.setattr(source_ci, "evidence", lambda repository, commit: "CI passed on main")
    earlier = _land(repo, "things-carry-a-size", **ORDINARY_MINOR)
    _land(repo, "withdrawal", **_claim(exemption=exemption))
    origin = repo.root.parent / "owner" / "name.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(origin))
    repo.git("remote", "add", "origin", str(origin))
    repo.git("push", "-q", "origin", "main", "--tags")

    def release(*args: str) -> int:
        return main(["release", "--repo-root", str(repo.root), *args])

    assert release("--push") == 1
    refusal = capsys.readouterr().err
    assert "contains changes a declared major release carries" in refusal
    assert f"{RECORDS_DIR}/withdrawal.yaml ({WAIVED})" in refusal
    assert "things-carry-a-size" not in refusal
    assert repo.git("tag", "--list").stdout.split() == ["v1.0.0"]

    assert release("--major") == 0
    assert "withdrawal.yaml" in capsys.readouterr().out

    assert release("--ref", earlier, "--push") == 0
    assert repo.rev("v1.1.0^{commit}") == earlier
    assert "v1.1.0" in repo.git("ls-remote", "--tags", "origin").stdout
