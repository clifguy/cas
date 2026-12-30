"""Exercise the offline gate with native scanner files and review records."""

import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
MANIFEST = "requirements/security/checkov/uv.lock"
CHECKOV_ID = {
    "file": "/main.json",
    "resource": "Example/service.example",
    "check_id": "CKV_AZURE_42",
}
GHSA = "GHSA-89v8-rhwq-hf77"

DECISION = {
    "owner": "CAS repository owner",
    "reviewed_on": "2026-12-12",
    "review_due": "2027-03-12",
    "decision_ref": "abcd7890",
    "reason": "Test acceptance rationale.",
    "revisit_when": "When the underlying change becomes possible.",
}


@pytest.fixture
def files(tmp_path: Path) -> dict[str, Any]:
    return {
        "root": tmp_path,
        "baseline": [
            {
                "file": CHECKOV_ID["file"],
                "findings": [
                    {"resource": CHECKOV_ID["resource"], "check_ids": [CHECKOV_ID["check_id"]]}
                ],
            }
        ],
        "checkov": [{**CHECKOV_ID, **DECISION}],
        "dependabot": [
            {
                "ghsa_id": GHSA,
                "ecosystem": "pip",
                "package": "asteval",
                "manifest_path": MANIFEST,
                **DECISION,
            }
        ],
        "lock": '[[package]]\nname = "asteval"\n',
        "trivy": [],
    }


def _run(files: dict[str, Any], today: str = "2027-03-12") -> subprocess.CompletedProcess[str]:
    root = files["root"]
    for relative, content in {
        "infra/checkov-baseline.json": json.dumps({"failed_checks": files["baseline"]}),
        "infra/checkov-exception-reviews.yml": yaml.safe_dump({"accepted": files["checkov"]}),
        ".github/dependabot-triage-allowlist.yml": yaml.safe_dump(
            {"accepted": files["dependabot"]}
        ),
        ".trivyignore.yaml": yaml.safe_dump({"vulnerabilities": files["trivy"]}),
        MANIFEST: files["lock"],
    }.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return _invoke(root, today)


def _invoke(root: Path, today: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.check_scanner_exception_reviews",
            "--root",
            str(root),
            "--today",
            today,
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("today", "expired"),
    [("2027-03-11", False), ("2027-03-12", False), ("2027-03-13", True)],
    ids=["before", "due-day-inclusive", "overdue"],
)
def test_review_deadline(files: dict[str, Any], today: str, expired: bool) -> None:
    result = _run(files, today)
    if expired:
        assert result.returncode == 1
        assert "CKV_AZURE_42" in result.stderr and GHSA in result.stderr
        assert result.stderr.count("overdue on 2027-03-12") == 2
        assert "renew or retire" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "1 Checkov, 1 Dependabot, 0 Trivy" in result.stdout


def test_explicit_renewal(files: dict[str, Any]) -> None:
    update = {"reviewed_on": "2027-03-13", "review_due": "2027-06-11", "decision_ref": "abcdef12"}
    files["checkov"][0].update(update)
    files["dependabot"][0].update(update)
    result = _run(files, "2027-03-13")
    assert result.returncode == 0, result.stderr
    assert "1 Checkov, 1 Dependabot, 0 Trivy" in result.stdout


@pytest.mark.parametrize("key", ["file", "resource", "check_id"])
def test_changed_checkov_scope(files: dict[str, Any], key: str) -> None:
    original = files["checkov"][0][key]
    files["checkov"][0][key] = original + "-changed"
    result = _run(files)
    assert result.returncode == 1
    assert "missing Checkov review" in result.stderr and original in result.stderr
    assert "orphaned Checkov review" in result.stderr and original + "-changed" in result.stderr


@pytest.mark.parametrize("source", ["checkov", "baseline", "dependabot"])
def test_duplicate_decision_or_baseline_identity(files: dict[str, Any], source: str) -> None:
    files[source].append(files[source][0])
    result = _run(files)
    assert result.returncode == 1
    assert "duplicate" in result.stderr
    assert (GHSA if source == "dependabot" else "CKV_AZURE_42") in result.stderr


@pytest.mark.parametrize("source", ["checkov", "dependabot"])
@pytest.mark.parametrize("field", list(DECISION))
def test_requires_review_metadata(files: dict[str, Any], source: str, field: str) -> None:
    del files[source][0][field]
    result = _run(files)
    assert result.returncode == 1
    assert (
        field in result.stderr
        and (GHSA if source == "dependabot" else "CKV_AZURE_42") in result.stderr
    )


@pytest.mark.parametrize(
    ("field", "value", "diagnostic"),
    [
        ("reviewed_on", "2027-03-13", "future"),
        ("review_due", "2027-03-13", "90 days"),
        ("decision_ref", "latest", "Git"),
        ("owner", "Some team", "CAS repository owner"),
    ],
)
def test_rejects_invalid_renewal(
    files: dict[str, Any], field: str, value: str, diagnostic: str
) -> None:
    files["checkov"][0][field] = value
    result = _run(files)
    assert result.returncode == 1
    assert diagnostic in result.stderr and "CKV_AZURE_42" in result.stderr


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ghsa_id", ""),
        ("ecosystem", "npm"),
        ("package", "some-other-package"),
        ("manifest_path", "uv.lock"),
    ],
)
def test_rejects_invalid_dependabot_scope(files: dict[str, Any], field: str, value: str) -> None:
    files["dependabot"][0][field] = value
    result = _run(files)
    assert result.returncode == 1
    assert field in result.stderr and "Dependabot" in result.stderr


def test_orphaned_dependabot_decision(files: dict[str, Any]) -> None:
    files["lock"] = '[[package]]\nname = "checkov"\n'
    result = _run(files)
    assert result.returncode == 1
    assert "orphaned Dependabot review" in result.stderr and GHSA in result.stderr
    assert "asteval" in result.stderr and MANIFEST in result.stderr


def test_all_empty_is_valid(files: dict[str, Any]) -> None:
    for source in ("baseline", "checkov", "dependabot", "trivy"):
        files[source] = []
    result = _run(files, "2027-03-13")
    assert result.returncode == 0, result.stderr
    assert "0 Checkov, 0 Dependabot, 0 Trivy" in result.stdout


@pytest.mark.parametrize(
    ("field", "diagnostic"),
    [
        (None, None),
        ("statement", "statement"),
        ("expired_at", "expired_at"),
        ("owner", "owner"),
        ("reviewed_on", "reviewed_on"),
        ("decision_ref", "decision_ref"),
        ("review_due", "expired_at"),
    ],
    ids=[
        "native-entry",
        "missing-statement",
        "missing-expiry",
        "missing-owner",
        "missing-reviewed-on",
        "missing-ref",
        "duplicate-deadline",
    ],
)
def test_trivy_uses_native_expiry(
    files: dict[str, Any], field: str | None, diagnostic: str | None
) -> None:
    entry = {
        "id": "CVE-2026-0001",
        "statement": "Example rationale.",
        "expired_at": date(2027, 3, 12),
        "reviewed_on": "2026-12-12",
        "owner": "CAS repository owner",
        "decision_ref": "abcdef12",
    }
    if field == "review_due":
        entry[field] = "2027-03-12"
    elif field:
        del entry[field]
    files["trivy"] = [entry]
    result = _run(files)
    if diagnostic:
        assert result.returncode == 1
        assert diagnostic in result.stderr and "CVE-2026-0001" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "1 Checkov, 1 Dependabot, 1 Trivy" in result.stdout


@pytest.mark.parametrize(
    ("expiry", "owner", "diagnostic"),
    [
        ("2027-02-30", "CAS repository owner", "expired_at"),
        ("2027-03-12", "CAS repository owner", "unquoted"),
        (date(2027, 3, 11), "CAS repository owner", "overdue on 2027-03-11"),
        (date(2027, 3, 13), "CAS repository owner", "90 days"),
        (date(2027, 3, 12), "Some team", "CAS repository owner"),
    ],
)
def test_rejects_invalid_or_overdue_native_trivy_expiry(
    files: dict[str, Any],
    expiry: date | str,
    owner: str,
    diagnostic: str,
) -> None:
    files["trivy"] = [
        {
            "id": "CVE-2026-0001",
            "statement": "Example rationale.",
            "expired_at": expiry,
            "reviewed_on": "2026-12-12",
            "owner": owner,
            "decision_ref": "abcdef12",
        }
    ]
    result = _run(files)
    assert result.returncode == 1
    assert diagnostic in result.stderr and "CVE-2026-0001" in result.stderr


def test_dependabot_duplicate_advisory_cannot_gain_a_second_manifest(files: dict[str, Any]) -> None:
    second = files["root"] / "uv.lock"
    second.write_text(files["lock"], encoding="utf-8")
    primary = files["dependabot"][0]
    alternate = {**primary, "manifest_path": "uv.lock"}
    files["dependabot"] = [alternate]
    result = _run(files)
    assert result.returncode == 0, result.stderr
    files["dependabot"] = [primary, alternate]
    result = _run(files)
    assert result.returncode == 1
    assert "duplicate" in result.stderr and GHSA in result.stderr and "uv.lock" in result.stderr


def test_required_ci_and_scheduled_security_invoke_the_gate() -> None:
    def workflow(name: str) -> dict[str, Any]:
        return yaml.safe_load((REPO / ".github" / "workflows" / name).read_text(encoding="utf-8"))

    module = "-m scripts.check_scanner_exception_reviews"
    ci_job = workflow("ci.yml")["jobs"]["test-shard"]
    assert "if" not in ci_job and "continue-on-error" not in ci_job
    ci_step = next(
        step for step in ci_job["steps"] if step.get("run") == f".venv/bin/python {module}"
    )
    assert "if" not in ci_step and "continue-on-error" not in ci_step

    security = workflow("security.yml")
    assert security[True]["schedule"]
    job = security["jobs"]["iac-scan"]
    assert "if" not in job and "continue-on-error" not in job
    setup, scan, review = (
        next(i for i, step in enumerate(job["steps"]) if predicate(step))
        for predicate in (
            lambda step: step.get("id") == "checkov_env",
            lambda step: any(
                line.startswith('"${RUNNER_TEMP}/checkov/bin/checkov"')
                for line in step.get("run", "").splitlines()
            ),
            lambda step: step.get("run") == f'"${{RUNNER_TEMP}}/checkov/bin/python" {module}',
        )
    )
    assert setup < scan < review
    for index in (setup, scan, review):
        assert "continue-on-error" not in job["steps"][index]
    assert "if" not in job["steps"][setup] and "if" not in job["steps"][scan]
    assert (
        job["steps"][review]["if"]
        == "${{ !cancelled() && steps.checkov_env.outcome == 'success' }}"
    )


def test_paired_baseline_rename_cannot_retarget_the_compiled_template(
    files: dict[str, Any],
) -> None:
    files["baseline"][0]["file"] = files["checkov"][0]["file"] = "/retired.json"
    result = _run(files)
    assert result.returncode == 1
    assert "/retired.json" in result.stderr and "/main.json" in result.stderr


@pytest.mark.parametrize(
    "reference", ["9355521", "93555217", "9355521701490e8f51172898a5866480527b85c3"]
)
@pytest.mark.parametrize("change", ["ghsa_id", "package", "manifest_path", "both"])
def test_original_decision_cannot_transfer(
    files: dict[str, Any], reference: str, change: str
) -> None:
    entry = files["dependabot"][0]
    entry["decision_ref"] = reference
    files["lock"] += '[[package]]\nname = "ecdsa"\n'
    assert _run(files).returncode == 0
    if change in ("ghsa_id", "both"):
        entry["ghsa_id"] = "GHSA-wj6h-64fc-37mp"
    if change in ("package", "both"):
        entry["package"] = "ecdsa"
    if change == "manifest_path":
        entry["manifest_path"] = "uv.lock"
        (files["root"] / "uv.lock").write_text(files["lock"], encoding="utf-8")
    result = _run(files)
    assert result.returncode == 1
    assert "decision_ref" in result.stderr and entry["ghsa_id"] in result.stderr
    entry.update(decision_ref="abcdef12", reason="Separate review for this dependency scope.")
    assert _run(files).returncode == 0


@pytest.mark.parametrize(
    ("resource", "check", "reference"),
    [
        (
            "Microsoft.ContainerRegistry/registries.[variables('acrName')]",
            "CKV_AZURE_139",
            "5b741605",
        ),
        ("Microsoft.KeyVault/vaults.[variables('kvName')]", "CKV_AZURE_110", "54d8e15d"),
        (
            "Microsoft.CognitiveServices/accounts.[variables('accountName')]",
            "CKV_AZURE_134",
            "8ae6a9a1",
        ),
    ],
)
@pytest.mark.parametrize("field", ["resource", "check_id"])
def test_checkov_decision_is_scoped(
    files: dict[str, Any], resource: str, check: str, reference: str, field: str
) -> None:
    decision = files["checkov"][0]
    finding = files["baseline"][0]["findings"][0]
    decision.update(resource=resource, check_id=check, decision_ref=reference)
    finding.update(resource=resource, check_ids=[check])
    assert _run(files).returncode == 0
    decision[field] += "-replacement"
    finding.update(resource=decision["resource"], check_ids=[decision["check_id"]])
    result = _run(files)
    assert result.returncode == 1 and "decision_ref" in result.stderr
    decision.update(decision_ref="abcd0123", reason="Review for the replacement.")
    assert _run(files).returncode == 0


@pytest.mark.parametrize(
    ("path", "key"),
    [
        ("infra/checkov-baseline.json", "failed_checks"),
        ("infra/checkov-exception-reviews.yml", "accepted"),
        (".github/dependabot-triage-allowlist.yml", "accepted"),
        (".trivyignore.yaml", "vulnerabilities"),
    ],
)
def test_duplicate_keys_do_not_overwrite_scanner_inputs(
    files: dict[str, Any], path: str, key: str
) -> None:
    assert _run(files).returncode == 0
    source = files["root"] / path
    # Put the valid list last so a last-key-wins loader would pass.
    raw = source.read_text(encoding="utf-8")
    if path.endswith(".json"):
        raw = '{"failed_checks": [], ' + raw[1:]
    else:
        raw = f"{key}: []\n" + raw
    source.write_text(raw, encoding="utf-8")
    result = _invoke(files["root"], "2027-03-12")
    assert result.returncode == 1
    assert "duplicate" in result.stderr and key in result.stderr
    assert source.name in result.stderr


def test_nested_trivy_expiry_cannot_be_redefined(files: dict[str, Any]) -> None:
    files["trivy"] = [
        dict(
            id="CVE-2026-0001",
            statement="Example.",
            owner=DECISION["owner"],
            reviewed_on="2026-12-12",
            expired_at=date(2027, 3, 12),
            decision_ref="abcdef12",
        )
    ]
    assert _run(files).returncode == 0
    path = files["root"] / ".trivyignore.yaml"
    raw = path.read_text(encoding="utf-8").replace(
        "expired_at:", "expired_at: 2027-03-01\n  expired_at:"
    )
    path.write_text(raw, encoding="utf-8")
    result = _invoke(files["root"], "2027-03-12")
    assert result.returncode == 1 and "duplicate" in result.stderr and "expired_at" in result.stderr
