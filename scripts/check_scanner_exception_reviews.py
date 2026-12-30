"""Validate scanner exception decisions using only repository files."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from scripts.triage_dependabot_alerts import (
    ALLOWLIST_IDENTITY_FIELDS,
    load_scanner_yaml,
    unique_mapping,
)

REPO = Path(__file__).resolve().parents[1]
BASELINE_PATH = "infra/checkov-baseline.json"
CHECKOV_REVIEW_PATH = "infra/checkov-exception-reviews.yml"
DEPENDABOT_PATH = ".github/dependabot-triage-allowlist.yml"
TRIVY_PATH = ".trivyignore.yaml"
CHECKOV_FIELDS = ("file", "resource", "check_id")
# The original approval covered just these advisories. The Checkov lock
# moved into its own uv project without changing the accepted exposure.
ASTEVAL_DECISION = "9355521701490e8f51172898a5866480527b85c3"
ASTEVAL_ADVISORIES = frozenset({"GHSA-89v8-rhwq-hf77", "GHSA-9w56-46f6-3qhx"})
# Historical decision boundaries, independent of the mutable accepted lists.
# Subsets allow retirement without extending a decision to a different target.
VAULT = "Microsoft.KeyVault/vaults.[variables('kvName')]"
CHECKOV_BASELINE_DECISION = "5b7416058d3df0431d14580f80b16fa4879d7be3"
PURGE_DECISION = "54d8e15d275d0c13f302bc964128de75f2463559"
FOUNDRY_NETWORK_DECISION = "8ae6a9a150c5c5c4204db6bcbe1f74139fc098f4"
DECISION_SCOPES = {
    CHECKOV_BASELINE_DECISION: {
        (resource, f"CKV_AZURE_{number}")
        for resource, numbers in (
            ("Microsoft.ApiManagement/service.[variables('apimName')]", (107, 174)),
            ("Microsoft.ContainerRegistry/registries.[variables('acrName')]", (139, 163, 166)),
            (VAULT, (109, 189, 42)),
        )
        for number in numbers
    },
    PURGE_DECISION: {(VAULT, "CKV_AZURE_110")},
    FOUNDRY_NETWORK_DECISION: {
        ("Microsoft.CognitiveServices/accounts.[variables('accountName')]", "CKV_AZURE_134")
    },
    ASTEVAL_DECISION: {
        (ghsa, "pip", "asteval", "requirements/security/checkov/uv.lock")
        for ghsa in ASTEVAL_ADVISORIES
    },
}
MAX_REVIEW_DAYS = 90
REVIEW_OWNER = "CAS repository owner"


def _entries(data: Any, field: str) -> list[dict[str, Any]]:
    entries = data.get(field) if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError(f"`{field}` must be a list of mappings (use [] when empty)")
    return entries


def _text(record: dict[str, Any], field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"`{field}` must be non-empty text")
    return value


def _date(value: Any, field: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(f"`{field}` must be a valid YYYY-MM-DD date")


def _decision(record: dict[str, Any], identity: tuple[str, ...]) -> None:
    if _text(record, "owner") != REVIEW_OWNER:
        raise ValueError(f"`owner` must be {REVIEW_OWNER}")
    if not re.fullmatch(r"[0-9a-f]{7,40}", _text(record, "decision_ref")):
        raise ValueError("`decision_ref` must identify the Git decision commit")

    for commit, scopes in DECISION_SCOPES.items():
        if commit.startswith(record["decision_ref"]) and identity not in scopes:
            raise ValueError("decision_ref does not cover this scope; review separately")


def _review_window(record: dict[str, Any], today: date, due_field: str) -> None:
    reviewed = _date(record.get("reviewed_on"), "reviewed_on")
    due = _date(record.get(due_field), due_field)
    if reviewed > today:
        raise ValueError("`reviewed_on` is in the future")
    if not 0 <= (due - reviewed).days <= MAX_REVIEW_DAYS:
        raise ValueError(f"`{due_field}` must be within {MAX_REVIEW_DAYS} days of `reviewed_on`")
    if today > due:
        raise ValueError(f"review overdue on {due}; renew or retire the exception")


def _review(record: dict[str, Any], today: date, identity: tuple[str, ...]) -> None:
    _text(record, "reason")
    _text(record, "revisit_when")
    _decision(record, identity)
    _review_window(record, today, "review_due")


def _checkov_baseline(root: Path) -> Counter[tuple[str, str, str]]:
    try:
        data = json.loads(
            (root / BASELINE_PATH).read_text(encoding="utf-8"), object_pairs_hook=unique_mapping
        )
    except ValueError as exc:
        raise ValueError(f"{BASELINE_PATH}: {exc}") from exc
    keys: Counter[tuple[str, str, str]] = Counter()
    for entry in _entries(data, "failed_checks"):
        file = _text(entry, "file")
        # Checkov matches resource/check alone, regardless of the baseline file name.
        if file != "/main.json":
            raise ValueError(f"{BASELINE_PATH}: expected compiled template /main.json, got {file}")
        for finding in _entries(entry, "findings"):
            resource = _text(finding, "resource")
            checks = finding.get("check_ids")
            if not isinstance(checks, list) or not all(
                isinstance(check, str) and check.strip() for check in checks
            ):
                raise ValueError(f"{file} / {resource}: `check_ids` must be a list of check IDs")
            keys.update((file, resource, check) for check in checks)
    return keys


def _checkov(root: Path, today: date, errors: list[str]) -> int:
    baseline = _checkov_baseline(root)
    data = load_scanner_yaml(root / CHECKOV_REVIEW_PATH)
    reviews: Counter[tuple[str, ...]] = Counter()
    for index, record in enumerate(_entries(data, "accepted"), start=1):
        context = f"{CHECKOV_REVIEW_PATH} entry {index}"
        try:
            key = tuple(_text(record, field) for field in CHECKOV_FIELDS)
            reviews[key] += 1
            context += f" ({' / '.join(key)})"
            _review(record, today, key[1:])
        except ValueError as exc:
            errors.append(f"{context}: {exc}")

    for name, counts in ((BASELINE_PATH, baseline), (CHECKOV_REVIEW_PATH, reviews)):
        for key, count in sorted(counts.items()):
            if count > 1:
                errors.append(f"{name}: duplicate Checkov identity {' / '.join(key)}")
    for key in sorted(baseline.keys() - reviews.keys()):
        errors.append(f"{CHECKOV_REVIEW_PATH}: missing Checkov review for {' / '.join(key)}")
    for key in sorted(reviews.keys() - baseline.keys()):
        errors.append(f"{CHECKOV_REVIEW_PATH}: orphaned Checkov review for {' / '.join(key)}")
    return baseline.total()


def _manifest_packages(root: Path, manifest_path: str) -> set[str]:
    path = Path(manifest_path)
    if (
        path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != manifest_path
        or path.name != "uv.lock"
        or not (root / path).resolve().is_relative_to(root)
    ):
        raise ValueError("`manifest_path` must name a repository-relative uv.lock")
    try:
        data = tomllib.loads((root / path).read_text(encoding="utf-8"))
        return {_text(package, "name") for package in _entries(data, "package")}
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid `manifest_path` {manifest_path}: {exc}") from exc


def _dependabot(root: Path, today: date, errors: list[str]) -> int:
    data = load_scanner_yaml(root / DEPENDABOT_PATH)
    entries = _entries(data, "accepted")
    seen: set[str] = set()
    for index, record in enumerate(entries, start=1):
        context = f"{DEPENDABOT_PATH} Dependabot entry {index}"
        try:
            ghsa, ecosystem, package, manifest = (
                _text(record, field) for field in ALLOWLIST_IDENTITY_FIELDS
            )
            context += f" ({ghsa} / {ecosystem} / {package} / {manifest})"
            if not re.fullmatch(r"GHSA-(?:[a-z0-9]{4}-){2}[a-z0-9]{4}", ghsa):
                raise ValueError("`ghsa_id` must be a GitHub advisory ID")
            if ghsa in seen:
                raise ValueError("duplicate Dependabot advisory review")
            seen.add(ghsa)
            if ecosystem != "pip":
                raise ValueError("`ecosystem` must be pip for a uv.lock acceptance")
            if package not in _manifest_packages(root, manifest):
                raise ValueError(
                    "orphaned Dependabot review: `package` is absent from the manifest"
                )
            _review(record, today, (ghsa, ecosystem, package, manifest))
        except ValueError as exc:
            errors.append(f"{context}: {exc}")
    return len(entries)


def _trivy(root: Path, today: date, errors: list[str]) -> int:
    data = load_scanner_yaml(root / TRIVY_PATH)
    entries = _entries(data, "vulnerabilities")
    seen: set[str] = set()
    for index, record in enumerate(entries, start=1):
        context = f"{TRIVY_PATH} entry {index}"
        try:
            vulnerability = _text(record, "id")
            context += f" ({vulnerability})"
            if vulnerability in seen:
                raise ValueError("duplicate Trivy vulnerability review")
            seen.add(vulnerability)
            _text(record, "statement")
            _decision(record, (vulnerability,))
            if "review_due" in record:
                raise ValueError("use native `expired_at` as the review deadline")
            # Trivy decodes a quoted date as a timestamp and expects a time component.
            if type(record.get("expired_at")) is not date:
                raise ValueError("`expired_at` must be an unquoted YYYY-MM-DD date")
            _review_window(record, today, "expired_at")
        except ValueError as exc:
            errors.append(f"{context}: {exc}")
    return len(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO, help="repository root")
    parser.add_argument("--today", help="UTC review date in YYYY-MM-DD format (defaults to today)")
    args = parser.parse_args(argv)
    try:
        today = _date(args.today, "--today") if args.today is not None else datetime.now(UTC).date()
    except ValueError as exc:
        parser.error(str(exc))

    errors: list[str] = []
    counts: list[str] = []
    root = args.root.resolve()
    for name, validate in (("Checkov", _checkov), ("Dependabot", _dependabot), ("Trivy", _trivy)):
        try:
            counts.append(f"{validate(root, today, errors)} {name}")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"{name} exception configuration: {exc}")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Scanner exception reviews valid on {today}: {', '.join(counts)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
