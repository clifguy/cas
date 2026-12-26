"""The command keeps private evidence inside the output root, whatever happens."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from scripts.private_evaluation import __main__ as cli
from scripts.private_evaluation import storage
from scripts.private_evaluation.refusals import Reason
from scripts.private_evaluation.settings import parse_settings
from tests.helpers.private_evaluation import (
    ROOT,
    SENTINELS,
    InventedSource,
    command,
    environment,
    invented_source,
    postgres_bin,
    private_directory,
    put,
    queries,
    settings,
    short_directory,
)


@dataclass
class Workspace:
    base: Path
    source: Path
    output: Path
    config: dict

    def env(self) -> dict[str, str]:
        return environment(HOME=str(self.base / "home"), TMPDIR=str(self.base / "system-tmp"))

    def call(self, *args: object) -> subprocess.CompletedProcess[str]:
        return command(*args, env=self.env())

    def approve(self, **changes: object) -> None:
        self.config.update(changes)
        put(self.source / "settings.json", self.config)
        (self.source / "approval.json").unlink(missing_ok=True)
        done = self.call("approve", self.source, "--reviewer", "Reviewer")
        assert done.returncode == 0, done.stderr

    def run(self) -> subprocess.CompletedProcess[str]:
        return self.call("run", self.source, self.output)

    def only_run(self) -> Path:
        (found,) = (self.output / "runs").iterdir()
        return found

    def assert_contained(self, *results: subprocess.CompletedProcess[str]) -> None:
        """No sentinel in terminal output or any file outside the two roots."""
        for result in results:
            for word in SENTINELS.values():
                assert word not in result.stdout + result.stderr
        assert not list((self.base / "home").rglob("*"))
        assert not list((self.base / "system-tmp").rglob("*"))


@pytest.fixture
def invented(pg_dsn: str) -> Iterator[InventedSource]:
    with invented_source(pg_dsn) as made:
        yield made


@pytest.fixture
def work(invented: InventedSource) -> Iterator[Workspace]:
    binaries = postgres_bin()
    with short_directory() as base:
        for name in ("home", "system-tmp"):
            private_directory(base / name)
        source = private_directory(base / SENTINELS["path"])
        output = private_directory(base / "out")
        put(source / "queries.json", queries())
        put(source / "password", SENTINELS["password"].encode())
        config = settings(vault=invented.vault, source=invented.source, postgres_bin=str(binaries))
        space = Workspace(base, source, output, config)
        space.approve()
        yield space


def test_full_run_is_verifiable_and_contained(work: Workspace) -> None:
    before = {p.name: p.read_bytes() for p in work.source.iterdir()}
    done = work.run()
    folder = work.only_run()
    assert done.returncode == 0, (folder / "diagnostics.log").read_text()
    assert (done.stdout, done.stderr) == ("", "Private evaluation completed.\n")
    checked = work.call("verify", work.output, folder.name)
    assert (checked.returncode, checked.stdout) == (0, "Verified: fresh run.\n")
    work.assert_contained(done, checked)

    rows = [json.loads(line) for line in (folder / "queries.jsonl").read_text().splitlines()]
    assert [(r["id"], r["outcome"], r.get("reason")) for r in rows] == [
        ("q1", "scored", None),
        ("q2", "excluded", "target_outside_population"),
    ]
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["mode"] == "fresh"
    assert [d["id"] for d in manifest["source"]["documents"]] == [
        "00000001_alpha",
        "00000002_beta",
    ]
    assert manifest["source"]["documents"][0]["source_content_hash"] == "sha256:00000001_alpha"
    assert manifest["source"]["vault_config_sha256"]
    assert manifest["software"]["commit"] and "psycopg" in manifest["software"]["packages"]
    assert manifest["software"]["uncommitted_changes"] in (True, False)
    assert set(manifest["inputs"]) == {"settings.json", "queries.json", "approval.json"}
    assert SENTINELS["password"] not in "".join(
        p.read_text(errors="replace") for p in work.output.rglob("*") if p.is_file()
    )
    assert not (folder / "pg").exists() and not (folder / "tmp").exists()
    assert {p.name: p.read_bytes() for p in work.source.iterdir()} == before
    for path in work.output.rglob("*"):
        assert path.stat().st_mode & 0o077 == 0


def test_crash_is_recorded_privately(work: Workspace) -> None:
    work.approve(experiment="crash")
    done = work.run()
    assert (done.returncode, done.stdout, done.stderr) == (1, "", "Private evaluation failed.\n")
    work.assert_contained(done)
    folder = work.only_run()
    assert (folder / "diagnostics.log").read_text().count(SENTINELS["crash"]) >= 3
    assert json.loads((folder / "failed.json").read_text())["outcome"] == "failed"
    assert not (folder / "complete.json").exists() and not (folder / "pg").exists()
    refused = work.call("verify", work.output, folder.name)
    assert refused.returncode == 1 and Reason.INCOMPLETE.value in refused.stderr


@pytest.mark.parametrize(
    ("experiment", "reason"),
    [
        ("forget", Reason.QUERY_UNACCOUNTED),
        ("escape", Reason.SNAPSHOT_LOST),
        (SENTINELS["query"], Reason.UNKNOWN_EXPERIMENT),
    ],
)
def test_invalid_run_never_completes(work: Workspace, experiment: str, reason: Reason) -> None:
    work.approve(experiment=experiment)
    done = work.run()
    assert (done.returncode, done.stderr) == (1, f"Refused: {reason.value}\n")
    work.assert_contained(done)
    assert not (work.only_run() / "complete.json").exists()


def test_sage_defaults_resolve_to_the_disposable_server(work: Workspace) -> None:
    work.approve(experiment="configuration")
    done = command(
        "run", work.source, work.output, env=work.env() | {"SAGE_PG_PASSWORD": "inherited"}
    )
    folder = work.only_run()
    assert done.returncode == 0, (folder / "diagnostics.log").read_text()
    row = json.loads((folder / "queries.jsonl").read_text().splitlines()[0])
    assert row["evidence"] == dict.fromkeys(("host", "pghost", "scratch"), str(folder / "pg")) | {
        "vaults": str(folder / "tmp" / "vaults"),
        "home": str(folder / "tmp"),
        "inherited": None,
        "mode": 0o600,
        "core": [0, 0],
    }


def test_stale_approval_is_refused_before_connecting(work: Workspace) -> None:
    work.config["source"]["port"] = 1
    put(work.source / "settings.json", work.config)
    done = work.run()
    assert done.stderr == f"Refused: {Reason.APPROVAL_STALE.value}\n"
    work.assert_contained(done)


def test_connection_failure_does_not_disclose_the_source(work: Workspace) -> None:
    work.config["source"]["port"] = 1
    work.approve()
    done = work.run()
    assert (done.returncode, done.stderr) == (1, "Private evaluation failed.\n")
    work.assert_contained(done)


def test_password_file_reaches_the_source_connection(
    work: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Observed directly, since a server may trust local logins without one."""
    seen = []

    async def connect(**arguments: object) -> None:
        seen.append(arguments.get("password"))
        raise ConnectionError

    monkeypatch.setattr(storage.psycopg.AsyncConnection, "connect", connect)
    chosen = parse_settings(json.dumps(work.config).encode())
    for data, expected in (
        (SENTINELS["password"].encode() + b"\n", SENTINELS["password"]),
        (None, None),
    ):
        (work.source / "password").unlink()
        if data:
            put(work.source / "password", data)
        root = os.open(work.source, os.O_RDONLY)
        try:
            password = cli._password(root)
        finally:
            os.close(root)
        with pytest.raises(ConnectionError):
            asyncio.run(cli._evaluate(work.output / "runs" / "one", chosen, [], password))
        assert seen.pop() == expected


def test_another_owner_cannot_use_the_output(work: Workspace) -> None:
    assert work.run().returncode == 0
    before = sorted(work.output.rglob("*"))
    work.approve(owner="zz-another")
    done = work.run()
    assert done.stderr == f"Refused: {Reason.OWNER_MISMATCH.value}\n"
    assert sorted(work.output.rglob("*")) == before


def test_approval_is_never_replaced(work: Workspace) -> None:
    before = (work.source / "approval.json").read_bytes()
    done = work.call("approve", work.source, "--reviewer", "Second")
    assert done.returncode == 1
    assert (work.source / "approval.json").read_bytes() == before


@pytest.mark.parametrize("args", [["run"], ["run", "x", "y", "zz-path-willow"], ["zz-path-willow"]])
def test_argument_errors_repeat_nothing(args: list[str]) -> None:
    done = command(*args)
    assert done.returncode == 2 and not done.stdout
    assert "zz-path-willow" not in done.stderr


@pytest.mark.parametrize("name", ["CI", "GITHUB_ACTIONS"])
def test_hosted_runners_are_refused(work: Workspace, name: str) -> None:
    done = command("run", work.source, work.output, env=work.env() | {name: "true"})
    assert done.stderr == f"Refused: {Reason.HOSTED_RUNNER.value}\n"
    assert not list(work.output.iterdir())


def _start(work: Workspace, marker: str = "waiting") -> tuple[subprocess.Popen[str], Path]:
    work.approve(experiment="wait")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.helpers.private_evaluation",
            "run",
            str(work.source),
            str(work.output),
        ],
        cwd=ROOT,
        env=work.env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and process.poll() is None:
        found = list(work.output.glob("runs/*/" + marker))
        if found:
            return process, next((work.output / "runs").iterdir())
        time.sleep(0.05)
    process.kill()
    pytest.fail(f"the run never started: {process.communicate()}")


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_interruption_stops_the_server_and_is_recorded(work: Workspace, sent: int) -> None:
    process, folder = _start(work)
    pid = storage.server_pid(folder / "pg")
    assert pid is not None
    process.send_signal(sent)
    out, err = process.communicate(timeout=60)
    assert (process.returncode, out, err) == (1, "", "Private evaluation interrupted.\n")
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not (folder / "pg").exists() and not (folder / "tmp").exists()
    assert json.loads((folder / "failed.json").read_text())["outcome"] == "interrupted"
    work.assert_contained(subprocess.CompletedProcess([], 1, out, err))


@pytest.mark.parametrize("experiment", ["steady", "stubborn"])
def test_signal_stops_an_experiment_only_where_it_awaits(work: Workspace, experiment: str) -> None:
    work.approve(experiment=experiment)
    done = work.run()
    assert (done.returncode, done.stderr) == (1, "Private evaluation interrupted.\n")
    folder = work.only_run()
    assert (folder / "undivided").exists() == (experiment == "steady")
    assert json.loads((folder / "failed.json").read_text())["outcome"] == "interrupted"
    assert not (folder / "manifest.json").exists() and not (folder / "pg").exists()


@pytest.mark.parametrize("crash", [False, True])
def test_signal_during_teardown_still_removes_the_server(work: Workspace, crash: bool) -> None:
    work.approve(experiment="teardown", parameters={"crash": crash})
    done = work.run()
    assert (done.returncode, done.stderr) == (
        (1, "Private evaluation failed.\n") if crash else (1, "Private evaluation interrupted.\n")
    )
    folder = work.only_run()
    assert not (folder / "pg").exists() and not (folder / "tmp").exists()


def test_signal_while_the_server_is_created_is_honoured_cleanly(work: Workspace) -> None:
    process, folder = _start(work, "pg/data/global")
    process.send_signal(signal.SIGTERM)
    out, err = process.communicate(timeout=60)
    assert (process.returncode, out, err) == (1, "", "Private evaluation interrupted.\n")
    assert json.loads((folder / "failed.json").read_text())["outcome"] == "interrupted"
    assert not (folder / "pg").exists() and not (folder / "waiting").exists()


def test_run_requires_separate_directories(work: Workspace) -> None:
    done = work.call("run", work.source, work.source)
    assert done.stderr == f"Refused: {Reason.ROOTS_OVERLAP.value}\n"


def test_unapproved_settings_cannot_claim_an_output(work: Workspace) -> None:
    archive = private_directory(work.base / "archive")
    put(archive / "results.json", {})
    put(work.source / "settings.json", work.config | {"owner": "zz-mistake"})
    for done in (work.run(), work.call("import-history", work.source, archive, work.output)):
        assert done.stderr == f"Refused: {Reason.APPROVAL_STALE.value}\n"
    assert not list(work.output.iterdir())
    work.approve()
    assert work.run().returncode == 0


def test_model_identity_is_in_the_manifest(work: Workspace) -> None:
    model = {"name": "invented-model", "revision": "abc123"}
    work.approve(experiment="finish", model=model)
    assert work.run().returncode == 0
    assert json.loads((work.only_run() / "manifest.json").read_text())["model"] == model


def test_second_signal_does_not_cut_cleanup_short(work: Workspace) -> None:
    work.approve(experiment="repeated")
    done = work.run()
    assert (done.returncode, done.stderr) == (1, "Private evaluation interrupted.\n")
    folder = work.only_run()
    assert storage.server_pid(folder / "pg") is None and not (folder / "pg").exists()


def test_signal_after_completion_leaves_a_valid_run(work: Workspace) -> None:
    work.approve(experiment="late")
    done = work.run()
    assert (done.returncode, done.stderr) == (0, "Private evaluation completed.\n")
    folder = work.only_run()
    assert not (folder / "failed.json").exists()
    assert work.call("verify", work.output, folder.name).returncode == 0


def test_signal_before_completion_stops_the_run(work: Workspace) -> None:
    work.approve(experiment="closing")
    done = work.run()
    assert (done.returncode, done.stderr) == (1, "Private evaluation interrupted.\n")
    assert not (work.only_run() / "complete.json").exists()


def test_recovery_never_follows_a_redirected_run(work: Workspace) -> None:
    work.approve(experiment="crash")
    work.run()
    kept = work.only_run().rename(work.base / "kept")
    private_directory(kept / "tmp")
    name = "20260101T000000-abcdef"
    (work.output / "runs" / name).symlink_to(kept)
    done = work.call("recover", work.output, name)
    assert done.stderr == f"Refused: {Reason.ROOT_PATH.value}\n"
    assert (kept / "tmp").exists()


def test_input_changed_during_a_run_is_refused(work: Workspace) -> None:
    work.approve(experiment="tamper", parameters={"path": str(work.source / "queries.json")})
    done = work.run()
    assert (done.returncode, done.stderr) == (1, f"Refused: {Reason.INPUT_CHANGED.value}\n")
    assert not (work.only_run() / "complete.json").exists()


def test_redirected_run_folder_is_refused(work: Workspace) -> None:
    elsewhere = private_directory(work.base / "elsewhere")
    assert work.run().returncode == 0
    (work.output / "runs").rename(work.base / "kept")
    (work.output / "runs").symlink_to(elsewhere)
    done = work.run()
    assert done.stderr == f"Refused: {Reason.ROOT_PATH.value}\n"
    assert not list(elsewhere.iterdir())


def test_killed_run_is_recovered_but_never_completed(work: Workspace) -> None:
    process, folder = _start(work)
    pid = storage.server_pid(folder / "pg")
    assert pid is not None
    busy = work.call("recover", work.output, folder.name)
    assert busy.stderr == f"Refused: {Reason.OUTPUT_BUSY.value}\n"
    process.kill()
    process.communicate(timeout=60)
    assert storage.server_pid(folder / "pg") == pid
    done = work.call("recover", work.output, folder.name)
    assert (done.returncode, done.stdout) == (0, "Recovered: the run is abandoned.\n")
    assert storage.server_pid(folder / "pg") is None
    assert not (folder / "pg").exists() and not (folder / "tmp").exists()
    assert json.loads((folder / "failed.json").read_text())["outcome"] == "abandoned"
    assert work.call("verify", work.output, folder.name).returncode == 1
    work.assert_contained(busy, done)


def test_completed_run_is_not_recoverable(work: Workspace) -> None:
    assert work.run().returncode == 0
    name = work.only_run().name
    done = work.call("recover", work.output, name)
    assert done.stderr == f"Refused: {Reason.ALREADY_FINISHED.value}\n"
    assert work.call("verify", work.output, name).returncode == 0


@pytest.mark.parametrize("name", ["../out", "absent", "", "."])
def test_run_names_cannot_leave_the_output(work: Workspace, name: str) -> None:
    assert work.run().returncode == 0
    done = work.call("verify", work.output, name)
    assert done.stderr == f"Refused: {Reason.UNKNOWN_RUN.value}\n"


def test_history_accepts_only_a_private_archive_outside_the_output(work: Workspace) -> None:
    assert work.run().returncode == 0
    fresh = work.only_run()
    archive = private_directory(work.base / "archive")
    put(archive / "results.json", {})
    link = work.base / "link"
    link.symlink_to(archive)
    inside = private_directory(work.output / "input")
    for path in work.source.iterdir():
        put(inside / path.name, path.read_bytes())
    for source, chosen, reason in (
        (work.source, fresh, Reason.ROOTS_OVERLAP),
        (work.source, work.output, Reason.ROOTS_OVERLAP),
        (work.source, work.base, Reason.ROOTS_OVERLAP),
        (work.source, link, Reason.ROOT_PATH),
        (inside, archive, Reason.ROOTS_OVERLAP),
    ):
        done = work.call("import-history", source, chosen, work.output)
        assert done.stderr == f"Refused: {reason.value}\n"
    archive.chmod(0o750)
    done = work.call("import-history", work.source, archive, work.output)
    assert done.stderr == f"Refused: {Reason.ROOT_ACCESS.value}\n"
    assert not (work.output / "history").exists()
    archive.chmod(0o700)
    assert work.call("import-history", work.source, archive, work.output).returncode == 0


def test_history_and_export_commands(work: Workspace) -> None:
    archive = private_directory(work.base / "archive")
    put(archive / "results.json", {"note": SENTINELS["query"]})
    moved = work.call("import-history", work.source, archive, work.output)
    assert moved.returncode == 0, moved.stderr
    (history,) = (work.output / "history").iterdir()
    seen = work.call("verify", work.output, history.name)
    assert seen.stdout == "Verified: historical reuse, not a fresh run.\n"

    assert work.run().returncode == 0
    prepared = work.call("export-candidate", work.output, work.only_run().name)
    assert prepared.returncode == 0, prepared.stderr
    (folder,) = (work.output / "exports").iterdir()
    public = work.base / "public.json"
    early = work.call("export-release", work.output, folder.name, public)
    assert early.returncode == 1 and not public.exists()
    from scripts.private_evaluation.custody import digest

    put(
        folder / "authorization.json",
        {
            "authorized_by": "Owner",
            "authorized_at": "2026-01-01T00:00:00Z",
            "candidate_sha256": digest((folder / "candidate.json").read_bytes()),
        },
    )
    inside = work.call("export-release", work.output, folder.name, work.output / "public.json")
    assert inside.stderr == f"Refused: {Reason.EXPORT_DESTINATION.value}\n"
    nested = private_directory(work.output / "nested") / "public.json"
    deeper = work.call("export-release", work.output, folder.name, nested)
    assert deeper.stderr == f"Refused: {Reason.EXPORT_DESTINATION.value}\n"
    relative = work.call("export-release", work.output, folder.name, "../public.json")
    assert relative.stderr == f"Refused: {Reason.EXPORT_DESTINATION.value}\n"
    respelled = work.base / work.output.name.upper()
    if respelled.exists():  # Only where names ignore case.
        same = work.call("export-release", work.output, folder.name, respelled / "public.json")
        assert same.stderr == f"Refused: {Reason.EXPORT_DESTINATION.value}\n"
    folder.chmod(0o755)
    exposed = work.call("export-release", work.output, folder.name, public)
    assert exposed.stderr == f"Refused: {Reason.ROOT_ACCESS.value}\n"
    folder.chmod(0o700)
    final = work.call("export-release", work.output, folder.name, public)
    assert final.returncode == 0, final.stderr
    assert not any(word in public.read_text() for word in SENTINELS.values())
    work.assert_contained(moved, seen, prepared, early, inside, final)


def test_no_workflow_runs_or_uploads_private_evaluation() -> None:
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    uploads = 0
    for path in workflows:
        for job in yaml.safe_load(path.read_text())["jobs"].values():
            for step in job.get("steps", []):
                assert "private_evaluation" not in json.dumps(step), path.name
                if "upload-artifact" in step.get("uses", ""):
                    uploads += 1
                    # A whole-workspace or temporary-root upload would sweep up any run.
                    for entry in str(step["with"]["path"]).split():
                        assert entry.strip("./") not in ("", "tmp", "*", "**"), path.name
                        assert not entry.rstrip("/").endswith(("runner.temp }}", "workspace }}"))
    assert uploads > 0
