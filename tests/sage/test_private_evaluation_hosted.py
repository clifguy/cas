"""The hosted job returns its evidence whatever happens, and nothing it copied."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from scripts.private_evaluation import hosted
from scripts.private_evaluation.custody import digest
from scripts.private_evaluation.settings import new_approval
from tests.helpers.private_evaluation import (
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

URL = "https://evidence.blob.core.windows.net/private"
STORAGE_TOKEN = "zz-storage-token"  # noqa: S105 -- invented


@dataclass
class Container:
    """A private blob container that can lose answers and refuse requests."""

    blobs: dict[str, bytes] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    lose_answers: int = 0
    refuse: bool = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {STORAGE_TOKEN}"
        name = unquote(request.url.path).removeprefix("/private/")
        if self.refuse:
            return httpx.Response(403)
        if request.method == "GET":
            found = self.blobs.get(name)
            return httpx.Response(404) if found is None else httpx.Response(200, content=found)
        assert request.method == "PUT"
        assert request.headers["if-none-match"] == "*"
        if name in self.blobs:
            return httpx.Response(409)
        self.blobs[name] = request.content
        self.order.append(name)
        if self.lose_answers:
            self.lose_answers -= 1
            return httpx.Response(503)
        return httpx.Response(201)

    def store(self) -> hosted.EvidenceStore:
        return hosted.EvidenceStore(
            URL,
            lambda: STORAGE_TOKEN,
            httpx.Client(transport=httpx.MockTransport(self.handle)),
            pause=lambda _: None,
        )


@dataclass
class Job:
    base: Path
    vault: str
    config: dict
    container: Container = field(default_factory=Container)
    password: str = SENTINELS["password"]

    def approve(self, **changes: object) -> None:
        self.config.update(changes)
        files = {
            "settings.json": json.dumps(self.config).encode(),
            "queries.json": json.dumps(queries()).encode(),
        }
        files["approval.json"] = new_approval(SENTINELS["reviewer"], *files.values(), hosted.now())
        for name, data in files.items():
            self.container.blobs[f"{self.vault}/inputs/first/{name}"] = data

    def run(self, module: str = "tests.helpers.private_evaluation", **changes: str) -> int:
        env = environment(
            EVALUATION_INPUT=f"{self.vault}/first",
            CONTAINER_APP_JOB_EXECUTION_NAME="job-one",
            IDENTITY_HEADER="zz-identity-header",
        )
        return hosted.run_job(
            env | changes,
            self.container.store(),
            lambda: self.password,
            base=self.base,
            module=module,
        )

    def evidence(self) -> dict[str, bytes]:
        prefix = f"{self.vault}/runs/job-one/"
        return {
            k.removeprefix(prefix): v
            for k, v in self.container.blobs.items()
            if k.startswith(prefix)
        }

    def record(self) -> dict:
        return json.loads(self.evidence()["job.json"])


@pytest.fixture
def invented(pg_dsn: str) -> Iterator[InventedSource]:
    with invented_source(pg_dsn) as made:
        yield made


@pytest.fixture
def job(invented: InventedSource) -> Iterator[Job]:
    with short_directory() as base:
        config = settings(
            vault=invented.vault, source=invented.source, postgres_bin=str(postgres_bin())
        )
        made = Job(base, invented.vault, config)
        made.approve()
        yield made
        assert not list(base.iterdir()), "the working directory was left behind"


def assert_quiet(capfd: pytest.CaptureFixture[str]) -> str:
    shown = "".join(capfd.readouterr())
    for word in (*SENTINELS.values(), STORAGE_TOKEN, "zz-identity-header"):
        assert word not in shown
    return shown


def test_completed_run_is_returned_and_still_verifies(
    job: Job, capfd: pytest.CaptureFixture[str]
) -> None:
    assert job.run() == 0
    assert "completed" in assert_quiet(capfd)
    record = job.record()
    assert record["outcome"] == "completed"
    assert record["input"] == f"{job.vault}/first"
    name = record["run"]
    files = {k: v for k, v in job.evidence().items() if k != "job.json"}
    assert record["files"] == {k: digest(v) for k, v in files.items()}

    # Downloaded into an output directory, the evidence passes the ordinary check.
    with short_directory() as base:
        output = private_directory(base / "out")
        private_directory(output / "runs")
        for path, data in files.items():
            target = output / "runs" / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            put(target, data)
        checked = command("verify", output, name)
        assert checked.returncode == 0, checked.stderr


def test_copied_data_and_tokens_are_never_stored(job: Job) -> None:
    assert job.run() == 0
    evidence = job.evidence()
    assert not [k for k in evidence if {"pg", "tmp"} & set(Path(k).parts)]
    for name, data in evidence.items():
        for word in (SENTINELS["password"], STORAGE_TOKEN, "zz-identity-header"):
            assert word.encode() not in data, name


def test_leftover_copies_and_unexpected_output_stay_private(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """A run that cannot tidy up, and that says something it should not."""
    (tmp_path / "untidy.py").write_text(
        "import sys, pathlib\n"
        "run = pathlib.Path(sys.argv[3], 'runs', 'one')\n"
        "for name in ('pg/data', 'tmp/vaults'):\n"
        "    (run / name).mkdir(parents=True)\n"
        f"    (run / name / 'rows').write_text('{SENTINELS['title']}')\n"
        "(run / 'failed.json').write_text('{\"outcome\": \"failed\"}')\n"
        f"sys.exit('{SENTINELS['query']}')\n"
    )
    with short_directory() as base:
        job = Job(base, "sample", settings(vault="sample"))
        job.approve()
        assert job.run("untidy", PYTHONPATH=str(tmp_path)) == 1
    assert_quiet(capfd)
    assert set(job.evidence()) == {"one/failed.json", "job.json"}
    assert job.record()["message"] == "Private evaluation failed."


def test_completion_records_are_stored_last(job: Job) -> None:
    assert job.run() == 0
    assert [Path(k).name for k in job.container.order[-2:]] == ["complete.json", "job.json"]


def test_a_failed_run_still_returns_its_evidence(
    job: Job, capfd: pytest.CaptureFixture[str]
) -> None:
    job.approve(experiment="crash")
    assert job.run() == 1
    assert_quiet(capfd)
    assert job.record()["outcome"] == "failed"
    names = {Path(k).name for k in job.evidence()}
    assert {"failed.json", "diagnostics.log", "settings.json"} <= names
    assert "complete.json" not in names


def test_a_refusal_before_the_run_starts_is_recorded(
    job: Job, capfd: pytest.CaptureFixture[str]
) -> None:
    job.container.blobs[f"{job.vault}/inputs/first/queries.json"] += b" "
    assert job.run() == 1
    assert "approval does not match" in assert_quiet(capfd)
    record = job.record()
    assert (record["outcome"], record["run"], record["files"]) == ("refused", None, {})
    assert "approval does not match" in record["message"]


def test_a_writer_is_refused_and_recorded(job: Job, invented: InventedSource) -> None:
    invented.admin("GRANT INSERT ON {}.documents TO {}", invented.vault, invented.role)
    assert job.run() == 1
    assert job.record()["outcome"] == "refused"
    assert "can change data" in job.record()["message"]


def test_a_missing_input_is_recorded(job: Job) -> None:
    del job.container.blobs[f"{job.vault}/inputs/first/approval.json"]
    assert job.run() == 1
    assert job.record()["outcome"] == "refused"


def test_inputs_filed_under_another_vault_are_refused(job: Job) -> None:
    for name in ("settings.json", "queries.json", "approval.json"):
        source = job.container.blobs[f"{job.vault}/inputs/first/{name}"]
        job.container.blobs[f"other/inputs/first/{name}"] = source
    assert job.run(EVALUATION_INPUT="other/first") == 1
    stored = json.loads(job.container.blobs["other/runs/job-one/job.json"])
    assert stored["outcome"] == "refused"
    assert not job.evidence()


@pytest.mark.parametrize("name", ["", "one", "../first", "a/b/c", "A/first", "a/first ", "a/../b"])
def test_an_invalid_input_name_touches_nothing(tmp_path: Path, name: str) -> None:
    container = Container()
    job = Job(tmp_path, "sample", {}, container)
    assert job.run(EVALUATION_INPUT=name) == 1
    assert not container.order


@pytest.mark.parametrize("marker", ["CI", "GITHUB_ACTIONS"])
def test_a_hosted_runner_is_refused(tmp_path: Path, marker: str) -> None:
    container = Container()
    assert Job(tmp_path, "sample", {}, container).run(**{marker: "true"}) == 1
    assert not container.order


def test_a_lost_answer_does_not_lose_or_duplicate_evidence(job: Job) -> None:
    job.container.lose_answers = 3
    assert job.run() == 0
    assert len(job.container.order) == len(set(job.container.order))


def test_existing_evidence_is_never_replaced(job: Job) -> None:
    assert job.run() == 0
    before = dict(job.container.blobs)
    assert job.run() == 1
    assert {k: job.container.blobs[k] for k in before} == before


def test_unwritable_storage_fails_the_job(job: Job, capfd: pytest.CaptureFixture[str]) -> None:
    job.container.refuse = True
    assert job.run() == 1
    assert_quiet(capfd)


def test_a_failure_to_sign_in_is_recorded(job: Job, capfd: pytest.CaptureFixture[str]) -> None:
    def refuse() -> str:
        raise RuntimeError(SENTINELS["crash"])

    env = environment(
        EVALUATION_INPUT=f"{job.vault}/first", CONTAINER_APP_JOB_EXECUTION_NAME="job-one"
    )
    assert hosted.run_job(env, job.container.store(), refuse, base=job.base) == 1
    assert_quiet(capfd)
    assert job.record()["outcome"] == "failed"


def test_the_run_cannot_reach_the_jobs_identity(job: Job) -> None:
    kept = hosted.child_environment(
        {
            "PATH": "/bin",
            "LC_ALL": "C",
            "CI": "true",
            "AZURE_CLIENT_ID": "x",
            "IDENTITY_ENDPOINT": "x",
            "IDENTITY_HEADER": "x",
            "EVALUATION_CONTAINER_URL": "x",
        }
    )
    assert kept == {"PATH": "/bin", "LC_ALL": "C", "CI": "true"}


def test_stopping_the_job_stops_the_run_and_returns_evidence(job: Job) -> None:
    job.approve(experiment="wait")

    def stop() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if list(job.base.rglob("waiting")):
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(0.05)

    before = signal.getsignal(signal.SIGTERM)
    watcher = threading.Thread(target=stop)
    watcher.start()
    try:
        assert job.run() == 1
    finally:
        watcher.join()
    assert job.record()["outcome"] == "interrupted"
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_killed_run_is_cleaned_up_and_recorded_as_abandoned(job: Job) -> None:
    job.approve(experiment="wait")

    def kill() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if list(job.base.rglob("waiting")):
                subprocess.run(["pkill", "-KILL", "-f", f" run {job.base}/"], check=True)
                return
            time.sleep(0.05)

    watcher = threading.Thread(target=kill)
    watcher.start()
    try:
        assert job.run() == 1
    finally:
        watcher.join()
    assert job.record()["outcome"] == "abandoned"
    assert not [k for k in job.evidence() if {"pg", "tmp"} & set(Path(k).parts)]


@pytest.mark.parametrize(
    "url",
    [
        "http://evidence.blob.core.windows.net/private",
        "https://evidence.example.com/private",
        "https://evidence.blob.core.windows.net/",
        "https://evidence.blob.core.windows.net/private/deeper",
        "https://evidence.blob.core.windows.net/private?sig=x",
        "https://user@evidence.blob.core.windows.net/private",
    ],
)
def test_only_a_plain_container_address_is_accepted(url: str) -> None:
    with pytest.raises(ValueError):
        hosted.EvidenceStore(url, lambda: "", httpx.Client())


def test_the_command_reports_bad_configuration_without_detail() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "scripts.private_evaluation.hosted"],
        capture_output=True,
        text=True,
        check=False,
        env=environment(EVALUATION_CONTAINER_URL="http://zz-private"),
        timeout=60,
    )
    assert done.returncode == 1
    assert (done.stdout, done.stderr) == ("", "The evaluation job is not configured.\n")
