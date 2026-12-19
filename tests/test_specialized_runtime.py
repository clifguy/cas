"""Source routing contracts; actual agent obedience is separately observed in trials."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OPS = ROOT / "docs/development/operations"


@pytest.mark.parametrize("name", ["deploy", "azure-review", "smoke-test", "cohort"])
def test_procedures_enter_actual_host_selector(name: str) -> None:
    source = (OPS / f"{name}.md").read_text()
    assert "[Runtime selection](references/runtime.md)" in source
    assert "references/codex-runtime.md" not in source
    assert "collaboration.spawn_agent" not in source
    for href in re.findall(r"\]\((references/[^)#]+)", source):
        assert (OPS / href).is_file(), href


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_selector_closes_over_both_host_adapters(host: str) -> None:
    source = (OPS / "references/runtime.md").read_text()
    assert f"({host}-runtime.md)" in source
    assert "project-policy/references/runtime.md" in source
    assert "actual executing host" in source
    assert "Unknown or ambiguous" in source
    assert "directory" in source
    adapter = (OPS / f"references/{host}-runtime.md").read_text()
    assert f"{host}-workflow-runtime.md" in adapter
    assert "terminal" in adapter


def test_cohort_contract_preserves_writer_and_completion_boundaries() -> None:
    source = (OPS / "references/runtime.md").read_text()
    for requirement in [
        "one active writer",
        "STATUS",
        "terminal",
        "focused continuation",
        "stopped",
        "requested",
        "observed",
        "wrong",
        "unknown",
    ]:
        assert requirement in source
    assert "## Cohort worker lifecycle" in source
    cohort = (OPS / "cohort.md").read_text()
    for heading in ["## Plan phase", "## Run phase", "## Land phase", "## Hosts"]:
        assert heading in cohort
    assert "worker lifecycle" in cohort
    assert "Fresh Codex" not in cohort


def test_cohort_merge_and_closure_stay_with_the_launch_grant_and_the_owner() -> None:
    cohort = (OPS / "cohort.md").read_text()
    land = cohort.split("## Land phase", 1)[1].split("\n## ", 1)[0]
    assert "It merges\nonly when that cohort's launch message explicitly grants merge" in cohort
    assert "When the launch message grants merge, merge through the merge procedure" in land
    assert "Otherwise halt there and report." in land
    assert "Landing never closes a ticket." in land
    sentences = [s.strip() for s in " ".join(land.split()).split(". ")]
    merge_sentences = [s for s in sentences if re.search(r"\bmerges?\b", s)]
    assert merge_sentences == [
        "**Merge.** When the launch message grants merge, merge through the merge procedure"
        " once the pull request is `ready_for_merge`"
    ]
    for requirement in [
        "Read the launch message from the ledger's launch block and verify its SHA-256;"
        " a mismatch is a stop",
        "the ledger copy governs",
        "Verify that every slice in `cohort.md` is settled",
        "A run that ended at a stop without a recorded cut is not landed.",
        "This review cannot be waived.",
    ]:
        assert requirement in " ".join(land.split())
    assert "or closes a ticket." in cohort.split("## Never", 1)[1]
    templates = (OPS / "references/cohort-templates.md").read_text()
    launch = templates.split("## launch.md", 1)[1].split("\n## ", 1)[0]
    assert "governs the run and the land phase" in launch
    assert "the draft landing pull request" in launch
    assert "4. Merge. <Merge is granted" in launch
    assert "Merge is not granted; landing halts at ready_for_merge.>" in launch
    worker = templates.split("## worker.md", 1)[1].split("\n## ", 1)[0]
    assert "run deployment workflows, merge, or answer for the owner." in " ".join(worker.split())


def test_deploy_uses_selected_wait_mechanics() -> None:
    source = (OPS / "deploy.md").read_text()
    assert "Silent-loop mechanics for Codex" not in source
    assert "available Codex execution/session" not in source
    assert "selected host adapter" in source
    for retained in [
        "3000-second",
        "120 seconds",
        "Do not reset the deadline",
        "one exact-SHA lookup",
        "stop the local watcher",
    ]:
        assert retained in source


@pytest.mark.parametrize("name", ["deploy", "azure-deploy-review", "cohort"])
def test_distribution_entrypoints_require_actual_host_selection(name: str) -> None:
    source = (ROOT / f"docs/development/distribution/skills/{name}/SKILL.md").read_text()
    assert "docs/development/operations/references/runtime.md" in source
    assert "actual executing host" in source
