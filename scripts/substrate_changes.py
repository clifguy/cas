#!/usr/bin/env python3
"""Record, check, and release changes to the Formal Substrate (CAS-ADR-008).

CAS-ADR-008 makes every change a patch unless it crosses one of three minor
boundaries, and has each change record its own classification in a numberless
change record. A release is an annotated ``vMAJOR.MINOR.0`` tag and nothing
else: the records stay where their changes put them, and a record is released
once a release tag's tree contains it. This script is that machinery:

``check``
    The change-record gate. A change that touches a manifest-listed substrate
    file, either OpenAPI specification, or the MCP tool catalog must add a
    record under ``docs/fs/changes/records/``. Every record must validate
    against ``docs/fs/changes/change_record.schema.json``. The contract
    comparison in ``scripts/contract_diff.py`` runs over the change, and a
    ``patch`` claim fails against a minor-level finding unless the record
    carries the owner's ``detector_override``. A record is never deleted, and
    a released one is never edited: its tag's notes were written from it.

    A removal, narrowed input, or changed default must follow a deprecation of
    its target that a release after 3.0 published at least 30 days earlier, or
    claim an exemption. A deprecation the contract marks must be declared by a
    record, and one a record declares must be marked (CAS-ADR-008 clause 8). A
    deprecated value format or default is stated in prose instead: its
    declaration must name an element whose description states it, and a change
    that drops that statement withdraws the form, so a record must follow it.

    A record may name the major release that carries its change. That release must
    be declared in ``docs/fs/changes/major_releases.yaml`` and not yet released,
    and the ``declared-major-release`` exemption needs its declaration to waive
    deprecation. Every unreleased record is held to this, not only an added one,
    so a declaration cannot be withdrawn while a record relies on it. A landed
    record that names a major release goes on naming one.

``status``
    What is waiting to be released: the unreleased records, whether a minor
    release is due, and the contract comparison against the last release tag. A
    record a declared major release carries makes no minor release due.

``release``
    Tags a commit of the default branch that CI has tested as the next release.
    It prints the tag and its notes; ``--push`` creates and publishes the tag.
    Without ``--major`` it refuses a commit containing a change a declared major
    release carries.

**Where a release's contents are read.** The manifest's ``revision_history``
lists the releases made while a release was a change that folded its records. It
is closed. Every later release is read from its tag: the records its tree adds
to the previous release's, dated by the tag. A clone without those tags would
make released records look unreleased and deprecations look unpublished.
``release`` fetches them first. ``check`` and ``status`` read the tags the clone
has, and report an error when those do not reach the closed history's end; a
later tag a clone has not fetched cannot be seen from inside it.

**The base of a comparison.** ``check`` compares a change against its merge base
with the base revision, so the records and findings it reports are the change's
own. Given no base revision, it uses the branch the change was cut from, ``main``
or ``v4``. ``status`` and ``release`` compare against the last release tag, because
what they report is everything the next release publishes.

Usage::

    python -m scripts.substrate_changes check                    # working tree vs its own branch
    python -m scripts.substrate_changes check --base REF --head REF
    python -m scripts.substrate_changes check --format json
    python -m scripts.substrate_changes status
    python -m scripts.substrate_changes release [--ref REF] [--major] [--push]

``check`` exits 1 when the gate fails. ``release`` exits 1 when it refuses,
having created no tag.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import jsonschema
import yaml

from deploy import source_ci
from scripts.contract_diff import (
    CALLER_ADAPTATION,
    COMPOSITION_KEYS,
    DEPRECATION_REQUIRED_KINDS,
    Contract,
    Finding,
    canonical_shape,
    diff_contracts,
)

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]

SUBSTRATE_DIR: Final[str] = "docs/fs"
MANIFEST: Final[str] = "docs/fs/manifest.json"
CORE_SPEC: Final[str] = "docs/fs/sage/sage_core_api.openapi.yaml"
APP_SPEC: Final[str] = "docs/fs/cas_app_api.openapi.yaml"
SPEC_PATHS: Final[tuple[str, ...]] = (CORE_SPEC, APP_SPEC)
CATALOG_PATH: Final[str] = "docs/fs/sage/sage_mcp_tools.catalog.json"
CHANGES_PREFIX: Final[str] = "docs/fs/changes/"
RECORDS_DIR: Final[str] = f"{CHANGES_PREFIX}records"
RECORD_SCHEMA: Final[str] = "docs/fs/changes/change_record.schema.json"
MAJOR_RELEASES: Final[str] = "docs/fs/changes/major_releases.yaml"
MAJOR_RELEASES_SCHEMA: Final[str] = "docs/fs/changes/major_releases.schema.json"
# The exemption a declared major release's deprecation waiver grants.
MAJOR_RELEASE_EXEMPTION: Final[str] = "declared-major-release"

# Files the records directory holds that are not records.
_NON_RECORD_FILES: Final[frozenset[str]] = frozenset({".gitkeep"})
_RECORD_NAME: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.yaml$")

RELEASE_TAG_MATCH: Final[str] = "v*.*.0"
_RELEASE_TAG: Final[re.Pattern[str]] = re.compile(r"v(\d+)\.(\d+)\.0")
DEFAULT_BRANCH: Final[str] = "main"
# The branch a large version is assembled on before it reaches the default branch.
INTEGRATION_BRANCH: Final[str] = "v4"
CATEGORY_ORDER: Final[tuple[str, ...]] = ("capability", "caller-adaptation", "operator-adaptation")

# CAS-ADR-008 clause 8 binds the adaptations released after the production
# baseline, so deprecation history is read only from releases after it.
DEPRECATION_BASELINE: Final[str] = "3.0"
DEPRECATION_WINDOW: Final[dt.timedelta] = dt.timedelta(days=30)
# A deprecated value, value format or default is stated in its parameter's
# description, which the contract comparison does not read, so no mark is looked
# for. A value is addressed as ``.../enum/<value>``, the pointer its removal is
# reported at; a format, a class of values such as timestamps, as
# ``.../format/<name>``.
_VALUE_POINTER: Final[re.Pattern[str]] = re.compile(r"/default$|/enum/|/format/[^/]+$")
# The value deprecations whose withdrawal the comparison cannot see: a removed
# enum value is a finding, but a format or default lives in prose. Withdrawing
# one drops the deprecation from the description that stated it.
_PROSE_VALUE_POINTER: Final[re.Pattern[str]] = re.compile(r"/default$|/format/[^/]+$")
_FORMAT_SUFFIX: Final[re.Pattern[str]] = re.compile(r"/format/[^/]+$")
_COMPOSITIONS: Final[frozenset[str]] = COMPOSITION_KEYS
_DEPRECATION_STATEMENT: Final[re.Pattern[str]] = re.compile("deprecat", re.IGNORECASE)


class ReleaseRefused(RuntimeError):
    """The release command declined to act; no tag was created."""


class GitError(RuntimeError):
    """A git command failed."""


# ---------------------------------------------------------------------------
# Git and trees
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    # Paths are matched as text, so git must not escape their non-ASCII characters.
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def _git_ok(root: Path, *args: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    return result.returncode == 0


class _Tree:
    """Read access to the files of one revision, or of the working tree."""

    def read(self, rel: str) -> str | None:
        raise NotImplementedError

    def record_names(self) -> list[str]:
        raise NotImplementedError


class _RevisionTree(_Tree):
    def __init__(self, root: Path, revision: str) -> None:
        self.root = root
        self.revision = revision

    def read(self, rel: str) -> str | None:
        result = subprocess.run(
            ["git", "-C", str(self.root), "show", f"{self.revision}:{rel}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout if result.returncode == 0 else None

    def record_names(self) -> list[str]:
        listing = _git(self.root, "ls-tree", self.revision, f"{RECORDS_DIR}/")
        entries = (line.partition("\t") for line in listing.splitlines())
        names = (Path(path).name for meta, _, path in entries if meta.split()[1] == "blob")
        return sorted(name for name in names if name not in _NON_RECORD_FILES)


class _WorkingTree(_Tree):
    def __init__(self, root: Path) -> None:
        self.root = root

    def read(self, rel: str) -> str | None:
        path = self.root / rel
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def record_names(self) -> list[str]:
        directory = self.root / RECORDS_DIR
        if not directory.is_dir():
            return []
        return sorted(
            p.name for p in directory.iterdir() if p.is_file() and p.name not in _NON_RECORD_FILES
        )


def _tree(root: Path, revision: str | None) -> _Tree:
    return _WorkingTree(root) if revision is None else _RevisionTree(root, revision)


@dataclass(frozen=True)
class _Release:
    """One release and the change records it published."""

    version: str
    date: dt.date
    records: list[Any]


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _release_tags(root: Path, revision: str) -> list[str]:
    """Every release tag ``revision`` contains, oldest first."""
    listing = _git(root, "tag", "--merged", revision, "--list", RELEASE_TAG_MATCH).split()
    return sorted(
        (tag for tag in listing if _RELEASE_TAG.fullmatch(tag)), key=lambda t: _tag_version(t)
    )


def _tag_version(tag: str) -> tuple[int, int]:
    match = _RELEASE_TAG.fullmatch(tag)
    if match is None:
        raise GitError(f"{tag!r} is not a release tag")
    return int(match.group(1)), int(match.group(2))


def _tag_date(root: Path, tag: str) -> dt.date:
    """The day the release was tagged, in UTC."""
    stamp = _git(root, "for-each-ref", "--format=%(taggerdate:unix)", f"refs/tags/{tag}").strip()
    if not stamp:
        raise GitError(f"{tag} is not an annotated tag, so its release has no date")
    return dt.datetime.fromtimestamp(int(stamp), dt.UTC).date()


def _latest_release_tag(root: Path, revision: str, manifest: Mapping[str, Any] | None) -> str:
    """The newest release tag ``revision`` contains.

    The closed history names releases whose tags must be there, so their absence
    means this repository was fetched without its tags.
    """
    tags = _release_tags(root, revision)
    listed = [str(entry["release"]) for entry in release_entries(manifest)]
    newest_listed = max(listed, key=_version_tuple, default=None)
    if not tags or (
        newest_listed is not None and _tag_version(tags[-1]) < _version_tuple(newest_listed)
    ):
        wanted = f"v{newest_listed}.0" if newest_listed else "a release tag"
        raise GitError(
            f"{wanted} is not reachable from {revision}; fetch the repository's tags "
            "(git fetch --tags)"
        )
    return tags[-1]


def _releases(root: Path, revision: str, manifest: Mapping[str, Any] | None) -> list[_Release]:
    """Every release after the deprecation baseline that ``revision`` contains.

    A release the closed history lists has no record files at its tag, so its tag
    adds nothing to what its entry says.
    """
    _latest_release_tag(root, revision, manifest)
    baseline = _version_tuple(DEPRECATION_BASELINE)
    found = [
        _Release(
            str(entry["release"]),
            dt.date.fromisoformat(str(entry["date"])),
            list(entry.get("changes") or []),
        )
        for entry in release_entries(manifest)
        if _version_tuple(str(entry["release"])) > baseline
    ]
    published: set[str] = set()
    for tag in _release_tags(root, revision):
        version = "{}.{}".format(*_tag_version(tag))
        tree = _RevisionTree(root, tag)
        names = set(tree.record_names())
        if _tag_version(tag) > baseline:
            records = [
                yaml.safe_load(tree.read(f"{RECORDS_DIR}/{name}") or "")
                for name in sorted(names - published)
            ]
            found.append(_Release(version, _tag_date(root, tag), records))
        published |= names
    return found


# ---------------------------------------------------------------------------
# Manifest, records, contract
# ---------------------------------------------------------------------------


def release_entries(manifest: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    history = (manifest or {}).get("revision_history") or []
    return [entry for entry in history if isinstance(entry, dict) and "release" in entry]


def _listed(manifest: Mapping[str, Any] | None) -> set[str]:
    return {f"{SUBSTRATE_DIR}/{entry['path']}" for entry in (manifest or {}).get("schemas") or []}


def _load_json(tree: _Tree, rel: str) -> Any:
    text = tree.read(rel)
    return None if text is None else json.loads(text)


def _load_yaml(tree: _Tree, rel: str) -> Any:
    text = tree.read(rel)
    return None if text is None else yaml.safe_load(text)


def _load_contract(tree: _Tree) -> Contract:
    return Contract(
        sage_core_api=_load_yaml(tree, CORE_SPEC),
        cas_app_api=_load_yaml(tree, APP_SPEC),
        mcp_catalog=_load_json(tree, CATALOG_PATH),
    )


def _validator(tree: _Tree, schema: str = RECORD_SCHEMA) -> jsonschema.Draft202012Validator:
    text = tree.read(schema)
    if text is None:
        text = (REPO_ROOT / schema).read_text(encoding="utf-8")
    return jsonschema.Draft202012Validator(json.loads(text))


def _load_records(tree: _Tree) -> tuple[dict[str, Any], list[str]]:
    """Every record in a tree, by file name, and the errors that make any invalid."""
    validator = _validator(tree)
    records: dict[str, Any] = {}
    errors: list[str] = []
    for name in tree.record_names():
        rel = f"{RECORDS_DIR}/{name}"
        if not _RECORD_NAME.match(name):
            errors.append(f"{rel}: a record's file name is a kebab-case slug ending in .yaml")
        try:
            data = yaml.safe_load(tree.read(rel) or "")
        except yaml.YAMLError as exc:
            errors.append(f"{rel}: not valid YAML ({exc})")
            continue
        records[name] = data
        for error in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
            location = "/".join(str(part) for part in error.absolute_path) or "record"
            errors.append(f"{rel}: {location}: {error.message}")
    return records, errors


def _readable_record(tree: _Tree, rel: str) -> Any:
    """A record as a tree holds it, or ``None`` where it is not YAML."""
    try:
        return _load_yaml(tree, rel)
    except yaml.YAMLError:
        return None


def _load_major_releases(tree: _Tree) -> tuple[dict[str, Any], list[str]]:
    """The declared major releases in a tree, by version, and what makes the list invalid."""
    try:
        declared = _load_yaml(tree, MAJOR_RELEASES)
    except yaml.YAMLError as exc:
        return {}, [f"{MAJOR_RELEASES}: not valid YAML ({exc})"]
    if declared is None:
        return {}, []
    errors = [
        f"{MAJOR_RELEASES}: {'/'.join(map(str, e.absolute_path)) or 'list'}: {e.message}"
        for e in _validator(tree, MAJOR_RELEASES_SCHEMA).iter_errors(declared)
    ]
    if errors:
        return {}, sorted(errors)
    majors = {entry["version"]: entry for entry in declared}
    if len(majors) != len(declared):
        return {}, [f"{MAJOR_RELEASES}: a version is declared more than once"]
    return majors, []


def _carrying_major(record: Any) -> str | None:
    """The declared major release a record names as carrying its change."""
    named = record.get("major_release") if isinstance(record, Mapping) else None
    return named if isinstance(named, str) else None


def _major_release_errors(
    records: Mapping[str, Any], majors: Mapping[str, Any], latest_tag: str
) -> list[str]:
    """What is wrong with the major releases the unreleased ``records`` name or rely on."""
    errors: list[str] = []
    for name, record in sorted(records.items()):
        if not isinstance(record, Mapping):
            continue
        rel = f"{RECORDS_DIR}/{name}"
        exemption = record.get("exemption")
        kind = exemption.get("kind") if isinstance(exemption, Mapping) else None
        version = _carrying_major(record)
        if version is None:
            if kind == MAJOR_RELEASE_EXEMPTION:
                errors.append(
                    f"{rel}: claims the {MAJOR_RELEASE_EXEMPTION} exemption but names no "
                    "major_release"
                )
        elif version not in majors:
            errors.append(
                f"{rel}: names major release {version}, which {MAJOR_RELEASES} does not declare"
            )
        elif _version_tuple(version)[:2] <= _tag_version(latest_tag):
            errors.append(
                f"{rel}: names major release {version}, but {latest_tag} is already released; "
                "a declaration covers the one release it names"
            )
        elif majors[version]["deprecation_waived"]:
            if kind is not None and kind != MAJOR_RELEASE_EXEMPTION:
                errors.append(
                    f"{rel}: claims the {kind} exemption for a change major release {version} "
                    f"carries; that release waives deprecation, so claim {MAJOR_RELEASE_EXEMPTION}"
                )
        elif kind == MAJOR_RELEASE_EXEMPTION:
            errors.append(
                f"{rel}: claims the {MAJOR_RELEASE_EXEMPTION} exemption, but the declaration of "
                f"{version} does not waive deprecation"
            )
    return errors


def _categories(records: list[Any]) -> list[str]:
    named = {c for r in records if isinstance(r, dict) for c in r.get("category") or []}
    return [c for c in CATEGORY_ORDER if c in named]


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    """The gate's verdict on one change."""

    base: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    records_added: list[str] = field(default_factory=list)
    records: list[Any] = field(default_factory=list)
    classification: str = "patch"
    categories: list[str] = field(default_factory=list)

    def classification_line(self) -> str:
        if self.categories:
            return f"Release classification: {self.classification} ({', '.join(self.categories)})"
        return f"Release classification: {self.classification}"

    def to_json(self) -> dict[str, Any]:
        return {
            "base": self.base,
            "classification": self.classification,
            "categories": self.categories,
            "records": [
                {"path": path, "record": record}
                for path, record in zip(self.records_added, self.records, strict=True)
            ],
            "findings": [f.__dict__ for f in self.findings],
            "errors": self.errors,
            "warnings": self.warnings,
            "notes": self.notes,
        }

    def render(self) -> str:
        lines = [self.classification_line()]
        for record in self.records:
            if isinstance(record, dict) and record.get("for_callers"):
                lines.append(f"  for callers: {record['for_callers']}")
        lines.extend(f"record added: {path}" for path in self.records_added)
        lines.extend(f"contract finding: {f.render()}" for f in self.findings)
        lines.extend(f"note: {note}" for note in self.notes)
        lines.extend(f"warning: {warning}" for warning in self.warnings)
        lines.extend(f"error: {error}" for error in self.errors)
        return "\n".join(lines)


def _default_base(root: Path, head: str) -> str:
    """The branch ``head`` was cut from: the one whose merge base with it is nearest."""
    merge_bases: dict[str, str] = {}
    for branch in (DEFAULT_BRANCH, INTEGRATION_BRANCH):
        for candidate in (f"origin/{branch}", branch):
            if _git_ok(root, "rev-parse", "-q", "--verify", f"{candidate}^{{commit}}"):
                merge_bases[candidate] = _git(root, "merge-base", candidate, head).strip()
                break
    if not merge_bases:
        raise GitError(
            f"no base revision given and neither {DEFAULT_BRANCH} nor {INTEGRATION_BRANCH} exists"
        )
    for candidate, commit in merge_bases.items():
        if all(
            _git_ok(root, "merge-base", "--is-ancestor", other, commit)
            for other in merge_bases.values()
        ):
            return candidate
    raise GitError(f"{head} has commits of both {' and '.join(merge_bases)}; pass --base")


def _changed_paths(root: Path, base: str, head: str | None) -> dict[str, str]:
    """Each path the change touches, with its status letter (A, M, D, T)."""
    args = ["diff", "--name-status", "--no-renames", base]
    if head is not None:
        args.append(head)
    changed: dict[str, str] = {}
    for line in _git(root, *args).splitlines():
        status, _, path = line.partition("\t")
        if path:
            changed[path] = status[:1]
    if head is None:
        for path in _git(root, "ls-files", "--others", "--exclude-standard").splitlines():
            if path:
                changed[path] = "A"
    return changed


def run_check(
    repo_root: Path | str,
    base: str | None = None,
    head: str | None = None,
    *,
    today: dt.date | None = None,
) -> CheckResult:
    """The change-record gate over ``head`` (the working tree when ``None``).

    ``today`` is the date a deprecation's window is measured to. An adaptation
    ships no earlier than the check that admits it, so a window open today is
    open on the release date.
    """
    root = Path(repo_root)
    revision = head or "HEAD"
    base_commit = _git(root, "merge-base", base or _default_base(root, revision), revision).strip()
    result = CheckResult(base=base_commit)
    base_tree, head_tree = _tree(root, base_commit), _tree(root, head)

    try:
        base_manifest = _load_json(base_tree, MANIFEST)
        head_manifest = _load_json(head_tree, MANIFEST)
        base_contract, head_contract = _load_contract(base_tree), _load_contract(head_tree)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        result.errors.append(f"a substrate file does not parse: {exc}")
        return result
    if head_manifest is None:
        result.errors.append(f"{MANIFEST} is missing")
        return result

    changed = _changed_paths(root, base_commit, head)
    head_records, record_errors = _load_records(head_tree)
    # The history is closed, so the base's copy says which releases it holds.
    history = head_manifest if base_manifest is None else base_manifest
    base_released = _released_names(root, base_commit, history)
    # Released means released before this change. Tagging the change itself must not
    # alter its verdict, or a repeated run on a released commit would fail.
    unreleased = {
        name: record for name, record in head_records.items() if name not in base_released
    }
    releases = _releases(root, base_commit, history)
    result.errors.extend(record_errors)
    majors, major_errors = _load_major_releases(head_tree)
    result.errors.extend(major_errors)
    if not major_errors:
        latest = _latest_release_tag(root, base_commit, history)
        result.errors.extend(_major_release_errors(unreleased, majors, latest))
    result.findings, notes = diff_contracts(base_contract, head_contract)
    result.notes.extend(notes)

    record_paths = {
        path: status
        for path, status in changed.items()
        if Path(path).parent.as_posix() == RECORDS_DIR and Path(path).name not in _NON_RECORD_FILES
    }
    added = sorted(path for path, status in record_paths.items() if status == "A")

    result.records_added = added
    result.records = [head_records.get(Path(path).name) for path in added]
    if base_manifest is not None and (
        base_manifest.get("revision_history") != head_manifest.get("revision_history")
    ):
        result.errors.append(
            f"{MANIFEST}: revision_history changed; it is closed, and a release is a tag"
        )
    for path, status in sorted(record_paths.items()):
        if status == "D":
            result.errors.append(f"{path}: a change record is never deleted")
        elif Path(path).name in base_released:
            result.errors.append(f"{path}: a released change record is never edited")
        elif status == "M" and Path(path).name in head_records:
            carrier = _carrying_major(_readable_record(base_tree, path))
            if carrier and _carrying_major(head_records[Path(path).name]) is None:
                result.errors.append(
                    f"{path}: drops major_release {carrier}; a landed change stays with a "
                    "declared major release, or a minor release could publish it"
                )

    for path, status in sorted(changed.items()):
        if path == MAJOR_RELEASES:
            continue
        if status != "D" and path.startswith(CHANGES_PREFIX) and path not in record_paths:
            if Path(path).suffix.lower() in {".yaml", ".yml"}:
                result.errors.append(
                    f"{path}: nothing reads a record here; move it to {RECORDS_DIR}/"
                )

    triggers = sorted(
        path
        for path in changed
        if path in _listed(base_manifest) | _listed(head_manifest) | {MANIFEST, *SPEC_PATHS}
    )
    if triggers and not added:
        result.errors.append(
            "change record required: this change touches the published contract ("
            + ", ".join(triggers)
            + f") but adds no change record under {RECORDS_DIR}/; see "
            "docs/fs/changes/README.md"
        )

    valid = [r for r in result.records if isinstance(r, dict)]
    minor = any(r.get("classification") == "minor" for r in valid)
    result.classification = "minor" if minor else "patch"
    result.categories = _categories(valid)

    if not result.findings and any(r.get("detector_override") for r in valid):
        result.warnings.append(
            "an added record carries detector_override, but the contract comparison finds "
            "nothing to override; remove the stale override"
        )
    if result.findings and valid:
        if not minor:
            if any(r.get("detector_override") for r in valid):
                result.notes.append(
                    "contract findings are downgraded to patch by the owner's detector_override"
                )
            else:
                result.errors.append(
                    "the contract comparison finds a minor-level change, but every added record "
                    "classifies it patch; classify it minor, or record the owner's "
                    "detector_override with a reason:\n"
                    + "\n".join(f"  {f.render()}" for f in result.findings)
                )
        else:
            missing = sorted({f.category for f in result.findings} - set(result.categories))
            if missing:
                result.warnings.append(
                    "the contract comparison finds "
                    + " and ".join(missing)
                    + " change that no added record names in its category"
                )
    _check_value_statements(result, unreleased, head_contract)
    _check_value_withdrawals(result, valid, releases, base_contract, head_contract)
    if minor:
        _check_deprecations(result, valid, releases, today or dt.date.today())
    return result


def _released_names(root: Path, revision: str, manifest: Mapping[str, Any] | None) -> set[str]:
    """The change records the newest release ``revision`` contains has published."""
    tag = _latest_release_tag(root, revision, manifest)
    return set(_RevisionTree(root, tag).record_names())


@dataclass(frozen=True)
class _Deprecation:
    """One element a released record deprecated, and the date it may be withdrawn."""

    release: str
    published: dt.date
    surface: str
    pointer: str
    minimum: dt.date
    earliest: dt.date


def _released_deprecations(releases: list[_Release]) -> list[_Deprecation]:
    """Every deprecation the releases after the baseline published, dated by release."""
    found: list[_Deprecation] = []
    for release in releases:
        window = release.date + DEPRECATION_WINDOW
        for record in release.records:
            if not isinstance(record, Mapping):
                continue
            for target in _entries(record, "deprecates"):
                try:
                    recorded = dt.date.fromisoformat(str(target.get("earliest_adaptation")))
                except ValueError:
                    recorded = window
                found.append(
                    _Deprecation(
                        release.version,
                        release.date,
                        str(target.get("surface")),
                        str(target.get("pointer")),
                        window,
                        max(window, recorded),
                    )
                )
    return found


def _entries(record: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    """A record's list of mappings under ``key``, without what the schema refuses.

    A record the schema refuses is reported as such and still reaches this
    check, so a malformed field is skipped here rather than raised on.
    """
    value = record.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _covers(target: str, pointer: str) -> bool:
    """Whether a deprecated element is the element at ``pointer`` or contains it."""
    return pointer == target or pointer.startswith(f"{target}/")


def _check_deprecations(
    result: CheckResult,
    records: list[dict[str, Any]],
    releases: list[_Release],
    today: dt.date,
) -> None:
    """Hold a withdrawing adaptation to a ripe deprecation, and marks to declarations."""
    released = _released_deprecations(releases)
    follows = _released_follows(releases)
    named: list[tuple[str, str]] = []
    for record in records:
        for ref in _entries(record, "follows_deprecation"):
            surface, pointer, release = ref.get("surface"), ref.get("pointer"), ref.get("release")
            label = f"{surface}:{pointer}"
            named.append((str(surface), str(pointer)))
            match = next(
                (
                    d
                    for d in released
                    if (d.release, d.surface, d.pointer) == (str(release), surface, pointer)
                ),
                None,
            )
            if match is None:
                result.errors.append(
                    f"follows_deprecation names {label} in release {release}, which no release "
                    f"after {DEPRECATION_BASELINE} deprecates; a deprecation counts once a "
                    "release publishes it"
                )
            elif _spent(match, follows):
                result.errors.append(
                    f"follows_deprecation names {label} in release {release}, which a released "
                    "record has already followed; a spent deprecation covers no further "
                    "withdrawal"
                )
            else:
                waiver = ref.get("notice_waiver")
                reason = (
                    waiver.get("reason")
                    if isinstance(waiver, Mapping) and len(waiver) == 1
                    else None
                )
                earliest = (
                    match.minimum if isinstance(reason, str) and reason.strip() else match.earliest
                )
                if today >= earliest:
                    continue
                result.errors.append(
                    f"the deprecation of {label}, published in release {match.release} on "
                    f"{match.published.isoformat()}, is not yet ripe: the adaptation may ship "
                    f"no sooner than {earliest.isoformat()} (CAS-ADR-008 clause 8)"
                )

    if not any(isinstance(record.get("exemption"), dict) for record in records):
        for finding in result.findings:
            if (
                finding.kind not in DEPRECATION_REQUIRED_KINDS
                or finding.category != CALLER_ADAPTATION
            ):
                continue
            if any(s == finding.surface and _covers(p, finding.pointer) for s, p in named):
                continue
            result.errors.append(
                f"{finding.render()} withdraws or changes something callers use, but no added "
                "record follows a deprecation of it or claims an exemption (CAS-ADR-008 "
                "clause 8); see docs/fs/changes/README.md"
            )

    declared: set[tuple[str, str]] = set()
    for record in records:
        for target in _entries(record, "deprecates"):
            surface, pointer = str(target.get("surface")), str(target.get("pointer"))
            declared.add((surface, pointer))
            try:
                dt.date.fromisoformat(str(target.get("earliest_adaptation")))
            except ValueError:
                result.errors.append(
                    f"deprecates names {surface}:{pointer} with earliest_adaptation "
                    f"{target.get('earliest_adaptation')!r}, which is not a date"
                )
    marked = sorted(
        (f for f in result.findings if f.kind == "deprecation-added"),
        key=lambda f: (f.surface, f.pointer),
    )
    for finding in marked:
        if (finding.surface, finding.pointer) not in declared:
            result.errors.append(
                f"{finding.render()}: the contract marks it deprecated, but no added record's "
                "deprecates names it with its replacement and earliest adaptation date"
            )
    marked_at = {(f.surface, f.pointer) for f in marked}
    for surface, pointer in sorted(declared):
        if _VALUE_POINTER.search(pointer) or (surface, pointer) in marked_at:
            continue
        result.errors.append(
            f"deprecates names {surface}:{pointer}, but this change's contract does not mark it "
            "deprecated: deprecated: true in a specification, or a description opening with "
            "Deprecated: in the MCP catalog"
        )


class _Absent:
    """The element a pointer names is not in the document."""


_ABSENT: Final[_Absent] = _Absent()


def _surface_document(contract: Contract, surface: str) -> dict[str, Any] | None:
    return {
        "sage_core_api": contract.sage_core_api,
        "cas_app_api": contract.cas_app_api,
        "mcp": contract.mcp_catalog,
    }.get(surface)


def _follow_ref(document: Mapping[str, Any], node: Any) -> Any:
    """``node`` with its local ``$ref`` chain followed, or ``node`` when one does not resolve."""
    for _ in range(16):
        ref = node.get("$ref") if isinstance(node, Mapping) else None
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return node
        target: Any = document
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            target = target.get(part) if isinstance(target, Mapping) else None
        if target is None:
            return node
        node = target
    return node


def _description(node: Any) -> str | None:
    value = node.get("description") if isinstance(node, Mapping) else None
    return value if isinstance(value, str) else None


def _children(document: Mapping[str, Any], node: Any) -> dict[str, Any]:
    """The elements beneath ``node`` keyed by the pointer segment that names each.

    A parameter list is keyed ``<in>:<name>``, as the comparison names a
    parameter; another list is keyed by index.
    """
    if isinstance(node, Mapping):
        return {str(key): value for key, value in node.items()}
    if not isinstance(node, list):
        return {}
    children: dict[str, Any] = {}
    for raw in node:
        item = _follow_ref(document, raw)
        if isinstance(item, Mapping) and "name" in item and "in" in item:
            children[f"{item['in']}:{item['name']}"] = raw
    for index, raw in enumerate(node):
        children.setdefault(str(index), raw)
    return children


def _value_element(pointer: str) -> str:
    """The pointer of the element whose default or value format ``pointer`` names."""
    if pointer.endswith("/default"):
        return pointer[: -len("/default")]
    return _FORMAT_SUFFIX.sub("", pointer)


@dataclass(frozen=True)
class _Mirror:
    """The base document's node at the position a head walk has reached."""

    document: Mapping[str, Any]
    node: Any
    parent: Any


def _step_children(document: Mapping[str, Any], resolved: Any, parent: Any) -> dict[str, Any]:
    children = _children(document, resolved)
    if parent is not None and parent is document.get("paths"):
        # A path item's parameters are named under each operation, never on their own.
        children.pop("parameters", None)
    inherited = parent.get("parameters") if isinstance(parent, Mapping) else None
    if isinstance(resolved, Mapping) and isinstance(inherited, list):
        own = resolved.get("parameters")
        # An operation's parameters include its path item's.
        children["parameters"] = [*inherited, *(own if isinstance(own, list) else [])]
    return children


def _walk(
    document: Mapping[str, Any],
    node: Any,
    rest: str,
    parent: Any,
    via: str | None = None,
    mirror: _Mirror | None = None,
) -> list[str | None] | _Absent:
    """The description at each step from ``node`` down the remaining pointer ``rest``.

    A step's description is the element's own, or failing that the one its
    ``$ref`` reaches. A pointer segment may itself contain ``/`` (an OpenAPI
    path, a media type), so every key the remaining pointer starts with is
    tried, longest first, until one resolves the rest. With a ``mirror`` (the base at the same
    position), a composition branch is matched by content, as the contract
    comparison matches branches, so reordering branches moves no element.
    """
    resolved = _follow_ref(document, node)
    here = _description(node) or _description(resolved)
    if not rest:
        return [here]
    children = _step_children(document, resolved, parent)
    mirror_resolved = mirror_children = None
    if mirror is not None:
        mirror_resolved = _follow_ref(mirror.document, mirror.node)
        mirror_children = _step_children(mirror.document, mirror_resolved, mirror.parent)
    for key in sorted(
        (k for k in children if rest == k or rest.startswith(f"{k}/")), key=len, reverse=True
    ):
        target = key
        counterpart = None if mirror_children is None else mirror_children.get(key)
        if via in _COMPOSITIONS and key.isdigit() and counterpart is not None:
            base_shape = canonical_shape(counterpart)
            if canonical_shape(children[key]) != base_shape:
                target = next(
                    (k for k in children if canonical_shape(children[k]) == base_shape), key
                )
        below = _walk(
            document,
            children[target],
            rest[len(key) + 1 :],
            resolved,
            key,
            None
            if mirror is None or counterpart is None
            else _Mirror(mirror.document, counterpart, mirror_resolved),
        )
        if not isinstance(below, _Absent):
            return [here, *below]
    return _ABSENT


def _descriptions(
    document: Mapping[str, Any], surface: str, pointer: str, base: Mapping[str, Any] | None = None
) -> list[str | None] | _Absent:
    """The descriptions from the document root down to the element a value pointer names.

    ``base``, when given, is the earlier document the walk mirrors to match
    composition branches by content.
    """

    def root_of(doc: Mapping[str, Any]) -> Any:
        if surface != "mcp":
            return doc
        return {
            name: {str(tool.get("name")): tool for tool in tools if isinstance(tool, Mapping)}
            for name, tools in (doc.get("surfaces") or {}).items()
            if isinstance(tools, list)
        }

    mirror = None if base is None else _Mirror(base, root_of(base), None)
    return _walk(document, root_of(document), _value_element(pointer), None, None, mirror)


def _states_deprecation(description: str | None) -> bool:
    return description is not None and bool(_DEPRECATION_STATEMENT.search(description))


def _nearest_states(descriptions: list[str | None]) -> bool:
    """Whether the nearest description at or above the element states a deprecation."""
    nearest = next((d for d in reversed(descriptions) if d is not None), None)
    return _states_deprecation(nearest)


def _stating_site(descriptions: list[str | None]) -> int | None:
    """The depth of the nearest description at or above the element that states a deprecation."""
    for depth in range(len(descriptions) - 1, -1, -1):
        if _states_deprecation(descriptions[depth]):
            return depth
    return None


def _released_follows(releases: list[_Release]) -> list[tuple[str, str, str]]:
    """Every deprecation a released record followed, as (release, surface, pointer)."""
    return [
        (str(ref.get("release")), str(ref.get("surface")), str(ref.get("pointer")))
        for release in releases
        for record in release.records
        if isinstance(record, Mapping)
        for ref in _entries(record, "follows_deprecation")
    ]


def _spent(deprecation: _Deprecation, follows: list[tuple[str, str, str]]) -> bool:
    """Whether a follow of ``deprecation``'s release covers it."""
    return any(
        r == deprecation.release and s == deprecation.surface and _covers(p, deprecation.pointer)
        for r, s, p in follows
    )


def _check_value_withdrawals(
    result: CheckResult,
    records: list[dict[str, Any]],
    releases: list[_Release],
    base_contract: Contract,
    head_contract: Contract,
) -> None:
    """Hold the withdrawal of a deprecated value format or default to a named deprecation.

    The withdrawal is read from the nearest description at or above the
    element that states the deprecation on the base: when neither it nor any
    description beneath it states a deprecation on the head, the form is
    withdrawn. A deprecation a released record already followed is spent. An
    element gone from the head is a removal the comparison reports, held by
    the finding rule instead.
    """
    released_follows = _released_follows(releases)
    named = [
        (str(ref.get("release")), str(ref.get("surface")), str(ref.get("pointer")))
        for record in records
        for ref in _entries(record, "follows_deprecation")
    ]
    exempt = any(isinstance(record.get("exemption"), dict) for record in records)
    for deprecation in sorted(
        _released_deprecations(releases), key=lambda d: (d.surface, d.pointer, d.release)
    ):
        if not _PROSE_VALUE_POINTER.search(deprecation.pointer):
            continue
        if _spent(deprecation, released_follows):
            continue
        base_document = _surface_document(base_contract, deprecation.surface)
        head_document = _surface_document(head_contract, deprecation.surface)
        if base_document is None or head_document is None:
            continue
        before = _descriptions(base_document, deprecation.surface, deprecation.pointer)
        after = _descriptions(
            head_document, deprecation.surface, deprecation.pointer, base_document
        )
        if isinstance(before, _Absent) or isinstance(after, _Absent):
            continue
        site = _stating_site(before)
        if site is None or any(_states_deprecation(d) for d in after[site:]):
            continue
        if exempt or _spent(deprecation, named):
            continue
        result.errors.append(
            f"{deprecation.surface}:{deprecation.pointer}, deprecated in release "
            f"{deprecation.release}, is withdrawn: the description that stated the deprecation "
            "no longer does, but no added record follows it or claims an exemption "
            "(CAS-ADR-008 clause 8); see docs/fs/changes/README.md"
        )


def _check_value_statements(
    result: CheckResult, unreleased: Mapping[str, Any], contract: Contract
) -> None:
    """Every unreleased value-format or default deprecation stays stated where it is read.

    Its withdrawal is later read from the nearest description at or above the
    element, so that description must state it from the change that declares it
    until a release publishes it.
    """
    declared = sorted(
        {
            (str(target.get("surface")), str(target.get("pointer")))
            for record in unreleased.values()
            if isinstance(record, Mapping)
            for target in _entries(record, "deprecates")
        }
    )
    for surface, pointer in declared:
        if not _PROSE_VALUE_POINTER.search(pointer):
            continue
        document = _surface_document(contract, surface)
        descriptions = _ABSENT if document is None else _descriptions(document, surface, pointer)
        if isinstance(descriptions, _Absent):
            result.errors.append(
                f"deprecates names {surface}:{pointer}, but this change's contract has no "
                f"element at {_value_element(pointer)}"
            )
        elif not _nearest_states(descriptions):
            result.errors.append(
                f"deprecates names {surface}:{pointer}, but the nearest description at or above "
                "that element does not state the deprecation; the gate reads the form's "
                "withdrawal from that statement, so say it is deprecated there"
            )


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@dataclass
class ReleaseStatus:
    """What the next release would publish."""

    latest_tag: str
    records: dict[str, Any]
    record_errors: list[str]
    minor_due: bool
    findings: list[Finding]
    notes: list[str]

    def render(self) -> str:
        lines = [f"last release tag: {self.latest_tag}"]
        lines.append(f"unreleased records: {len(self.records)}")
        for name, record in self.records.items():
            classification = record.get("classification") if isinstance(record, dict) else "?"
            major = _carrying_major(record)
            carried = f", carried by {major}" if major else ""
            lines.append(f"  {name}: {classification}{carried}")
        lines.append("minor release due: " + ("yes" if self.minor_due else "no"))
        lines.extend(
            f"contract finding since {self.latest_tag}: {f.render()}" for f in self.findings
        )
        lines.extend(f"note: {note}" for note in self.notes)
        lines.extend(f"error: {error}" for error in self.record_errors)
        return "\n".join(lines)


def release_status(repo_root: Path | str, ref: str | None = None) -> ReleaseStatus:
    root = Path(repo_root)
    tree = _tree(root, ref)
    manifest = _load_json(tree, MANIFEST)
    latest = _latest_release_tag(root, ref or "HEAD", manifest)
    released = set(_RevisionTree(root, latest).record_names())
    every_record, record_errors = _load_records(tree)
    records = {name: record for name, record in every_record.items() if name not in released}
    majors, major_errors = _load_major_releases(tree)
    record_errors += major_errors or _major_release_errors(records, majors, latest)
    minor_due = any(
        isinstance(r, dict) and r.get("classification") == "minor" and _carrying_major(r) is None
        for r in records.values()
    )
    findings, notes = diff_contracts(_load_contract(_tree(root, latest)), _load_contract(tree))
    return ReleaseStatus(latest, records, record_errors, minor_due, findings, notes)


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedRelease:
    """A release that may be made: its tag, the commit it goes on, and its notes."""

    tag: str
    commit: str
    message: str


def _tag_message(tag: str, records: Mapping[str, Any]) -> str:
    notes = [r["for_callers"].strip() for r in records.values() if r.get("for_callers")]
    lines = [f"CAS {tag.removeprefix('v')}", ""]
    if notes:
        lines.append("For callers and operators:")
        lines.extend(f"- {note}" for note in notes)
        lines.append("")
    lines.append("Change records:")
    lines.extend(f"- {RECORDS_DIR}/{name}" for name in records)
    return "\n".join(lines) + "\n"


def plan_release(
    repo_root: Path | str, *, ref: str | None = None, major: bool = False
) -> PlannedRelease:
    """The next release of ``ref``, or ``ReleaseRefused`` saying why there is none.

    ``ref`` defaults to the default branch as origin now has it. The branch and
    the tags are fetched first, so a release made elsewhere is seen.
    """
    root = Path(repo_root)
    upstream = f"origin/{DEFAULT_BRANCH}"
    refspec = f"+refs/heads/{DEFAULT_BRANCH}:refs/remotes/{upstream}"
    # Not quiet: that would leave a conflicting tag out of the error.
    _git(root, "fetch", "--tags", "origin", refspec)
    commit = _git(root, "rev-parse", "--verify", f"{ref or upstream}^{{commit}}").strip()
    if commit not in _git(root, "rev-list", "--first-parent", upstream).split():
        raise ReleaseRefused(f"{commit} is not a commit of {upstream}")

    status = release_status(root, commit)
    newest = _release_tags(root, upstream)[-1]
    if not _git(root, "ls-remote", "origin", f"refs/tags/{newest}").strip():
        raise ReleaseRefused(
            f"{newest} exists only in this clone; delete it here (git tag -d {newest}) and "
            "release again"
        )
    if newest != status.latest_tag:
        raise ReleaseRefused(f"{newest} already releases a later commit than {commit}")
    if status.record_errors:
        raise ReleaseRefused("change records are invalid:\n" + "\n".join(status.record_errors))
    if not status.records:
        raise ReleaseRefused(f"no change record is waiting: {status.latest_tag} published them all")
    later = _tree(root, upstream)
    corrected = [
        path
        for path in (f"{RECORDS_DIR}/{name}" for name in status.records)
        if later.read(path) != _RevisionTree(root, commit).read(path)
    ]
    if corrected:
        raise ReleaseRefused(
            f"{upstream} has since corrected records {commit} would publish uncorrected; "
            "release a later commit:\n" + "\n".join(f"  {path}" for path in corrected)
        )
    carried = [
        f"  {RECORDS_DIR}/{name} ({version})"
        for name, record in status.records.items()
        if (version := _carrying_major(record)) is not None
    ]
    if carried and not major:
        raise ReleaseRefused(
            f"{commit} contains changes a declared major release carries; release it with "
            "--major, or an earlier commit with --ref:\n" + "\n".join(carried)
        )
    if not major and not status.minor_due:
        if status.findings:
            raise ReleaseRefused(
                f"the contract comparison against {status.latest_tag} finds minor-level change, "
                "but no unreleased record is classified minor:\n"
                + "\n".join(f"  {f.render()}" for f in status.findings)
            )
        raise ReleaseRefused("no minor release is due: no unreleased record is classified minor")

    last_major, last_minor = _tag_version(status.latest_tag)
    tag = f"v{last_major + 1}.0.0" if major else f"v{last_major}.{last_minor + 1}.0"
    return PlannedRelease(tag, commit, _tag_message(tag, status.records))


def publish_release(repo_root: Path | str, planned: PlannedRelease) -> None:
    """Create the annotated tag and push it, leaving no local tag if the push fails."""
    root = Path(repo_root)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt") as message:
        message.write(planned.message)
        message.flush()
        _git(
            root,
            "tag",
            "--annotate",
            "--cleanup=verbatim",
            "--file",
            message.name,
            planned.tag,
            planned.commit,
        )
    try:
        _git(root, "push", "origin", f"refs/tags/{planned.tag}")
    except GitError:
        _git(root, "tag", "--delete", planned.tag)
        raise


def _repository(root: Path) -> str:
    """The ``owner/name`` of the repository origin points at."""
    url = _git(root, "remote", "get-url", "origin").strip()
    match = re.search(r"[/:]([^/:]+/[^/]+?)(?:\.git)?/?$", url)
    if match is None:
        raise GitError(f"origin is not a repository address: {url}")
    return match.group(1)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--repo-root", type=Path, default=REPO_ROOT, help="repository to operate on"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="the change-record gate")
    check.add_argument("--repo-root", type=Path, default=argparse.SUPPRESS)
    check.add_argument("--base", help="base revision; the comparison uses its merge base with head")
    check.add_argument("--head", help="head revision; the working tree when omitted")
    check.add_argument("--format", choices=("text", "json"), default="text")

    status = commands.add_parser("status", help="what the next release would publish")
    status.add_argument("--repo-root", type=Path, default=argparse.SUPPRESS)
    status.add_argument("--ref", help="revision to report on; the working tree when omitted")
    status.add_argument("--format", choices=("text", "json"), default="text")

    release = commands.add_parser("release", help="tag the next release")
    release.add_argument("--repo-root", type=Path, default=argparse.SUPPRESS)
    release.add_argument("--ref", help=f"commit to release; origin/{DEFAULT_BRANCH} when omitted")
    release.add_argument("--major", action="store_true", help="release a new major version")
    release.add_argument("--push", action="store_true", help="create the tag and publish it")

    args = parser.parse_args(argv)
    root: Path = args.repo_root

    try:
        return _run_command(args, root)
    except GitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _run_command(args: argparse.Namespace, root: Path) -> int:
    if args.command == "check":
        result = run_check(root, base=args.base, head=args.head)
        if args.format == "json":
            print(json.dumps(result.to_json(), indent=2, ensure_ascii=False))
        else:
            print(result.render())
        return 1 if result.errors else 0

    if args.command == "status":
        report = release_status(root, ref=args.ref)
        if args.format == "json":
            print(
                json.dumps(
                    {
                        "latest_tag": report.latest_tag,
                        "records": report.records,
                        "record_errors": report.record_errors,
                        "minor_due": report.minor_due,
                        "findings": [f.__dict__ for f in report.findings],
                        "notes": report.notes,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(report.render())
        return 0

    try:
        planned = plan_release(root, ref=args.ref, major=args.major)
        print(f"{planned.tag} on {planned.commit}\n\n{planned.message}")
        print(source_ci.evidence(_repository(root), planned.commit))
        if args.push:
            publish_release(root, planned)
            print(f"published {planned.tag}")
        else:
            print("nothing was tagged; add --push to publish this release")
    except (ReleaseRefused, source_ci.NotTested) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
