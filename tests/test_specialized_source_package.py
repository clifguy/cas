"""Validate staged source wiring, not live workflow behavior or installation."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROPOSED = ROOT / "docs/development/proposed"
EXPECTED = {"smoke-test", "deploy", "azure-deploy-review", "cohort"}
PROCEDURES = {
    "smoke-test": ("smoke-test", "cas-smoke-test"),
    "deploy": ("deploy", "cas-deploy"),
    "cohort": ("cohort", "cas-cohort"),
}


def test_staged_declaration_is_complete_and_inactive() -> None:
    declaration = json.loads((PROPOSED / "specialized-package.json").read_text())
    assert declaration["schema_version"] == 1
    assert declaration["status"] == "inactive"
    assert declaration["release_version"] is None
    assert set(declaration["skills"]) == EXPECTED
    assert declaration["skills"]["cohort"]["operation"] == "cohort"
    files = declaration["files"]
    assert len({row["source"] for row in files}) == len(files)
    assert len({row["target"] for row in files}) == len(files)
    mapping = {row["source"]: row["target"] for row in files}
    for name, entry in declaration["skills"].items():
        assert mapping[entry["entrypoint"]] == f".agents/skills/{name}/SKILL.md"
        assert entry["procedure"] in mapping
        assert entry["target"] == mapping[entry["entrypoint"]]
        source = (ROOT / entry["entrypoint"]).read_text()
        assert entry["procedure"] in source
        assert entry["responsibility"] in source
        assert entry["operation"] in source
        assert "INACTIVE" in source
    assert declaration["external_dependencies"]
    assert (ROOT / ".development-skills/project.json").is_file()


@pytest.mark.parametrize(
    "source",
    [
        "distribution/skills/cohort/SKILL.md",
        "proposed/specialized-skills/cohort/SKILL.md",
    ],
)
def test_cohort_entrypoints_request_the_canonical_operation(source: str) -> None:
    instructions = (ROOT / "docs/development" / source).read_text()
    assert "resolve operation `cohort`" in instructions
    assert "resolve operation `batch`" not in instructions


def test_cohort_procedure_names_the_canonical_operation() -> None:
    instructions = (ROOT / "docs/development/operations/cohort.md").read_text()
    invocation = instructions.split("## Invocation", 1)[1].split("\n## ", 1)[0]
    assert "resolver's `cohort` operation" in invocation


def test_canonical_repository_references_remain_resolvable() -> None:
    declaration = json.loads((PROPOSED / "specialized-package.json").read_text())
    mapping = {row["source"]: row["target"] for row in declaration["files"]}
    assert {
        "docs/development/operations/" + name + ".md"
        for name in ("smoke-test", "deploy", "azure-review", "cohort")
    } <= set(mapping)
    reference_count = 0
    for source, target in mapping.items():
        path = ROOT / source
        assert path.is_file()
        assert not Path(source).is_absolute() and ".." not in Path(source).parts
        assert not Path(target).is_absolute() and ".." not in Path(target).parts
        for href in re.findall(r"\]\(([^)]+)\)", path.read_text()):
            if "://" in href or href.startswith("#"):
                continue
            reference_count += 1
            relative = href.split("#", 1)[0]
            referenced = (path.parent / relative).resolve().relative_to(ROOT).as_posix()
            # Canonical procedures ship with the repository, not the skill-folder installer.
            assert (ROOT / referenced).is_file(), f"missing canonical reference: {source}: {href}"
            if referenced in mapping:
                actual_target = (ROOT / target).parent / relative
                expected_target = ROOT / mapping[referenced]
                assert actual_target.resolve() == expected_target.resolve()
    assert reference_count >= 8, "runtime links must be exercised, not an empty traversal"


def test_specialized_obligation_roster_covers_procedure_sections() -> None:
    roster = json.loads((PROPOSED / "required-obligations.json").read_text())
    mapping = json.loads((PROPOSED / "obligations.json").read_text())
    required = {row["id"]: row for row in roster["required_obligations"]}
    actual = {row["id"]: row for row in mapping["obligations"]}
    for procedure, (operation, binding_id) in PROCEDURES.items():
        sections = [
            row for row in required.values() if row["source_id"] == "specialized-" + procedure
        ]
        assert sections, f"unrostered procedure: {procedure}"
        for row in sections:
            migrated = actual[row["id"]]
            assert migrated["source_section"] == row["source_section"]
            assert migrated["binding_ids"] == [binding_id]
            assert row["operations"] == [operation], row["id"]
            assert migrated["operations"] == [operation], migrated["id"]
            assert migrated["proposed_authority"] == f"docs/development/operations/{procedure}.md"


def test_cohort_roster_covers_every_procedure_heading() -> None:
    roster = json.loads((PROPOSED / "required-obligations.json").read_text())
    rostered = {
        row["source_section"]
        for row in roster["required_obligations"]
        if row["source_id"] == "specialized-cohort"
    }
    text = (ROOT / "docs/development/operations/cohort.md").read_text()
    assert _markdown_headings(text) == rostered


def test_staged_profile_copy_matches_the_selected_profile() -> None:
    selected = (ROOT / ".development-skills/project.json").read_bytes()
    assert (PROPOSED / "project.json").read_bytes() == selected


def _markdown_headings(text: str) -> set[str]:
    """ATX heading texts outside fenced code blocks, per CommonMark's indentation limits."""
    headings: set[str] = set()
    fence: str | None = None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.lstrip(" ")
        marker = re.match(r"(`{3,}|~{3,})", stripped) if indent <= 3 else None
        if marker:
            if fence is None:
                fence = marker.group(1)[0] * len(marker.group(1))
            elif stripped.startswith(fence):
                fence = None
            continue
        if fence is None and indent <= 3:
            heading = re.match(r"#{1,6}(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$", stripped)
            if heading:
                headings.add(heading.group(1) or "")
    return headings


def test_markdown_headings_follows_commonmark_limits() -> None:
    text = "\n".join(
        [
            "# Top",
            "   ### Three-space indent",
            "    ## Indented code",
            "## Closed ##",
            "## Notes#",
            "```text",
            "## Inside backticks",
            "~~~",
            "## Still inside",
            "```",
            "~~~~",
            "## Inside tildes",
            "~~~~",
            "    ```",
            "## After indented backticks",
        ]
    )
    assert _markdown_headings(text) == {
        "Top",
        "Three-space indent",
        "Closed",
        "Notes#",
        "After indented backticks",
    }


def test_pinned_procedure_sections_exist_as_headings() -> None:
    """Each section pinned against a live procedure file names a heading in that file."""
    roster = json.loads((PROPOSED / "required-obligations.json").read_text())
    obligations = json.loads((PROPOSED / "obligations.json").read_text())["obligations"]
    mapping = {row["id"]: row for row in obligations}
    live = {row["id"]: row for row in roster["sources"] if row["revision"] == "working-tree"}
    assert len(live) == 4, "every specialized procedure must be pinned against the working tree"
    pins = [(source["path"], source["section"], source["id"]) for source in live.values()]
    for row in roster["required_obligations"]:
        if row["source_id"] in live:
            path = live[row["source_id"]]["path"]
            assert mapping[row["id"]]["proposed_authority"] == path, row["id"]
            pins.append((path, row["source_section"], row["id"]))
    assert {source_id for _, _, source_id in pins} >= set(live)
    missing = [
        f"{path}: {section!r} ({pin_id})"
        for path, section, pin_id in pins
        if section not in _markdown_headings((ROOT / path).read_text())
    ]
    assert not missing, "pinned sections with no matching heading:\n" + "\n".join(missing)


def test_live_procedure_hashes_are_declared_untracked() -> None:
    """A working-tree source's sha256 is a snapshot nobody refreshes; it must say so."""
    for name in ("required-obligations.json", "obligations.json"):
        sources = json.loads((PROPOSED / name).read_text())["sources"]
        live = [row for row in sources if row["revision"] == "working-tree"]
        assert len(live) == 4, name
        for row in live:
            assert row.get("sha256_tracking", "").startswith("untracked:"), (name, row["id"])
        for row in sources:
            if row["revision"] != "working-tree":
                assert "sha256_tracking" not in row, (name, row["id"])


def test_installable_composition_uses_one_shared_smoke_and_versioned_cohort() -> None:
    declaration = json.loads((ROOT / "docs/development/distribution/composition.json").read_text())
    components = {row["name"]: row for row in declaration["components"]}
    assert set(components) == {"next", "smoke-test", "deploy", "azure-deploy-review", "cohort"}
    assert components["smoke-test"]["root"] == "shared"
    assert components["cohort"]["version"] == "1.0.0"
    assert not any("version_exception" in row for row in components.values())
    for name in ("deploy", "azure-deploy-review", "cohort"):
        component = components[name]
        assert component["kind"] == "project-skill"
        source = (ROOT / component["path"] / "SKILL.md").read_text()
        # The shared packager refuses an entry point whose frontmatter version differs.
        assert f"\n  version: {component['version']}\n" in source, name
        assert "activation receipt" not in source
        assert "project-policy" in source
        assert "docs/development/operations/" in source
    assert not (ROOT / "docs/development/distribution/skills/smoke-test").exists()


@pytest.mark.parametrize("receipt_present", [False, True])
@pytest.mark.parametrize("targets_present", [False, True])
def test_historical_declaration_conformance_is_independent_of_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_present: bool,
    targets_present: bool,
) -> None:
    source_root = ROOT
    shutil.copytree(source_root / "docs", tmp_path / "docs")
    shutil.copytree(source_root / ".development-skills", tmp_path / ".development-skills")
    receipt = tmp_path / ".development-skills/activation-receipt.md"
    receipt.unlink(missing_ok=True)
    if receipt_present:
        receipt.write_text("Synthetic fixture only; no live authority evidence.\n")
    if targets_present:
        for name in EXPECTED:
            # Representative target presence, not package-integrity acceptance.
            target = tmp_path / f".agents/skills/{name}/SKILL.md"
            target.parent.mkdir(parents=True)
            target.write_text("Synthetic installed entry point.\n")
    assert receipt.exists() is receipt_present
    assert all(
        (tmp_path / f".agents/skills/{name}/SKILL.md").exists() is targets_present
        for name in EXPECTED
    )
    module = __import__(__name__, fromlist=["ROOT"])
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "PROPOSED", tmp_path / "docs/development/proposed")
    test_staged_declaration_is_complete_and_inactive()


RETIRED_BATCH_REFERENCES = re.compile(
    r"operations/batch\.md|batch-history\.md|skills/batch\b|specialized-batch|cas-batch"
    r"|batch-procedure|(?<![\w.-])/batch\b"
)
LIVE_WORKFLOW_ROOTS = [
    "docs/development",
    "docs/process",
    ".development-skills",
    ".claude",
    "CLAUDE.md",
    "AGENTS.md",
    "README.md",
]


def test_no_live_reference_names_the_retired_batch_procedure() -> None:
    """Live workflow sources point at the cohort procedure, never at removed batch files."""
    listed = subprocess.run(
        ["git", "ls-files", *LIVE_WORKFLOW_ROOTS],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert "docs/development/operations/cohort.md" in listed
    hits = [
        f"{path}: {match.group(0)}"
        for path in listed
        if (ROOT / path).is_file()
        for match in [RETIRED_BATCH_REFERENCES.search((ROOT / path).read_text(errors="replace"))]
        if match
    ]
    assert not hits, "live references to the retired batch procedure:\n" + "\n".join(hits)
