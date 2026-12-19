"""Check selected candidate composition without activating live authority."""

import json
import re
import shutil
import subprocess
from fnmatch import fnmatch, fnmatchcase
from pathlib import Path

import pytest

from tests.infra.test_ci_container_gating import (
    _CODE_DIRECTORIES,
    _RECIPE_FILES,
    DOCKERFILES,
    _copy_sources,
    _filters,
)

ROOT = Path(__file__).resolve().parents[1]
PROPOSED = ROOT / "docs/development/proposed"
CORE = {
    "kickoff",
    "commit",
    "review-pr",
    "disposition",
    "converge-review",
    "merge",
    "push",
    "pull-request",
}

# Entries of the CI ``image`` filter that deliberately do not select the Azure
# review by path. The API specifications are read at startup, but they change with
# ordinary contract work, so selecting on them would demand the review for much
# of it; the smoke tests exercise an image without being part of one.
AZURE_PATH_EXEMPTIONS = {
    "docs/fs/sage/sage_core_api.openapi.yaml",
    "docs/fs/cas_app_api.openapi.yaml",
    "tests/deploy/test_container_smoke.py",
    "tests/deploy/test_bff_container_smoke.py",
}


# Paths tracked in this repository. A binding on an ignored file (such as the local
# installation log) would resolve on a checkout that has the file and block on a
# fresh worktree that does not, so presence on disk is not enough.
TRACKED = frozenset(
    subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"], check=True, capture_output=True, text=True
    ).stdout.splitlines()
)


def profile() -> dict:
    path = ROOT / ".development-skills/project.json"
    assert path.is_file(), "selected executable binding candidate is missing"
    return json.loads(path.read_text())


def test_core_operations_have_required_project_policy() -> None:
    bindings = profile()["bindings"]
    policy = next(item for item in bindings if item["id"] == "cas-context")
    assert set(policy["operations"]) == CORE
    assert policy["required"] is True
    assert policy["source"]["path"] == "docs/development/project-policy.md"
    for binding in bindings:
        assert binding["required"] is True
        # Every required binding names a tracked procedure, so a fresh worktree
        # resolves without any locally supplied evidence file.
        assert binding["source"]["path"] in TRACKED, binding["id"]
        assert (ROOT / binding["source"]["path"]).is_file(), binding["id"]


def test_review_replaces_only_supported_review_operations() -> None:
    bindings = profile()["bindings"]
    replacements = [item for item in bindings if item["composition"] == "replace"]
    assert len(replacements) == 1
    review = replacements[0]
    assert review["responsibility"] == "review"
    assert set(review["operations"]) == {"commit", "review-pr"}
    assert review["source"]["path"] == ".claude/skills/cas-code-review/SKILL.md"


def test_ticketing_selects_ticket_procedure_without_enabling_triage_on_writes() -> None:
    bindings = profile()["bindings"]
    selected = [item for item in bindings if "ticketing" in item["operations"]]
    assert {item["id"] for item in selected} == {"cas-ticketing"}
    assert selected[0]["composition"] == "supplement"
    assert selected[0]["source"]["path"] == "docs/development/ticket-procedures.md"
    assert not any("next" in item["operations"] for item in bindings)
    # Read-only triage is selected by its explicit consumer, not all ticket writes.
    assert not any(
        item["source"]["path"] == "docs/development/operations/triage.md" for item in selected
    )


def test_conditional_gates_have_precise_candidate_paths() -> None:
    bindings = {item["id"]: item for item in profile()["bindings"]}
    assert set(bindings["cas-real-model"]["paths"]) == {
        "sage/adapters/abstraction_qwen3.py",
        "sage/adapters/embedding_nomic.py",
    }
    for path in bindings["cas-real-model"]["paths"]:
        assert (ROOT / path).is_file(), f"real-model adapter missing: {path}"
    assert bindings["cas-azure-review"]["composition"] == "supplement"


def test_azure_scope_covers_existing_deployment_and_image_inputs() -> None:
    azure = next(item for item in profile()["bindings"] if item["id"] == "cas-azure-review")
    assert set(azure["operations"]) == {"commit", "review-pr", "disposition"}
    witnesses = {
        "infra/main.bicep",
        "deploy/bootstrap/entra-app-registrations.sh",
        ".github/workflows/build-images.yml",
        ".github/workflows/postgres-migration.yml",
        ".github/workflows/maintenance.yml",
        ".github/workflows/sharepoint-validate.yml",
        "Dockerfile",
        "Dockerfile.bff",
        "pyproject.toml",
        "uv.lock",
        "scripts/bootstrap_postgres.py",
    }
    assert all((ROOT / path).is_file() for path in witnesses)
    missing = {
        path for path in witnesses if not any(fnmatch(path, pattern) for pattern in azure["paths"])
    }
    assert not missing, f"deployment/image inputs omitted: {sorted(missing)}"
    assert not any(fnmatch("docs/development/release.md", pattern) for pattern in azure["paths"])


def _azure_paths() -> list[str]:
    return next(i for i in profile()["bindings"] if i["id"] == "cas-azure-review")["paths"]


def _selects_azure(path: str) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in _azure_paths())


def test_azure_scope_agrees_with_what_the_images_consume() -> None:
    """Every individually named image input selects the review or is a live exemption.

    Directories copied whole are application source and are held to a closed set.
    """
    copied = {source for dockerfile in DOCKERFILES for source in _copy_sources(dockerfile)}
    directories = {source for source in copied if source.endswith("/")}
    assert directories <= _CODE_DIRECTORIES, (
        f"directories copied whole need a decision: {sorted(directories - _CODE_DIRECTORIES)}"
    )
    # Asserted on the Dockerfiles' own copies: the CI filter names these files too,
    # and would hide an enumeration that read no Dockerfile at all.
    assert {"app/package.json", "app/package-lock.json"} <= copied, "npm inputs not enumerated"
    inputs = (copied - directories) | set(_RECIPE_FILES) | set(_filters()["image"])

    unselected = {path for path in inputs if not _selects_azure(path)}
    omitted = sorted(unselected - AZURE_PATH_EXEMPTIONS)
    assert not omitted, f"image inputs that never select the Azure review: {omitted}"
    stale = sorted(AZURE_PATH_EXEMPTIONS - unselected)
    assert not stale, f"exemptions that are selected or no longer image inputs: {stale}"


def test_azure_scope_covers_files_the_templates_load() -> None:
    """A file a Bicep template reads at compile time decides what is deployed."""
    loaded = {
        (template.parent / target).resolve().relative_to(ROOT.resolve()).as_posix()
        for template in (ROOT / "infra").rglob("*.bicep*")
        for target in re.findall(r"\bload\w+\(\s*'([^']+)'", template.read_text())
    }
    assert "versions.json" in loaded, "the templates' loaded files were not enumerated"
    omitted = sorted(path for path in loaded if not _selects_azure(path))
    assert not omitted, f"template inputs that never select the Azure review: {omitted}"


def test_application_source_does_not_select_the_azure_review() -> None:
    """The control: npm inputs are named exactly, not by a pattern over ``app/``."""
    assert _selects_azure("app/package-lock.json")
    for path in ("app/src/main.tsx", "app/tsconfig.json", "app/index.html"):
        assert (ROOT / path).is_file(), f"control path missing: {path}"
        assert not _selects_azure(path), f"{path} selects the Azure review"


def test_azure_scope_copies_match_the_selected_profile() -> None:
    """The obligation map and the staged profile restate the binding's paths."""
    obligations = json.loads((PROPOSED / "obligations.json").read_text())["obligations"]
    mapped = [row for row in obligations if "cas-azure-review" in row["binding_ids"]]
    assert "cas-azure-review" in {row["id"] for row in mapped}
    drifted = [row["id"] for row in mapped if row["applicable_paths"] != _azure_paths()]
    assert not drifted, f"obligations whose path scope differs from the binding: {drifted}"
    staged = json.loads((PROPOSED / "project.json").read_text())["bindings"]
    assert next(i for i in staged if i["id"] == "cas-azure-review")["paths"] == _azure_paths()


# A statement that operational use depends on the local activation receipt, or on
# the installation log that replaced it. Whitespace is collapsed first, so a statement wrapped
# across lines is still caught.
# A period counts as a sentence boundary only before whitespace or the end, so a
# path such as ``.development-skills/`` stays inside its sentence.
_IN_SENTENCE = r"(?:[^.]|\.(?=\S)){0,80}"
RECEIPT_GATE = re.compile(
    rf"(?:gates?|blocks?|fails? closed){_IN_SENTENCE}activation[ -]receipt"
    rf"|activation[ -]receipt{_IN_SENTENCE}(?:gates|blocks|is required|applies)"
    r"|(?:un)?verified (?:activation[ -])?receipt"
    rf"|\breceipt{_IN_SENTENCE}(?:gates|blocks|fails closed)"
    rf"|requires?{_IN_SENTENCE}\breceipt\b"
    rf"|(?:requires?|gates?|blocks?){_IN_SENTENCE}installation[ -]log"
    rf"|installation[ -]log{_IN_SENTENCE}(?:is required|\bgates\b|\bblocks\b)",
    re.IGNORECASE,
)


def _receipt_gate_sources() -> list[Path]:
    development = ROOT / "docs/development"
    return [
        ROOT / "CLAUDE.md",
        ROOT / "AGENTS.md",
        ROOT / "docs/sage-skill/README.md",
        *(path for path in sorted(development.rglob("*.md")) if not path.is_relative_to(PROPOSED)),
    ]


def test_candidate_selection_is_explicit_and_needs_no_activation_receipt() -> None:
    guide = (ROOT / "CLAUDE.md").read_text()
    assert "docs/development/project-policy.md" in guide
    assert ".development-skills/project.json" in guide
    assert "cas-triage" in guide and "declared_in" in guide
    for binding in profile()["bindings"]:
        assert "activation-receipt" not in binding["source"]["path"], binding["id"]
        assert binding["responsibility"] != "cas-activation", binding["id"]
    gated = []
    for path in _receipt_gate_sources():
        text = " ".join(path.read_text().split())
        gated += [f"{path.relative_to(ROOT)}: {m.group(0)}" for m in RECEIPT_GATE.finditer(text)]
    assert not gated, gated


def test_receipt_gate_pattern_catches_the_retired_wording() -> None:
    retired = (
        "Selected procedure. Operational use requires a verified\n"
        "`.development-skills/activation-receipt.md` in the intended worktree.",
        "Operational use requires the coordinated activation receipt.",
        "The required activation receipt gates operational use.",
        "Missing or unverified receipt blocks use.",
        "These rules govern wherever a verified receipt applies.",
        # One case per pattern alternative that no other alternative matches.
        "Policy blocks work in a worktree without an activation receipt.",
        "The activation receipt is required for every operation.",
        "A missing receipt blocks the operation.",
        "Every operation requires the receipt.",
        "Work requires a current installation log.",
        "The installation log is required before work starts.",
    )
    for text in retired:
        assert RECEIPT_GATE.search(" ".join(text.split())), text
    for text in (
        "New entries go to the installation log.",
        "publication receipts identify their hashes.",
        "Never paste receipts into a PR.",
        "No workflow operation reads the installation log.",
        "It is history for recovery, not a gate.",
    ):
        assert not RECEIPT_GATE.search(text), text


def test_azure_scope_covers_declared_python_execution_roots() -> None:
    modules = set()
    declarations = [ROOT / "Dockerfile", ROOT / "Dockerfile.bff", *ROOT.glob("infra/**/*.bicep")]
    for declaration in declarations:
        content = declaration.read_text()
        if declaration.suffix == ".bicep":
            assert len(re.findall(r"\bcommand:", content)) == len(
                re.findall(r"\bcommand:\s*\[", content)
            ), "nonliteral job commands need explicit execution-root coverage"
        arrays = re.findall(r"(?:ENTRYPOINT|command:)\s*(\[[^\]]+\])", content, re.S)
        for array in arrays:
            command = re.findall(r"[\"']([^\"']+)[\"']", array)
            if "-m" in command:
                modules.add(command[command.index("-m") + 1])
    expected_modules = {
        "sage",
        "app.backend",
        "sage.storage.postgres.cloud_bootstrap",
        "sage.maintenance.cloud_job",
        "sage.maintenance.postgres_migration",
        "sage.maintenance.postgres_restore_verify",
    }
    assert expected_modules <= modules, (
        f"execution declaration population missing: {sorted(expected_modules - modules)}"
    )
    azure = next(item for item in profile()["bindings"] if item["id"] == "cas-azure-review")
    omitted = set()
    for module in modules:
        relative = module.replace(".", "/")
        path = relative + ".py"
        if not (ROOT / path).is_file():
            path = relative + "/__main__.py"
        assert (ROOT / path).is_file(), f"declared execution root missing: {module}"
        if not any(fnmatch(path, pattern) for pattern in azure["paths"]):
            omitted.add(path)
    assert not omitted, f"declared execution roots omitted: {sorted(omitted)}"


def test_specialized_operations_have_required_canonical_bindings() -> None:
    bindings = {item["id"]: item for item in profile()["bindings"]}
    # Procedure -> resolver operation; cohort uses the shared ``batch`` operation slot.
    for procedure, operation in (
        ("smoke-test", "smoke-test"),
        ("deploy", "deploy"),
        ("cohort", "batch"),
    ):
        binding = bindings["cas-" + procedure]
        assert binding["operations"] == [operation]
        assert binding["responsibility"] == procedure + "-procedure"
        assert binding["required"] is True
        assert binding["source"]["path"] == f"docs/development/operations/{procedure}.md"
    assert "cas-batch" not in bindings
    assert [item["id"] for item in bindings.values() if "batch" in item["operations"]] == [
        "cas-cohort"
    ]
    assert bindings["cas-azure-review"]["source"]["path"] == (
        "docs/development/operations/azure-review.md"
    )


@pytest.mark.parametrize("receipt_present", [False, True])
def test_policy_conformance_accepts_both_activation_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt_present: bool
) -> None:
    source_root = ROOT
    shutil.copytree(source_root / "docs", tmp_path / "docs")
    shutil.copytree(source_root / ".development-skills", tmp_path / ".development-skills")
    canonical = Path(".claude/skills/cas-code-review/SKILL.md")
    (tmp_path / canonical).parent.mkdir(parents=True)
    shutil.copyfile(source_root / canonical, tmp_path / canonical)
    shutil.copyfile(source_root / "CLAUDE.md", tmp_path / "CLAUDE.md")
    shutil.copyfile(source_root / "AGENTS.md", tmp_path / "AGENTS.md")
    receipt = tmp_path / ".development-skills/activation-receipt.md"
    receipt.unlink(missing_ok=True)
    if receipt_present:
        receipt.write_text("Synthetic fixture only; no live authority evidence.\n")
    assert receipt.exists() is receipt_present
    module = __import__(__name__, fromlist=["ROOT"])
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "PROPOSED", tmp_path / "docs/development/proposed")
    test_core_operations_have_required_project_policy()
    test_candidate_selection_is_explicit_and_needs_no_activation_receipt()
