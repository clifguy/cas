"""A release is one annotated tag on a commit CI has tested (CAS-ADR-008).

Making a release changes no file. The change records stay where they landed, and
the release publishes those its tag contains and no earlier release tag does. The
command is therefore held to four things: it tags only what the default branch
holds and CI has passed, it derives the version and notes itself, it changes
nothing unless told to publish, and a release it could not publish leaves no tag.

Each case runs against a repository with a real origin, because what is released
is what origin has. CI's verdict is the one stand-in; reading it is tested with
the deployment, which asks the same question.

The conflict property closes the file: two changes landing concurrently, each
touching a specification and recording itself, merge in either order, where the
counter scheme this replaces conflicted.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from deploy import source_ci
from scripts.substrate_changes import main, release_status, run_check
from tests.helpers.substrate_repo import (
    APP_SPEC,
    CATALOG,
    CORE_SPEC,
    MAJOR_RELEASES,
    MANIFEST,
    OTHER_SCHEMA,
    RECORDS_DIR,
    SubstrateRepo,
    make_real_substrate_repo,
    make_substrate_repo,
)

MINOR: dict[str, Any] = {
    "classification": "minor",
    "category": ["capability"],
    "summary": "Things carry a size.",
    "for_callers": "Thing responses now include size:\n#size is an integer.",
}
PATCH: dict[str, Any] = {
    "classification": "patch",
    "summary": "Update the application API wording.",
}


def _add_property(spec: dict[str, Any]) -> None:
    spec["components"]["schemas"]["Thing"]["properties"]["size"] = {
        "type": "integer",
        "description": "Size.",
    }


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every commit CI was asked about; it has passed all of them."""
    calls: list[tuple[str, str]] = []

    def passed(repo: str, sha: str) -> str:
        calls.append((repo, sha))
        return "CI passed on main"

    monkeypatch.setattr(source_ci, "evidence", passed)
    return calls


def _with_origin(repo: SubstrateRepo) -> SubstrateRepo:
    origin = repo.root.parent / "owner" / "name.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(origin))
    repo.git("remote", "add", "origin", str(origin))
    repo.git("push", "-q", "origin", "main", "--tags")
    return repo


@pytest.fixture
def ready(tmp_path: Path, asked: list[tuple[str, str]]) -> SubstrateRepo:
    """Origin's ``main`` carries a minor and a patch change since ``v1.0.0``."""
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("things-carry-a-size", **MINOR)
    repo.commit("a minor change lands")
    repo.edit_yaml(APP_SPEC, lambda s: s["info"].__setitem__("description", "Reworded."))
    repo.add_record("reword-app", **PATCH)
    repo.commit("a patch change lands")
    return _with_origin(repo)


def _release(repo: SubstrateRepo, *args: str) -> int:
    return main(["release", "--repo-root", str(repo.root), *args])


def _origin_tags(repo: SubstrateRepo) -> set[str]:
    listing = repo.git("ls-remote", "--tags", "--refs", "origin").stdout.splitlines()
    return {line.rpartition("/")[2] for line in listing}


def _tags(repo: SubstrateRepo) -> set[str]:
    return set(repo.git("tag", "--list").stdout.split())


def test_a_release_is_an_annotated_tag_on_origins_newest_commit(
    ready: SubstrateRepo, asked: list[tuple[str, str]]
) -> None:
    commit = ready.rev()
    ready.write_text("sage/app.py", "VALUE = 9\n")
    ready.commit("work that has not been pushed")

    assert _release(ready, "--push") == 0

    assert _origin_tags(ready) == {"v1.0.0", "v1.1.0"}
    assert ready.git("cat-file", "-t", "v1.1.0").stdout.strip() == "tag"
    assert ready.rev("v1.1.0^{commit}") == commit
    assert asked == [("owner/name", commit)]
    message = ready.git("tag", "-l", "--format=%(contents)", "v1.1.0").stdout
    assert message.startswith("CAS 1.1.0\n")
    assert f"- {MINOR['for_callers']}" in message
    assert f"- {RECORDS_DIR}/reword-app.yaml" in message
    assert ready.git("status", "--porcelain").stdout == ""
    status = release_status(ready.root, "origin/main")
    assert (status.latest_tag, status.records, status.minor_due) == ("v1.1.0", {}, False)


def test_without_push_the_notes_are_shown_and_nothing_is_tagged(
    ready: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _release(ready) == 0

    out = capsys.readouterr().out
    assert "v1.1.0" in out and MINOR["for_callers"] in out
    assert _tags(ready) == _origin_tags(ready) == {"v1.0.0"}


@pytest.mark.parametrize(
    ("args", "tag"), [((), "v3.17.0"), (("--major",), "v4.0.0")], ids=["minor", "major"]
)
def test_the_next_version_follows_the_last_one(
    ready: SubstrateRepo, args: tuple[str, ...], tag: str
) -> None:
    ready.git("tag", "-a", "v3.16.0", "-m", "earlier", "v1.0.0^{commit}")
    ready.git("push", "-q", "origin", "v3.16.0")

    assert _release(ready, *args, "--push") == 0
    assert tag in _origin_tags(ready)


def test_a_change_landed_from_another_clone_is_released(ready: SubstrateRepo) -> None:
    """What origin has decides, not this clone's last look at it."""
    newest = ready.rev()
    ready.git("update-ref", "refs/remotes/origin/main", "main~1")

    assert _release(ready, "--push") == 0
    assert ready.rev("v1.1.0^{commit}") == newest


def test_the_notes_follow_the_order_of_the_file_names(
    ready: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    ready.add_record("another-minor", **{**MINOR, "for_callers": "Read this first."})
    ready.commit("a second note lands")
    ready.git("push", "-q", "origin", "main")

    assert _release(ready) == 0

    out = capsys.readouterr().out
    expected = ["Read this first.", "Thing responses", "another-minor", "reword-app", "things-c"]
    positions = [out.index(text) for text in expected]
    assert positions == sorted(positions)


def test_a_record_corrected_later_is_not_released_uncorrected(
    ready: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = ready.rev()
    ready.add_record("things-carry-a-size", **{**MINOR, "for_callers": "Corrected."})
    ready.commit("the note is corrected")
    ready.git("push", "-q", "origin", "main")

    assert _release(ready, "--ref", earlier, "--push") == 1
    assert f"{RECORDS_DIR}/things-carry-a-size.yaml" in capsys.readouterr().err
    assert _release(ready, "--push") == 0


def test_a_conflicting_tag_is_named(
    ready: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    ready.git("tag", "-a", "v1.1.0", "-m", "published elsewhere")
    ready.git("push", "-q", "origin", "v1.1.0")
    ready.git("tag", "-d", "v1.1.0")
    ready.git("tag", "-a", "v1.1.0", "-m", "interrupted here")

    assert _release(ready, "--push") == 1
    assert "v1.1.0" in capsys.readouterr().err


def test_a_major_release_is_asked_for(ready: SubstrateRepo) -> None:
    assert _release(ready, "--major", "--push") == 0
    assert "v2.0.0" in _origin_tags(ready)


def test_an_earlier_commit_can_be_released(ready: SubstrateRepo) -> None:
    """Later changes wait for the next release."""
    earlier = ready.rev("HEAD~1")

    assert _release(ready, "--ref", earlier, "--push") == 0

    assert ready.rev("v1.1.0^{commit}") == earlier
    assert list(release_status(ready.root, "main").records) == ["reword-app.yaml"]


def test_a_commit_ci_has_not_passed_is_not_released(
    ready: SubstrateRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def untested(repo: str, sha: str) -> str:
        raise source_ci.NotTested("CI on main has not finished")

    monkeypatch.setattr(source_ci, "evidence", untested)

    assert _release(ready, "--push") == 1

    assert "CI on main has not finished" in capsys.readouterr().err
    assert _tags(ready) == _origin_tags(ready) == {"v1.0.0"}


def _branch_commit(repo: SubstrateRepo) -> list[str]:
    repo.checkout("feature", create=True)
    repo.commit("work on a branch")
    return ["--ref", "feature"]


def _already_released(repo: SubstrateRepo) -> list[str]:
    assert _release(repo, "--push") == 0
    return ["--major"]


def _older_than_a_release(repo: SubstrateRepo) -> list[str]:
    assert _release(repo, "--push") == 0
    return ["--ref", "main~1"]


def _tag_never_pushed(repo: SubstrateRepo) -> list[str]:
    repo.git("tag", "-a", "v1.1.0", "-m", "interrupted")
    return []


def _invalid_record(repo: SubstrateRepo) -> list[str]:
    repo.add_record("malformed", classification="patch")
    repo.commit("a malformed record lands")
    repo.git("push", "-q", "origin", "main")
    return []


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (_branch_commit, "is not a commit of origin/main"),
        (_already_released, "no change record is waiting"),
        (_older_than_a_release, "v1.1.0 already releases a later commit"),
        (_tag_never_pushed, "v1.1.0 exists only in this clone"),
        (_invalid_record, "change records are invalid"),
    ],
)
def test_a_release_is_refused(
    ready: SubstrateRepo, arrange: Any, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    args = arrange(ready)
    before = _origin_tags(ready)

    assert _release(ready, "--push", *args) == 1

    assert reason in capsys.readouterr().err
    assert _origin_tags(ready) == before


def test_no_minor_is_released_for_patches_alone(
    tmp_path: Path, asked: list[tuple[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.add_record("reword-app", **PATCH)
    repo.commit("a patch lands")
    _with_origin(repo)

    assert _release(repo, "--push") == 1
    assert "no minor release is due" in capsys.readouterr().err

    assert _release(repo, "--major", "--push") == 0
    assert "v2.0.0" in _origin_tags(repo)


def test_a_contract_change_no_minor_record_covers_is_refused(
    tmp_path: Path, asked: list[tuple[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_substrate_repo(tmp_path / "repo")
    repo.edit_yaml(CORE_SPEC, _add_property)
    repo.add_record("declare-size", **PATCH, detector_override={"reason": "Already returned."})
    repo.commit("an overridden change lands")
    _with_origin(repo)

    assert _release(repo, "--push") == 1
    assert "property-added" in capsys.readouterr().err


def test_a_push_origin_refuses_leaves_no_tag_and_can_be_repeated(ready: SubstrateRepo) -> None:
    hook = ready.root.parent / "owner" / "name.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    ready.git("--git-dir", str(hook.parents[1]), "config", "core.hooksPath", str(hook.parent))

    assert _release(ready, "--push") == 1
    assert _tags(ready) == {"v1.0.0"}

    hook.unlink()
    assert _release(ready, "--push") == 0
    assert "v1.1.0" in _origin_tags(ready)


def test_a_release_made_elsewhere_is_seen(
    ready: SubstrateRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _release(ready, "--push") == 0
    ready.git("tag", "-d", "v1.1.0")

    assert _release(ready, "--push") == 1
    assert "no change record is waiting: v1.1.0" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The conflict property
# ---------------------------------------------------------------------------


def _summary_line_indexes(text: str) -> list[int]:
    """Lines carrying a plain one-line summary, which can be extended in place."""
    plain = re.compile(r"^\s+summary: [A-Za-z][^#]*$")
    return [i for i, line in enumerate(text.splitlines()) if plain.match(line)]


def _reword_summary(repo: SubstrateRepo, which: int, suffix: str) -> None:
    lines = repo.read_text(CORE_SPEC).splitlines(keepends=True)
    index = _summary_line_indexes("".join(lines))[which]
    lines[index] = lines[index].rstrip("\n") + f" {suffix}\n"
    repo.write_text(CORE_SPEC, "".join(lines))


def _merges_cleanly(repo: SubstrateRepo, first: str, second: str) -> tuple[bool, str]:
    repo.checkout(f"merge-{first}-{second}", create=True, start="main")
    out = ""
    for branch in (first, second):
        result = repo.git("merge", "--no-edit", "-q", branch, check=False)
        out += result.stdout + result.stderr
        if result.returncode != 0:
            repo.git("merge", "--abort", check=False)
            return False, out
    return True, out


def test_concurrent_recorded_changes_merge_in_either_order(tmp_path: Path) -> None:
    repo = make_real_substrate_repo(tmp_path / "repo")
    assert len(_summary_line_indexes(repo.read_text(CORE_SPEC))) > 10

    for branch, which in (("a", 0), ("b", -1)):
        repo.checkout(branch, create=True, start="main")
        _reword_summary(repo, which, f"(reworded on {branch})")
        repo.add_record(f"reword-on-{branch}", classification="patch", summary=f"Reword {branch}.")
        repo.commit(f"change {branch}")
        assert CORE_SPEC in repo.git("diff", "--name-only", "main", "HEAD").stdout, (
            "control: each branch must change the specification"
        )
        assert run_check(repo.root, base="main", head="HEAD").errors == []

    assert _merges_cleanly(repo, "a", "b")[0]
    assert _merges_cleanly(repo, "b", "a")[0]


def test_the_counter_scheme_it_replaces_conflicts(tmp_path: Path) -> None:
    """Control: the harness detects a conflict, so the clean merge above means something."""
    repo = make_real_substrate_repo(tmp_path / "repo", legacy=True)

    for branch, which in (("a", 0), ("b", -1)):
        repo.checkout(branch, create=True, start="main")
        _reword_summary(repo, which, f"(reworded on {branch})")

        def bump(manifest: dict[str, Any], branch: str = branch) -> None:
            manifest["substrate_version"] = "1.1"
            core = next(
                e for e in manifest["schemas"] if e["path"] == "sage/sage_core_api.openapi.yaml"
            )
            core["version"] = f"0.9-{branch}"
            manifest["revision_history"].insert(
                0, {"version": "1.1", "date": "2026-01-02", "summary": f"Reword {branch}."}
            )

        repo.edit_json(MANIFEST, bump)
        repo.commit(f"change {branch}")
        assert CORE_SPEC in repo.git("diff", "--name-only", "main", "HEAD").stdout

    clean, output = _merges_cleanly(repo, "a", "b")

    assert not clean
    assert "manifest.json" in output


def test_fixture_constants_name_real_paths() -> None:
    """The fixture's paths are the script's paths; a drift would test a different layout."""
    from scripts import substrate_changes as sc

    assert sc.MANIFEST == MANIFEST
    assert set(sc.SPEC_PATHS) == {CORE_SPEC, APP_SPEC}
    assert sc.CATALOG_PATH == CATALOG
    assert sc.RECORDS_DIR == RECORDS_DIR
    assert sc.MAJOR_RELEASES == MAJOR_RELEASES
    assert OTHER_SCHEMA.startswith("docs/fs/")
