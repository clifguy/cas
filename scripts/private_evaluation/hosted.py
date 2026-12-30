"""Run one approved evaluation as a hosted job and return its evidence.

The job reads its inputs from a private blob container and writes the run back to
it, whether the run completes, is refused or fails. The run itself is the ordinary
command in its own process, without the job's identity in its environment. The
copied vault lives only in the job's temporary files.

See docs/process/hosted-evaluation.md.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import quote

import httpx

from . import custody
from .refusals import Reason, Refused
from .settings import parse_settings

_CONTAINER = re.compile(r"https://[a-z0-9]{3,24}\.blob\.core\.windows\.net/[a-z0-9-]{3,63}")
_INPUT = re.compile(r"([a-z][a-z0-9_]*)/([a-z0-9][a-z0-9-]*)")
_EXECUTION = re.compile(r"[a-z0-9][a-z0-9-]*")
_INPUTS = ("settings.json", "queries.json", "approval.json")
#: What stays in the container: the disposable database, the run's scratch space and
#: its log. All can hold copied data; a database error quotes the row it refused.
_KEPT_BACK = {"pg", "tmp", "diagnostics.log"}
#: How long a run may take to stop in order before it is killed.
_STOP_SECONDS = 120.0
_LAST = ("failed.json", "complete.json")
_ATTEMPTS = 5
_STORAGE_SCOPE = "https://storage.azure.com/.default"
_DATABASE_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
_FAILED = "Private evaluation failed."
#: Everything the command may say. Any other text stays out of the job's log.
_SENTENCES = {f"Refused: {reason.value}" for reason in Reason} | {
    _FAILED,
    "Private evaluation completed.",
    "Private evaluation interrupted.",
}


def now() -> datetime:
    return datetime.now(UTC)


class StorageError(Exception):
    """The container did not accept a request. Carries no address or content."""


class EvidenceStore:
    """Reads and creates blobs in one container. It never replaces or deletes one."""

    def __init__(
        self,
        url: str,
        token: Callable[[], str],
        client: httpx.Client,
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        if not _CONTAINER.fullmatch(url):
            raise ValueError("not a blob container address")
        self._url = url
        self._token = token
        self._client = client
        self._pause = pause

    def _request(self, method: str, name: str, **options: Any) -> httpx.Response:
        headers = options.pop("headers", {})
        for attempt in range(_ATTEMPTS):
            if attempt:
                self._pause(2.0**attempt)
            try:
                answer = self._client.request(
                    method,
                    f"{self._url}/{quote(name)}",
                    headers={
                        "Authorization": f"Bearer {self._token()}",
                        "x-ms-version": "2023-11-03",
                        **headers,
                    },
                    follow_redirects=False,
                    **options,
                )
            except httpx.TransportError:
                continue
            if answer.status_code != 429 and answer.status_code < 500:
                return answer
        raise StorageError

    def read(self, name: str) -> bytes | None:
        answer = self._request("GET", name)
        if answer.status_code == 404:
            return None
        if answer.status_code != 200:
            raise StorageError
        return answer.content

    def create(self, name: str, data: bytes) -> None:
        answer = self._request(
            "PUT",
            name,
            content=data,
            headers={"x-ms-blob-type": "BlockBlob", "If-None-Match": "*"},
        )
        # A lost answer makes the retry find our own blob. Anyone else's differs.
        if answer.status_code in (409, 412) and self.read(name) == data:
            return
        if answer.status_code != 201:
            raise StorageError


def child_environment(before: Mapping[str, str]) -> dict[str, str]:
    """Drop the identity's coordinates. The hosted-runner markers must survive."""
    kept = {*custody.KEEP, "HOME", "CI", "GITHUB_ACTIONS"}
    return {k: v for k, v in before.items() if k in kept or k.startswith("LC_")}


def _execute(
    module: str, arguments: list[object], env: Mapping[str, str], limit: float | None = None
) -> str:
    """Run the command, passing on a request to stop. Return a fixed sentence.

    After ``limit`` seconds the command is asked to stop, and later made to.
    """
    child: subprocess.Popen[str] | None = None
    stopping = False

    def stop(number: int, frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True
        if child is not None:
            child.send_signal(signal.SIGTERM)

    before = signal.signal(signal.SIGTERM, stop)
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", module, *map(str, arguments)],
            env=child_environment(env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if stopping:
            child.send_signal(signal.SIGTERM)
        try:
            _, shown = child.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            child.send_signal(signal.SIGTERM)
            try:
                _, shown = child.communicate(timeout=_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                child.kill()
                _, shown = child.communicate()
    finally:
        signal.signal(signal.SIGTERM, before)
    lines = shown.strip().splitlines()
    return lines[-1] if lines and lines[-1] in _SENTENCES else _FAILED


def _prepare(source: Path, vault: str, files: Mapping[str, bytes | None], password: str) -> None:
    for name, data in files.items():
        if data is None:
            raise Refused(Reason.INPUT_MISSING)
        custody.write_new(source / name, data)
    if parse_settings(files["settings.json"] or b"").vault != vault:
        raise Refused(Reason.EXPERIMENT_INPUT)
    custody.write_new(source / "password", password.encode())


def _outcome(folder: Path | None, message: str) -> str:
    if folder is None:
        return "refused" if message.startswith("Refused: ") else "failed"
    if (folder / "complete.json").is_file():
        return "completed"
    if (folder / "failed.json").is_file():
        return json.loads((folder / "failed.json").read_bytes())["outcome"]
    # Killed outright, and the recovery that would have recorded it refused.
    return "abandoned"


def _evidence(output: Path, folder: Path) -> list[Path]:
    """The run's files, with the records that vouch for the others at the end."""
    found = [
        path
        for path in sorted(folder.rglob("*"))
        if path.is_file()
        and not path.is_symlink()
        and path.relative_to(folder).parts[0] not in _KEPT_BACK
    ]
    return sorted(found, key=lambda path: _LAST.index(path.name) + 1 if path.name in _LAST else 0)


def _evaluate(
    root: Path,
    vault: str,
    prefix: str,
    env: Mapping[str, str],
    store: EvidenceStore,
    password: Callable[[], str],
    module: str,
    limit: float | None,
) -> tuple[str, Path | None]:
    source, output = root / "in", root / "out"
    source.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    try:
        files = {name: store.read(f"{prefix}/{name}") for name in _INPUTS}
        _prepare(source, vault, files, password())
    except Refused as refused:
        return f"Refused: {refused.reason.value}", None
    except Exception:  # noqa: BLE001 -- the exception may quote a private value
        return _FAILED, None
    message = _execute(module, ["run", source, output], env, limit)
    folder = next(iter((output / "runs").glob("*")), None)
    if folder is not None and not any((folder / name).is_file() for name in _LAST):
        # Killed outright. This stops its server and records it as abandoned.
        _execute(module, ["recover", output, folder.name], env)
    return message, folder


def run_job(
    env: Mapping[str, str],
    store: EvidenceStore,
    password: Callable[[], str],
    *,
    base: Path = Path("/tmp"),  # noqa: S108 -- a fresh private directory is made inside
    module: str = "scripts.private_evaluation",
    limit: float | None = None,
) -> int:
    """Run the named inputs and store everything the run leaves behind."""
    named = _INPUT.fullmatch(env.get("EVALUATION_INPUT", ""))
    execution = env.get("CONTAINER_APP_JOB_EXECUTION_NAME", "")
    if env.get("CI") or env.get("GITHUB_ACTIONS"):
        print(f"Refused: {Reason.HOSTED_RUNNER.value}", file=sys.stderr)
        return 1
    if named is None or not _EXECUTION.fullmatch(execution):
        print("Refused: the job names no valid input.", file=sys.stderr)
        return 1
    vault, name = named.groups()
    started = now()
    root = Path(tempfile.mkdtemp(prefix="pe-", dir=base.resolve()))
    try:
        message, folder = _evaluate(
            root, vault, f"{vault}/inputs/{name}", env, store, password, module, limit
        )
        outcome = _outcome(folder, message)
        destination = f"{vault}/runs/{execution}"
        stored = {}
        for path in _evidence(root / "out", folder) if folder else ():
            data = path.read_bytes()
            relative = path.relative_to(root / "out" / "runs").as_posix()
            store.create(f"{destination}/{relative}", data)
            stored[relative] = custody.digest(data)
        record = {
            "format": 1,
            "input": f"{vault}/{name}",
            "run": folder.name if folder else None,
            "outcome": outcome,
            "message": message,
            "started_at": started.isoformat(),
            "finished_at": now().isoformat(),
            "build": {
                "version": env.get("SAGE_BUILD_VERSION"),
                "identity": env.get("SAGE_BUILD_IDENTITY"),
            },
            "files": stored,
        }
        store.create(f"{destination}/job.json", custody.encode(record))
    except Exception:  # noqa: BLE001 -- the exception may quote a private value
        print("The evidence could not be stored. This run has no complete record.", file=sys.stderr)
        return 1
    finally:
        try:
            shutil.rmtree(root)
        except OSError:
            # The error would name private files. They go with the container.
            print("The working files could not be removed.", file=sys.stderr)
    print(message)
    return 0 if outcome == "completed" else 1


def main() -> int:
    os.umask(0o077)
    try:
        from azure.identity import ManagedIdentityCredential

        credential = ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"])
        store = EvidenceStore(
            os.environ["EVALUATION_CONTAINER_URL"],
            lambda: credential.get_token(_STORAGE_SCOPE).token,
            httpx.Client(timeout=300),
        )
        limit = int(os.environ["EVALUATION_SECONDS"])
    except Exception:  # noqa: BLE001 -- the exception may quote a coordinate
        print("The evaluation job is not configured.", file=sys.stderr)
        return 1
    return run_job(
        os.environ, store, lambda: credential.get_token(_DATABASE_SCOPE).token, limit=limit
    )


if __name__ == "__main__":
    sys.exit(main())
