"""Private evaluation commands. See docs/process/private-evaluation.md."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import secrets
import shutil
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import yaml

from . import custody, evidence, interruption, storage
from .experiments import REGISTRY, RunContext
from .interruption import Interrupted
from .refusals import Reason, Refused
from .settings import Settings, check_approval, new_approval, parse_queries, parse_settings

_NAME = re.compile(r"[0-9]{8}T[0-9]{6}-[0-9a-f]{6}")
_INPUTS = ("settings.json", "queries.json", "approval.json")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Omit argparse's message, which repeats the arguments."""
        self.exit(2, "Invalid command. Use --help.\n")


def _now() -> datetime:
    return datetime.now(UTC)


def _new_name() -> str:
    return f"{_now():%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"


@contextmanager
def _output(path: Path) -> Iterator[Path]:
    """Hold an output for one command."""
    root = custody.open_root(path)
    try:
        custody.lock(root)
        yield path
    finally:
        os.close(root)


def _existing(output: Path, name: str) -> Path:
    folder = output / "runs" / name
    if not _NAME.fullmatch(name) or not folder.is_dir():
        raise Refused(Reason.UNKNOWN_RUN)
    custody.check_root(folder)
    return folder


def _read_inputs(root: int, names: tuple[str, ...]) -> dict[str, bytes]:
    return {name: custody.read_private(root, name) for name in names}


def _password(root: int) -> str | None:
    try:
        return custody.read_private(root, "password").decode().rstrip("\r\n")
    except Refused as refused:
        if refused.reason is Reason.INPUT_MISSING:
            return None
        raise


async def _evaluate(
    folder: Path, settings: Settings, queries: list[dict[str, Any]], password: str | None
) -> dict[str, Any]:
    experiment = REGISTRY.get(settings.experiment)
    if experiment is None:
        raise Refused(Reason.UNKNOWN_EXPERIMENT)
    from .experiments import VALIDATORS

    if validate := VALIDATORS.get(settings.experiment):
        validate(settings, queries)
    async with storage.open_source(settings, password) as source:
        with interruption.allowed():
            population = await storage.resolve_population(source, settings)
        async with storage.disposable_server(settings.postgres_bin, folder / "pg") as server:
            with evidence.QueryLog(folder / "queries.jsonl", [q["id"] for q in queries]) as log:
                context = RunContext(settings, queries, population, source, server, log)
                with interruption.allowed():
                    await experiment(context)
                outcomes = log.finish()
    return {
        "experiment": settings.experiment,
        "model": None if settings.model is None else asdict(settings.model),
        "outcomes": outcomes,
        "source": {
            "snapshot": source.identity._asdict(),
            "server_version": population.server_version,
            "vault_config_sha256": population.vault_config_sha256,
            "documents": population.documents,
        },
        "disposable_server_version": server.version,
    }


def _run_inside(folder: Path, source: int, inputs: dict[str, bytes]) -> None:
    """Everything after output is private. Any exception here is safe to log."""
    os.environ.clear()
    os.environ.update(custody.private_environment(_ENVIRONMENT, folder))
    (folder / "tmp").mkdir(mode=0o700)
    started = _now()
    custody.write_new(
        folder / "stack-config.yaml",
        yaml.safe_dump(storage.stack_configuration(folder / "pg")).encode(),
    )
    for name in _INPUTS:
        custody.write_new(folder / name, inputs[name])
    settings = parse_settings(inputs["settings.json"])
    queries = parse_queries(inputs["queries.json"])
    result = asyncio.run(_evaluate(folder, settings, queries, _password(source)))
    if _read_inputs(source, _INPUTS) != inputs:
        raise Refused(Reason.INPUT_CHANGED)
    shutil.rmtree(folder / "tmp")
    manifest = result | {
        "format": 1,
        "started_at": started.isoformat(),
        "finished_at": _now().isoformat(),
        "inputs": {name: custody.digest(data) for name, data in inputs.items()},
        "software": evidence.software(),
    }
    custody.write_new(folder / "manifest.json", custody.encode(manifest))
    # The last chance to stop. A later signal is noted but cannot leave a run
    # both finished and interrupted.
    interruption.check()
    evidence.complete(folder, _now())


def _run(source_path: Path, output_path: Path) -> str:
    custody.check_roots(source_path, output_path)
    source = custody.open_root(source_path)
    with _output(output_path) as output:
        inputs = _read_inputs(source, _INPUTS)
        check_approval(
            inputs["approval.json"], inputs["settings.json"], inputs["queries.json"], _now()
        )
        interruption.install()
        folder = custody.private_folder(output, "runs") / _new_name()
        folder.mkdir(mode=0o700)
        os.chdir(folder)
        terminal = custody.redirect_output(folder / "diagnostics.log")
        outcome, message = "failed", "Private evaluation failed.\n"
        reason = error = None
        try:
            _run_inside(folder, source, inputs)
            outcome, message = "completed", "Private evaluation completed.\n"
        except Refused as refused:
            traceback.print_exc()
            error = _outline(refused)
            outcome, reason = "refused", refused.reason
            message = f"Refused: {refused.reason.value}\n"
        except Interrupted as interrupted:
            traceback.print_exc()
            error = _outline(interrupted)
            outcome, message = "interrupted", "Private evaluation interrupted.\n"
        except BaseException as exc:
            traceback.print_exc()
            error = _outline(exc)
        if outcome != "completed":
            shutil.rmtree(folder / "tmp", ignore_errors=True)
            _record_failure(folder, outcome, reason, error)
        # The log stays in place for output that arrives while Python exits.
        os.write(terminal, message.encode())
        raise SystemExit(0 if outcome == "completed" else 1)


def _outline(error: BaseException) -> list[dict[str, Any]]:
    """Where an error and its causes arose. Their messages can quote private values."""
    found: list[dict[str, Any]] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        kind = type(current)
        found.append(
            {
                "type": f"{kind.__module__}.{kind.__qualname__}",
                "at": [
                    f"{frame.f_code.co_filename}:{line} {frame.f_code.co_name}"
                    for frame, line in traceback.walk_tb(current.__traceback__)
                ],
            }
        )
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return found


def _record_failure(
    folder: Path,
    outcome: str,
    reason: Reason | None = None,
    error: list[dict[str, Any]] | None = None,
) -> None:
    custody.write_new(
        folder / "failed.json",
        custody.encode(
            {
                "outcome": outcome,
                "reason": reason.name if reason else None,
                "error": error,
                "recorded_at": _now().isoformat(),
            }
        ),
    )


def _approve(source_path: Path, reviewer: str) -> str:
    source = custody.open_root(source_path)
    inputs = _read_inputs(source, ("settings.json", "queries.json"))
    parse_settings(inputs["settings.json"])
    parse_queries(inputs["queries.json"])
    record = new_approval(reviewer, *inputs.values(), _now())
    try:
        custody.write_new(source_path / "approval.json", record)
    except FileExistsError as exc:
        raise Refused(Reason.APPROVAL_EXISTS) from exc
    return "Approval recorded for the current settings and queries."


def _verify(path: Path, name: str) -> str:
    with _output(path) as output:
        evidence.verify(_existing(output, name))
    return "Verified: the run is complete and unchanged."


def _recover(path: Path, name: str) -> str:
    # The lock is what proves the run's own process is gone.
    with _output(path) as output:
        folder = _existing(output, name)
        if os.path.lexists(folder / "complete.json"):
            raise Refused(Reason.ALREADY_FINISHED)
        storage.stop_abandoned(folder / "pg")
        if (folder / "tmp").exists():
            shutil.rmtree(folder / "tmp")
        if not os.path.lexists(folder / "failed.json"):
            _record_failure(folder, "abandoned")
    return "Recovered: the run is abandoned."


_ENVIRONMENT = dict(os.environ)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m scripts.private_evaluation", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, action: Callable[..., str], text: str, **arguments: type) -> None:
        command = commands.add_parser(name, help=text, description=text)
        for argument, kind in arguments.items():
            command.add_argument(argument, type=kind)
        command.set_defaults(action=action, names=tuple(arguments))

    add("approve", _approve, "Approve the settings and queries.", input=Path, reviewer=str)
    add("run", _run, "Run the approved experiment.", input=Path, output=Path)
    add("verify", _verify, "Check that a run is intact.", output=Path, run=str)
    add("recover", _recover, "Clean up after a killed run.", output=Path, run=str)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    os.umask(0o077)
    try:
        if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
            raise Refused(Reason.HOSTED_RUNNER)
        print(arguments.action(*(getattr(arguments, name) for name in arguments.names)))
        return 0
    except Refused as refused:
        print(f"Refused: {refused.reason.value}", file=sys.stderr)
    except Exception:
        # The exception may quote a private value or path.
        print("Private evaluation failed.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Private evaluation interrupted.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
