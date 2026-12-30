"""A forward deployment builds only a commit that CI has tested.

``gh`` is replaced by answers in the forge's own shape, so every case is offline.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Final

import pytest

from deploy import recovery_images, source_ci
from tests.infra._workflow import workflow

REPO: Final[str] = "example/cas"
LANDED: Final[str] = "a" * 40
PARENT: Final[str] = "b" * 40
HEAD: Final[str] = "c" * 40
OTHER: Final[str] = "d" * 40


def _run(number: int, sha: str, event: str, **changes: Any) -> dict[str, Any]:
    row = {
        "id": number,
        "run_number": number,
        "run_attempt": 1,
        "head_sha": sha,
        "head_branch": "main" if event == "push" else "topic",
        "head_repository": {"full_name": REPO},
        "event": event,
        "path": ".github/workflows/ci.yml",
        "status": "completed",
        "conclusion": "success",
        "html_url": f"https://example.test/runs/{number}",
    }
    return {**row, **changes}


PENDING: Final[dict[str, Any]] = {"status": "in_progress", "conclusion": None}


def _merged(head: str, base: str) -> str:
    return f"2026-01-01T00:00:01.0Z HEAD is now at 1202ecb Merge {head} into {base}\n"


class Forge:
    """The forge's answers: a landed pull request, tested on the base it landed on."""

    def __init__(self) -> None:
        self.main = [_run(20, LANDED, "push", **PENDING)]
        self.pull = [_run(10, HEAD, "pull_request")]
        self.pulls = [
            {
                "merge_commit_sha": LANDED,
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "main"},
                "head": {"sha": HEAD},
            }
        ]
        self.main_jobs = [
            {"id": 1, "name": "lint", "conclusion": "success"},
            {"id": 2, "name": "eslint", "conclusion": "skipped"},
            {"id": 3, "name": "test", "conclusion": None},
        ]
        self.jobs = [
            {"id": 7, "name": "container / build", "conclusion": "success"},
            {"id": 8, "name": "test", "conclusion": "success"},
        ]
        self.log = "\x1b[36mchecking out\x1b[0m\n" + _merged(HEAD, PARENT) + "next line\n"
        self.broken = ""

    def run(self, *args: str) -> str:
        assert args[:2] == ("gh", "api")
        path = args[2].removeprefix(f"repos/{REPO}/")
        if self.broken and self.broken in path:
            raise subprocess.CalledProcessError(1, args)
        assert args[3:] == (("--allow-escape-sequences",) if path.endswith("/logs") else ())
        return self.log if path == "actions/jobs/7/logs" else json.dumps(self.at(path))

    def at(self, path: str) -> dict | list:
        if path.startswith("actions/workflows/ci.yml/runs?"):
            if f"event=push&head_sha={LANDED}&" in path:
                return {"workflow_runs": self.main}
            assert f"event=pull_request&head_sha={HEAD}&" in path, path
            return {"workflow_runs": self.pull}
        return {
            f"commits/{LANDED}/pulls": self.pulls,
            f"commits/{LANDED}": {"parents": [{"sha": PARENT}]},
            "actions/runs/10/jobs?per_page=100": {"jobs": self.jobs},
            "actions/runs/20/jobs?per_page=100": {"jobs": self.main_jobs},
        }[path]


@pytest.fixture
def forge(monkeypatch: pytest.MonkeyPatch) -> Forge:
    answers = Forge()
    monkeypatch.setattr(source_ci, "run", answers.run)
    return answers


def test_a_passing_main_run_is_enough(forge: Forge) -> None:
    forge.main = [_run(20, LANDED, "push")]
    forge.pulls = []
    assert source_ci.evidence(REPO, LANDED).endswith("/runs/20")


@pytest.mark.parametrize("main", ["pending", "absent"])
def test_a_pull_request_run_of_the_same_content_is_enough(forge: Forge, main: str) -> None:
    if main == "absent":
        forge.main = []
    assert source_ci.evidence(REPO, LANDED).endswith("/runs/10")


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped", None])
def test_a_main_run_that_did_not_pass_outweighs_the_pull_request(
    forge: Forge, conclusion: str | None
) -> None:
    forge.main = [_run(20, LANDED, "push", conclusion=conclusion)]
    with pytest.raises(source_ci.NotTested, match="ended as .*runs/20"):
        source_ci.evidence(REPO, LANDED)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_an_unfinished_main_run_with_a_failed_job_outweighs_the_pull_request(
    forge: Forge, conclusion: str
) -> None:
    forge.main_jobs[0]["conclusion"] = conclusion
    with pytest.raises(source_ci.NotTested, match=rf"ended as {conclusion} \(lint\).*runs/20"):
        source_ci.evidence(REPO, LANDED)


def test_a_main_run_being_repeated_must_finish(forge: Forge) -> None:
    """A repeat follows an attempt that did not pass, which the new one has yet to answer."""
    forge.main = [_run(20, LANDED, "push", run_attempt=2, **PENDING)]
    with pytest.raises(source_ci.NotTested, match="being run again"):
        source_ci.evidence(REPO, LANDED)


def test_the_newest_run_decides_whatever_order_they_arrive_in(forge: Forge) -> None:
    passed, failed = _run(20, LANDED, "push"), _run(21, LANDED, "push", conclusion="failure")
    for rows in ([passed, failed], [failed, passed]):
        forge.main = rows
        with pytest.raises(source_ci.NotTested, match="runs/21"):
            source_ci.evidence(REPO, LANDED)


@pytest.mark.parametrize(
    "changes",
    [
        {"head_sha": OTHER},
        {"event": "schedule"},
        {"head_branch": "topic"},
        {"path": ".github/workflows/other.yml"},
        {"head_repository": {"full_name": "fork/cas"}},
    ],
    ids=lambda changes: next(iter(changes)),
)
def test_a_passing_run_of_something_else_does_not_count(
    forge: Forge, changes: dict[str, Any]
) -> None:
    forge.main = [{**_run(20, LANDED, "push"), **changes}]
    forge.pulls = []
    with pytest.raises(source_ci.NotTested, match="no run on main"):
        source_ci.evidence(REPO, LANDED)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"pulls": []}, id="no-pull-request"),
        pytest.param(
            {"jobs": [{"id": 7, "name": "container", "conclusion": "skipped"}]},
            id="images-not-built",
        ),
        pytest.param(
            {"jobs": [{"id": 7, "name": "container / build", "conclusion": "failure"}]},
            id="images-failed",
        ),
        pytest.param(
            {"pull": [_run(10, HEAD, "pull_request", conclusion="failure")]}, id="run-failed"
        ),
        pytest.param({"pull": [_run(10, HEAD, "pull_request", **PENDING)]}, id="run-pending"),
        pytest.param(
            {
                "pull": [
                    _run(10, HEAD, "pull_request"),
                    _run(11, HEAD, "pull_request", conclusion="failure"),
                ]
            },
            id="newer-run-failed",
        ),
        pytest.param(
            {"pull": [_run(10, HEAD, "pull_request", head_repository={"full_name": "fork/cas"})]},
            id="run-from-a-fork",
        ),
        pytest.param(
            {"pull": [_run(10, HEAD, "pull_request", head_repository=None)]},
            id="run-from-a-deleted-fork",
        ),
        pytest.param({"log": _merged(HEAD, OTHER)}, id="tested-on-another-base"),
        pytest.param({"log": _merged(OTHER, PARENT)}, id="tested-another-head"),
        pytest.param(
            {"log": _merged(HEAD, PARENT) + _merged(HEAD, OTHER)}, id="checkouts-disagree"
        ),
        pytest.param({"log": "nothing here\n"}, id="no-checkout-line"),
    ],
)
def test_a_pull_request_run_that_did_not_test_the_landed_content_is_refused(
    forge: Forge, changes: dict[str, Any]
) -> None:
    for name, value in changes.items():
        assert hasattr(forge, name)
        setattr(forge, name, value)
    with pytest.raises(source_ci.NotTested, match="gh run watch 20 --exit-status"):
        source_ci.evidence(REPO, LANDED)


@pytest.mark.parametrize(
    "row",
    [{"merge_commit_sha": OTHER}, {"merged_at": None}, {"base": {"ref": "topic"}}],
    ids=lambda row: next(iter(row)),
)
def test_only_the_pull_request_that_landed_as_this_commit_counts(
    forge: Forge, row: dict[str, Any]
) -> None:
    forge.pulls = [{**forge.pulls[0], **row}]
    with pytest.raises(source_ci.NotTested, match="has not finished"):
        source_ci.evidence(REPO, LANDED)


def test_two_pull_requests_claiming_the_commit_settle_nothing(forge: Forge) -> None:
    forge.pulls = [forge.pulls[0], {**forge.pulls[0], "head": {"sha": OTHER}}]
    with pytest.raises(source_ci.NotTested, match="has not finished"):
        source_ci.evidence(REPO, LANDED)


@pytest.mark.parametrize("broken", ["/pulls", "event=pull_request", "runs/10/jobs?", "/logs"])
def test_unreadable_pull_request_evidence_leaves_the_wait_for_main(
    forge: Forge, broken: str
) -> None:
    forge.broken = broken
    with pytest.raises(source_ci.NotTested, match="gh run watch 20") as refused:
        source_ci.evidence(REPO, LANDED)
    assert not isinstance(refused.value, source_ci.Unreadable)


@pytest.mark.parametrize("broken", ["event=push", "runs/20/jobs?"])
def test_an_unreadable_state_is_refused_even_with_the_override(forge: Forge, broken: str) -> None:
    forge.broken = broken
    with pytest.raises(source_ci.Unreadable):
        source_ci.require(REPO, LANDED, allow_untested=True)


@pytest.mark.parametrize("sha", ["main", LANDED[:7], LANDED + "\n", ""])
def test_a_commit_must_be_named_in_full(forge: Forge, sha: str) -> None:
    with pytest.raises(source_ci.Unreadable):
        source_ci.evidence(REPO, sha)


def test_the_override_deploys_and_says_so(forge: Forge, capsys: pytest.CaptureFixture[str]) -> None:
    forge.main = [_run(20, LANDED, "push", conclusion="failure")]
    source_ci.require(REPO, LANDED, allow_untested=True)
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("::warning::")
    assert LANDED in line and "failure" in line and "/runs/20" in line

    with pytest.raises(source_ci.NotTested):
        source_ci.require(REPO, LANDED, allow_untested=False)


# --- Where the workflow applies it ------------------------------------------


@pytest.fixture
def dispatched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A forward dispatch from main; returns where the mode is written."""
    output = tmp_path / "output"
    for key, value in {
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_SHA": LANDED,
        "GITHUB_OUTPUT": str(output),
        "ALLOW_RED_MAIN": "false",
        "RECOVERY_RUN": "",
        "RECOVERY_ATTEMPT": "",
        "RECOVERY_PREPARATION": "",
        "REBUILD_RECOVERY": "false",
        "PREPARE_ONLY": "false",
        "VECTOR_UPDATE": "false",
    }.items():
        monkeypatch.setenv(key, value)
    return output


@pytest.mark.parametrize("prepare", ["false", "true"])
def test_an_untested_commit_selects_no_mode(
    forge: Forge, dispatched: Path, monkeypatch: pytest.MonkeyPatch, prepare: str
) -> None:
    """The build runs on the mode, so a refusal must not write one."""
    monkeypatch.setenv("PREPARE_ONLY", prepare)
    forge.pulls = []
    with pytest.raises(source_ci.NotTested):
        recovery_images.main("dispatch")
    assert not dispatched.exists()

    monkeypatch.setenv("ALLOW_RED_MAIN", "true")
    recovery_images.main("dispatch")
    assert dispatched.read_text() == "mode=forward\n"


def test_a_tested_commit_goes_forward(forge: Forge, dispatched: Path) -> None:
    recovery_images.main("dispatch")
    assert dispatched.read_text() == "mode=forward\n"


@pytest.mark.parametrize("prepare,mode", [("false", "rollback"), ("true", "prepare")])
def test_recovery_does_not_ask_about_the_current_commit(
    forge: Forge, dispatched: Path, monkeypatch: pytest.MonkeyPatch, prepare: str, mode: str
) -> None:
    """It serves older images, and may be needed because this commit is broken."""
    forge.main = [_run(20, LANDED, "push", conclusion="failure")]
    for key, value in {
        "RECOVERY_RUN": "15",
        "RECOVERY_ATTEMPT": "1",
        "PREPARE_ONLY": prepare,
    }.items():
        monkeypatch.setenv(key, value)
    recovery_images.main("dispatch")
    assert dispatched.read_text() == f"mode={mode}\n"


def test_the_dispatch_job_can_read_what_the_check_asks_for() -> None:
    job = workflow("infra")["jobs"]["dispatch"]
    assert job["permissions"] == {
        "actions": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    assert job["steps"][-1]["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_the_image_job_the_check_names_exists() -> None:
    """A renamed job would silently end the use of pull-request runs."""
    caller, called = source_ci.IMAGE_JOB.split(" / ")
    job = workflow("ci")["jobs"][caller]
    assert "name" not in job
    assert job["uses"] == "./.github/workflows/build-images.yml"
    assert "name" not in workflow("build-images")["jobs"][called]
