"""The evaluation image: separate from the production image, and able to run.

The structural checks always run. The ones that build the image need Docker and are
opt-in through ``SAGE_TEST_DOCKER=1``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.versions import postgres_client_major

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEXT = (_REPO_ROOT / "Dockerfile").read_text()
_IMAGE = "cas-sage-evaluation:pytest-smoke"
_PLATFORM = os.environ.get("SAGE_TEST_DOCKER_PLATFORM", "linux/amd64")

#: Creates the disposable server, the source's locale and a vault, as a run does.
_SERVER_PROBE = """
import asyncio, os, tempfile
from pathlib import Path
from scripts.private_evaluation import storage
from sage.adapters.embedding_nomic import NomicEmbeddingProvider

async def main():
    folder = Path(tempfile.mkdtemp()) / "pg"
    async with storage.disposable_server(Path(os.environ["BINARIES"]), folder) as server:
        locale = storage.Locale("c", "en_US.utf8", "en_US.utf8", None, None)
        database = await server.create_database("sample", locale)
        await database.create_vault("sample")
        assert storage.server_pid(folder)
        # Recovery reads this with a program that the base image must supply.
        assert storage.memory_attachments(*storage.recorded_memory(folder))
    NomicEmbeddingProvider()

asyncio.run(main())
"""


def _stages() -> dict[str, str]:
    parts = re.split(r"^FROM \S+ AS (\S+)$", _TEXT, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_production_stays_the_default_and_gains_nothing() -> None:
    stages = _stages()
    assert list(stages)[-1] == "runtime"
    assert "scripts/" not in stages["runtime"]
    assert not re.search(r"postgresql-\d+[\s\"]|pgvector", stages["runtime"])
    assert "--from=evaluation" not in stages["runtime"]


def test_server_versions_come_from_the_shared_declaration() -> None:
    stage = _stages()["evaluation"]
    assert "COPY versions.json" in stage
    assert '"postgresql-${major}-pgvector=${pgvector}-*"' in stage
    assert not re.search(r"postgresql-\d", stage), "a server version is restated"


def test_evaluation_runs_unprivileged_as_the_hosted_job() -> None:
    stage = _stages()["evaluation"]
    assert re.findall(r"^USER (\S+)$", stage, re.MULTILINE) == ["sage"]
    assert 'ENTRYPOINT ["python", "-m", "scripts.private_evaluation.hosted"]' in stage


docker = pytest.mark.skipif(
    os.environ.get("SAGE_TEST_DOCKER") != "1" or shutil.which("docker") is None,
    reason="container smoke is opt-in: set SAGE_TEST_DOCKER=1 with docker on PATH",
)


@pytest.fixture(scope="module")
def image() -> str:
    platform = ["--platform", _PLATFORM] if _PLATFORM else []
    subprocess.run(
        ["docker", "build", *platform, "--target", "evaluation", "-t", _IMAGE, str(_REPO_ROOT)],
        check=True,
    )
    return _IMAGE


def _run(options: list[str], image: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    platform = ["--platform", _PLATFORM] if _PLATFORM else []
    return subprocess.run(
        ["docker", "run", "--rm", "--network", "none", *platform, *options, image, *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


@docker
def test_unconfigured_job_refuses(image: str) -> None:
    done = _run([], image)
    assert (done.returncode, done.stderr) == (1, "The evaluation job is not configured.\n")


@docker
def test_disposable_server_locale_vault_and_model_work_offline(image: str) -> None:
    binaries = f"/usr/lib/postgresql/{postgres_client_major()}/bin"
    options = ["-e", f"BINARIES={binaries}", "--entrypoint", "python"]
    done = _run(options, image, "-c", _SERVER_PROBE)
    assert done.returncode == 0, done.stderr
