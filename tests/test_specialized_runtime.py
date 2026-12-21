"""Source routing contracts; actual agent obedience is separately observed in trials."""

import json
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


LAUNCH_CONTRACT = "project-policy/references/cohort-launch.md"
COHORT_ENTRY_POINTS = [
    "docs/development/distribution/skills/cohort/SKILL.md",
    "docs/development/proposed/specialized-skills/cohort/SKILL.md",
]


def _section(text: str, heading: str) -> str:
    """The body of one second-level section, with line breaks folded to spaces."""
    return " ".join(text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0].split())


def test_cohort_phases_start_with_an_owner_command() -> None:
    cohort = (OPS / "cohort.md").read_text()
    invocation = _section(cohort, "Invocation")
    for command in ["plan <tickets>", "run <cohort-dir>", "land <cohort-dir>"]:
        assert f"`cohort {command}`" in invocation
    assert "Only the owner starts a phase" in invocation
    # The pasted message survives only as evidence of launches made before this procedure.
    authority = cohort.split("## Launch authority\n", 1)[1].split("\n## ", 1)[0]
    sources = {"cohort.md": cohort.replace(authority, "")}
    for path in sorted((OPS / "references").glob("*.md")):
        sources[path.name] = path.read_text()
    for entry in COHORT_ENTRY_POINTS:
        sources[entry] = (ROOT / entry).read_text()
    assert len(sources) == 8, sorted(sources)
    for name, source in sources.items():
        folded = " ".join(source.split())
        assert not re.search(r"launch message|(?<!cohort-)launch\.md|\bpastes?d?\b", folded), name


@pytest.mark.parametrize("phase", ["Run phase", "Land phase"])
def test_cohort_launch_check_precedes_every_effect(phase: str) -> None:
    body = _section((OPS / "cohort.md").read_text(), phase)
    check = body.index("**Launch check.** Apply [Launch authority](#launch-authority)")
    assert check < body.index("**Setup.**")
    assert body.index("worktree") > check
    assert "before any other work" in body[check : body.index("**Setup.**")]


def test_cohort_launch_authority_names_each_refusal_as_a_stop() -> None:
    authority = _section((OPS / "cohort.md").read_text(), "Launch authority")
    assert LAUNCH_CONTRACT in authority
    refusals = authority.split("**Refused.**", 1)[1].split("**", 1)[0]
    for refusal in [
        "an open choice",
        "a file that is not ready",
        "a hash that does not match",
        "only one file of the pair",
    ]:
        assert refusal in refusals
    assert "stops the phase before any worktree, dispatch, push or other effect" in refusals
    assert "Never recompute the hash" in refusals


def test_cohort_earlier_launch_needs_its_recorded_authority() -> None:
    authority = _section((OPS / "cohort.md").read_text(), "Launch authority")
    earlier = authority.split("**Neither file present.**", 1)[1]
    for requirement in [
        "`no_launch_pair`",
        "find the recorded launch message in `ledger.md`",
        "verify its SHA-256",
        "record in `ledger.md` that the phase relied on it",
        "goes back to the plan phase",
        "a pair that has since vanished is a stop",
        "Never convert",
    ]:
        assert requirement in earlier


def test_cohort_launch_template_is_released_shape_and_not_ready() -> None:
    templates = (OPS / "references/cohort-templates.md").read_text()
    body = templates.split("\n## launch.json\n", 1)[1].split("\n## ", 1)[0]
    launch = json.loads(body.split("```json\n", 1)[1].split("```", 1)[0])
    assert set(launch) == {"ready", "open_choices", "grants"}
    assert launch["ready"] is False
    assert launch["open_choices"]
    grants = launch["grants"]
    assert set(grants) == {"publication", "review", "merge", "halts", "worktrees"}
    assert grants["merge"] is False
    assert isinstance(grants["review"], str)
    for name in ("publication", "halts", "worktrees"):
        assert grants[name]
        assert all(isinstance(item, str) and item.strip() for item in grants[name]), name
    binding = templates.split("\n## ledger.json\n", 1)[1].split("\n## ", 1)[0]
    ledger = json.loads(binding.split("```json\n", 1)[1].split("```", 1)[0])
    assert set(ledger) == {"launch_sha256"}


@pytest.mark.parametrize("entry", COHORT_ENTRY_POINTS)
def test_cohort_entry_points_enforce_the_shared_phase_contract(entry: str) -> None:
    source = " ".join((ROOT / entry).read_text().split())
    assert f"`{LAUNCH_CONTRACT}`" in source
    assert source.index(LAUNCH_CONTRACT) < source.index("resolve operation `cohort`")


def test_cohort_merge_and_closure_stay_with_the_launch_grant_and_the_owner() -> None:
    cohort = (OPS / "cohort.md").read_text()
    land = _section(cohort, "Land phase")
    grant = (
        "the verified launch file grants merge (`merge` is `true`) and the owner started this"
        " land phase"
    )
    assert f"It merges only when {grant}" in _section(cohort, "Invocation")
    assert "Otherwise halt there and report." in land
    assert "Landing never closes a ticket." in land
    merge_sentences = [s for s in land.split(". ") if re.search(r"\bmerges?\b", s)]
    assert merge_sentences == [
        f"**Merge.** When {grant}, merge through the merge procedure"
        " once the pull request is `ready_for_merge`"
    ]
    for requirement in [
        "a digest that differs from the one the run recorded is a stop",
        "the launch authority governs",
        "Verify that every slice in `cohort.md` is settled",
        "A run that ended at a stop without a recorded cut is not landed.",
        "This review cannot be waived.",
    ]:
        assert requirement in land
    assert "or closes a ticket." in cohort.split("## Never", 1)[1]
    templates = (OPS / "references/cohort-templates.md").read_text()
    landing = " ".join(
        templates.split("\n## landing.md\n", 1)[1].split("\n## ledger.md\n", 1)[0].split()
    )
    assert "`merge` is `true` in the verified launch file and the owner started land" in landing
    worker = _section(templates, "worker.md")
    assert "run deployment workflows, merge, or answer for the owner." in worker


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
