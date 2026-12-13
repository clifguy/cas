"""Tests for the Dependabot alert triage script and its workflow.

The triage script polls open Dependabot alerts, keeps only the *actionable*
ones (a fix is published and the advisory is not on an accepted-risk
allowlist), and opens / updates / closes a single tracking issue. These tests
exercise the pure filter / format / decide logic directly and assert the
structural shape of the scheduled workflow and the allowlist file.

The I/O edge (GitHub API read, issue mutation) is intentionally thin and is
verified out-of-band via the workflow's manual dispatch; only the pure logic
is unit-tested here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from scripts.triage_dependabot_alerts import (
    ISSUE_FOOTER_MARKER,
    actionable_alerts,
    decide_action,
    format_issue_body,
    load_allowlist,
)

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "dependabot-triage.yml"
ALLOWLIST: Final[Path] = REPO_ROOT / ".github" / "dependabot-triage-allowlist.yml"


def _alert(
    *,
    ghsa: str = "GHSA-aaaa-bbbb-cccc",
    fixed: str | None = "1.2.3",
    severity: str = "high",
    state: str = "open",
    name: str = "examplepkg",
    ecosystem: str = "pip",
    number: int = 1,
    manifest_path: str = "uv.lock",
) -> dict[str, Any]:
    """Build a Dependabot alert dict in the shape the REST API returns.

    ``fixed=None`` models the no-published-fix shape (a null
    ``first_patched_version``) — the case the actionable filter must drop.
    """
    first_patched = {"identifier": fixed} if fixed is not None else None
    return {
        "number": number,
        "state": state,
        "html_url": f"https://github.com/o/r/security/dependabot/{number}",
        "dependency": {
            "package": {"ecosystem": ecosystem, "name": name},
            "manifest_path": manifest_path,
        },
        "security_advisory": {"ghsa_id": ghsa, "severity": severity},
        "security_vulnerability": {
            "severity": severity,
            "vulnerable_version_range": "< 1.2.3",
            "first_patched_version": first_patched,
        },
    }


# --- actionable_alerts ------------------------------------------------------


def test_actionable_includes_open_fixable_not_allowlisted() -> None:
    """A1: open + has-fix + not allowlisted is the actionable case."""
    alerts = [_alert(ghsa="GHSA-1", fixed="1.2.3")]
    assert len(actionable_alerts(alerts, set())) == 1


def test_actionable_excludes_no_fix() -> None:
    """A2: an open alert with no published fix (the torch shape) is dropped."""
    alerts = [_alert(ghsa="GHSA-nofix", fixed=None)]
    assert actionable_alerts(alerts, set()) == []


def test_actionable_excludes_allowlisted() -> None:
    """A3: an otherwise-actionable alert with the accepted identity is dropped."""
    alerts = [_alert(ghsa="GHSA-skip", fixed="2.0.0")]
    assert actionable_alerts(alerts, {("GHSA-skip", "pip", "examplepkg", "uv.lock")}) == []


def test_actionable_excludes_non_open() -> None:
    """A4: a non-open (dismissed/fixed) alert is dropped even with a fix."""
    alerts = [_alert(ghsa="GHSA-done", fixed="1.0.0", state="fixed")]
    assert actionable_alerts(alerts, set()) == []


def test_actionable_retains_all_actionable() -> None:
    """A5: every actionable alert survives the filter."""
    alerts = [_alert(ghsa=f"GHSA-{i}", number=i, name=f"pkg{i}") for i in range(3)]
    assert len(actionable_alerts(alerts, set())) == 3


# --- format_issue_body ------------------------------------------------------


def test_format_body_contains_fields_and_marker() -> None:
    """F1: the body surfaces package, severity, fix version, and the marker."""
    actionable = actionable_alerts(
        [_alert(name="starlette", severity="high", fixed="1.3.1", ghsa="GHSA-x")],
        set(),
    )
    body = format_issue_body(actionable)
    assert "starlette" in body
    assert "high" in body.lower()
    assert "1.3.1" in body
    assert ISSUE_FOOTER_MARKER in body


def test_format_body_stable_order_by_severity() -> None:
    """F2: ordering is deterministic regardless of input order (no churn)."""
    a = _alert(name="zlib", severity="low", ghsa="GHSA-z", number=1)
    b = _alert(name="alpha", severity="critical", ghsa="GHSA-a", number=2)
    c = _alert(name="mid", severity="high", ghsa="GHSA-m", number=3)
    body1 = format_issue_body(actionable_alerts([a, b, c], set()))
    body2 = format_issue_body(actionable_alerts([c, a, b], set()))
    assert body1 == body2
    assert body1.index("alpha") < body1.index("mid") < body1.index("zlib")


# --- decide_action ----------------------------------------------------------


@pytest.mark.parametrize(
    "n_actionable,existing_issue,expected",
    [
        (1, None, "open"),
        (1, 42, "update"),
        (0, 42, "close"),
        (0, None, "noop"),
    ],
    ids=["open", "update", "close", "noop"],
)
def test_decide_action(n_actionable: int, existing_issue: int | None, expected: str) -> None:
    """D1-D4: the open/update/close/noop decision matrix."""
    actionable = [_alert(ghsa=f"GHSA-{i}", number=i) for i in range(n_actionable)]
    assert decide_action(actionable, existing_issue) == expected


# --- load_allowlist ---------------------------------------------------------


def test_load_allowlist_parses_ghsa_ids(tmp_path: Path) -> None:
    """L1: the accepted list reduces to exact alert identities."""
    p = tmp_path / "allow.yml"
    p.write_text(
        yaml.safe_dump(
            {
                "accepted": [
                    {
                        "ghsa_id": "GHSA-1",
                        "reason": "r1",
                        "ecosystem": "pip",
                        "package": "pkg1",
                        "manifest_path": "uv.lock",
                    },
                    {
                        "ghsa_id": "GHSA-2",
                        "reason": "r2",
                        "ecosystem": "pip",
                        "package": "pkg2",
                        "manifest_path": "requirements/example/uv.lock",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    assert load_allowlist(p) == {
        ("GHSA-1", "pip", "pkg1", "uv.lock"),
        ("GHSA-2", "pip", "pkg2", "requirements/example/uv.lock"),
    }


def test_load_allowlist_missing_file_is_empty(tmp_path: Path) -> None:
    """L2: a missing allowlist file is an empty set, not an error."""
    assert load_allowlist(tmp_path / "nope.yml") == set()


def test_load_allowlist_empty_accepted(tmp_path: Path) -> None:
    """An empty accepted list reduces to an empty set."""
    p = tmp_path / "a.yml"
    p.write_text("accepted: []\n", encoding="utf-8")
    assert load_allowlist(p) == set()


# --- workflow + allowlist file structure ------------------------------------


def _on_block(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the workflow trigger mapping.

    PyYAML parses a bare ``on:`` key as the boolean ``True`` under YAML 1.1
    rules, so the trigger block is keyed by ``True`` rather than ``"on"``.
    """
    block = workflow.get(True)
    if block is None:
        block = workflow.get("on")
    return block or {}


def test_workflow_has_schedule_and_dispatch() -> None:
    """W1: the workflow runs on a cron schedule and supports manual dispatch."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = _on_block(workflow)
    assert "workflow_dispatch" in on, "workflow must allow manual dispatch"
    schedule = on.get("schedule") or []
    assert any("cron" in entry for entry in schedule), "workflow must declare a cron schedule"


def test_workflow_least_privilege_permissions() -> None:
    """W2: least-privilege — contents:read everywhere; issues:write on the triage job only.

    The workflow-level block is inherited by every job that declares none, so
    the write scope lives on the one job that files the tracking issue.
    """
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    perms = workflow.get("permissions") or {}
    assert perms == {"contents": "read"}, "workflow-level permissions must be read-only"
    jobs = workflow.get("jobs") or {}
    assert jobs["triage"].get("permissions") == {"contents": "read", "issues": "write"}
    for name, job in jobs.items():
        if name == "triage":
            continue
        assert "permissions" not in job or job["permissions"] == {"contents": "read"}, name
    for scope in [perms, *(job.get("permissions") or {} for job in jobs.values())]:
        assert "id-token" not in scope, "no OIDC token needed"
        assert "security-events" not in scope, (
            "security-events does not grant Dependabot-alert read; do not request it"
        )


def test_workflow_references_pat_secret_and_script() -> None:
    """W3: the alerts read uses the PAT secret and invokes the triage module."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets.DEPENDABOT_ALERTS_TOKEN" in text, (
        "alerts read must use the fine-grained PAT secret"
    )
    assert "scripts.triage_dependabot_alerts" in text, (
        "workflow must invoke the triage script module"
    )


def test_allowlist_file_parses_with_accepted_list() -> None:
    """W4: the allowlist file exists and carries a list-valued accepted key."""
    data = yaml.safe_load(ALLOWLIST.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert isinstance(data.get("accepted"), list)


# --- committed allowlist contents -------------------------------------------

GHSA_ID_PATTERN: Final[str] = r"GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}"


def _accepted_entries() -> list[Any]:
    data = yaml.safe_load(ALLOWLIST.read_text(encoding="utf-8")) or {}
    return data.get("accepted") or []


def _entry_violations(entry: Any) -> list[str]:
    """Return every reason ``entry`` is not a well-formed accepted-risk record.

    An empty list means the entry is well formed. Two failure modes matter,
    and both fail *open* rather than loudly:

    - A malformed or misspelled ``ghsa_id`` can leave the real alert actionable
      while giving the impression that the advisory has been accepted.
    - The triage filter reads identity fields. The review checks require a
      recorded rationale for that suppression.
    """
    if not isinstance(entry, dict):
        return [f"accepted entry is not a mapping: {entry!r}"]

    violations: list[str] = []
    ghsa_id = entry.get("ghsa_id")
    if not (isinstance(ghsa_id, str) and re.fullmatch(GHSA_ID_PATTERN, ghsa_id)):
        violations.append(
            f"accepted entry `ghsa_id` must match {GHSA_ID_PATTERN!r}, got {ghsa_id!r}."
        )
    reason = entry.get("reason")
    if not (isinstance(reason, str) and reason.strip()):
        violations.append(f"accepted entry {ghsa_id!r} must carry a non-empty `reason`.")
    return violations


def test_allowlist_entries_are_well_formed() -> None:
    """W5: every committed accepted entry is an id plus a non-empty reason.

    Holds whatever the allowlist currently contains, including nothing. An
    empty ``accepted:`` list is the healthy steady state, reached whenever
    every deferred advisory has been remediated -- and it is the state that
    makes this check vacuous, which is why ``W6`` below proves the validator
    still has teeth for the next deferral.
    """
    for entry in _accepted_entries():
        violations = _entry_violations(entry)
        assert not violations, violations


@pytest.mark.parametrize(
    ("entry", "expect_valid"),
    [
        ({"ghsa_id": "GHSA-rrmf-rvhw-rf47", "reason": "deferred pending upstream fix"}, True),
        ({"ghsa_id": "GHSA-rrmf-rvhw-rf47"}, False),
        ({"ghsa_id": "GHSA-rrmf-rvhw-rf47", "reason": "   "}, False),
        ({"ghsa_id": "GHSA-nope", "reason": "malformed id"}, False),
        ({"reason": "no id at all"}, False),
        ("GHSA-rrmf-rvhw-rf47", False),
    ],
    ids=["well-formed", "no-reason", "blank-reason", "malformed-id", "no-id", "not-a-mapping"],
)
def test_allowlist_entry_validator_rejects_malformed(entry: Any, expect_valid: bool) -> None:
    """W6: the validator accepts the good entry shape and rejects each bad one.

    Anti-vacuity guard for W5. With the allowlist empty, W5 iterates nothing
    and passes regardless of what the validator does, so a regression that
    neutered the check would ride along undetected until the next deferral was
    added and silently accepted. Exercising the validator against synthetic
    inputs keeps it honest independent of what the committed file happens to
    contain, mirroring the detector tests in
    ``tests/test_collection_integrity.py``.

    Asserted in both directions: the well-formed entry must produce *no*
    violations, so a validator that simply rejected everything fails here
    rather than passing as maximally strict.
    """
    violations = _entry_violations(entry)
    assert bool(violations) is not expect_valid, (
        f"entry {entry!r}: expected valid={expect_valid}, got violations={violations}."
    )


# --- scope premise of the asteval acceptance ---------------------------------

# The accepted asteval advisories are justified by asteval reaching the repo
# only through the hash-locked Checkov install used by the CI IaC scan.
# A different dependency declaration changes the premises for that review,
# even though triage matches only the accepted manifest.
ASTEVAL_ADVISORIES: Final[frozenset[str]] = frozenset(
    {"GHSA-89v8-rhwq-hf77", "GHSA-9w56-46f6-3qhx"}
)
CHECKOV_REQUIREMENTS: Final[Path] = REPO_ROOT / "requirements" / "security" / "checkov" / "uv.lock"


def _python_dependency_manifests() -> list[Path]:
    """Every tracked Python dependency declaration: the project lock and
    metadata, each security-tool project and its lock, and any requirements
    input or compiled hashfile."""
    manifests = [REPO_ROOT / "uv.lock", REPO_ROOT / "pyproject.toml"]
    for pattern in ("uv.lock", "pyproject.toml", "*.txt", "*.in"):
        manifests += sorted((REPO_ROOT / "requirements").rglob(pattern))
    return manifests


def _names_asteval(path: Path) -> bool:
    return re.search(r"\basteval\b", path.read_text(encoding="utf-8"), re.IGNORECASE) is not None


def test_asteval_acceptance_premise_holds() -> None:
    """W7: while the asteval advisories are accepted, asteval is declared by
    the checkov lock and by no other Python dependency manifest.

    A runtime manifest naming asteval changes the exposure and calls for a
    new review. If the Checkov lock no longer declares asteval, retire the
    stale allowlist entries.
    """
    scopes = {
        identity for identity in load_allowlist(ALLOWLIST) if identity[0] in ASTEVAL_ADVISORIES
    }
    if not scopes:
        pytest.skip("no asteval advisory is accepted")
    assert all(
        identity[1:] == ("pip", "asteval", CHECKOV_REQUIREMENTS.relative_to(REPO_ROOT).as_posix())
        for identity in scopes
    ), f"The original asteval decisions cover the Checkov lock only: {scopes}."
    manifests = _python_dependency_manifests()
    assert REPO_ROOT / "uv.lock" in manifests and CHECKOV_REQUIREMENTS in manifests
    assert _names_asteval(CHECKOV_REQUIREMENTS), (
        f"{CHECKOV_REQUIREMENTS.relative_to(REPO_ROOT)} no longer declares asteval; "
        "remove the accepted asteval entries from the triage allowlist."
    )
    elsewhere = [
        str(path.relative_to(REPO_ROOT))
        for path in manifests
        if path != CHECKOV_REQUIREMENTS and _names_asteval(path)
    ]
    assert not elsewhere, (
        f"asteval is declared outside the checkov install ({elsewhere}); the accepted "
        "asteval advisories in the triage allowlist no longer cover that exposure."
    )


@pytest.mark.parametrize(
    "changed",
    [
        {},
        {"name": "second-package"},
        {"ecosystem": "npm"},
        {"manifest_path": "requirements/security/pip-audit/uv.lock"},
        {"manifest_path": "uv.lock"},
        {"manifest_path": ""},
        {"ghsa": "GHSA-1111-2222-3333"},
    ],
    ids=[
        "exact",
        "package",
        "ecosystem",
        "second-manifest",
        "project-lock",
        "no-manifest",
        "new-advisory",
    ],
)
def test_allowlist_matches_exact_alert_scope(tmp_path: Path, changed: dict[str, str]) -> None:
    args = {
        "ghsa": "GHSA-89v8-rhwq-hf77",
        "name": "asteval",
        "manifest_path": CHECKOV_REQUIREMENTS.relative_to(REPO_ROOT).as_posix(),
    }
    allowlist = tmp_path / "allowlist.yml"
    allowlist.write_text(
        yaml.safe_dump(
            {
                "accepted": [
                    {
                        "ghsa_id": args["ghsa"],
                        "ecosystem": "pip",
                        "package": args["name"],
                        "manifest_path": args["manifest_path"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    accepted = load_allowlist(allowlist)
    exact = _alert(**args)
    assert actionable_alerts([exact], accepted) == []
    if changed:
        alert = _alert(**(args | changed))
        assert actionable_alerts([alert], accepted) == [alert]


def test_no_published_fix_remains_nonactionable_outside_accepted_scope() -> None:
    alert = _alert(ghsa="GHSA-wj6h-64fc-37mp", name="ecdsa", fixed=None)
    assert actionable_alerts([alert], set()) == []
    alert["security_vulnerability"]["first_patched_version"] = {"identifier": "2.0.0"}
    assert actionable_alerts([alert], set()) == [alert]


def test_duplicate_allowlist_keys_do_not_erase_decisions(tmp_path: Path) -> None:
    p = tmp_path / "allowlist.yml"
    p.write_text("accepted: [{ghsa_id: GHSA-1}]\naccepted: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate.*accepted"):
        load_allowlist(p)
