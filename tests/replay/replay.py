"""Run one sequence of recorded calls on a fresh vault, and report every difference."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import yaml

from tests.replay.client import request_faults, send
from tests.replay.comparison import (
    Answer,
    Finding,
    Names,
    apply_differences,
    compare_answer,
    outcome,
    read_differences,
    surface_of,
)
from tests.replay.known_values import (
    Vaults,
    name_request,
    split_whole_seconds,
)
from tests.replay.server import VERSION_3, Checkout, Server, running_server
from tests.replay.vault import build_vault, copy_files, name_run

HERE: Final = Path(__file__).resolve().parent
RECORDINGS: Final = HERE / "recordings"
CALL_LIST: Final = HERE / "recorded_calls.txt"
DIFFERENCES: Final = HERE / "differences.yaml"
_FILE_NAME: Final = re.compile(r"(\d\d)_([a-z0-9_]+)\.json")
_SETTINGS: Final = "settings.yaml"
#: Every run makes these itself, so that none reaches another run's database.
_NOT_SETTABLE: Final = frozenset({"storage_backend", "postgres"})
_REQUEST_KEYS: Final = frozenset({"operation", "expect", "request"})
_ALL_KEYS: Final = _REQUEST_KEYS | {"recorded_from", "status", "body"}


def folder_faults(root: Path) -> list[str]:
    """Anything under ``recordings/`` that no sequence would pick up, and any gap."""
    folders = sorted(root.iterdir()) if root.is_dir() else []
    faults = [f"stray file: {p.name}" for p in folders if not p.is_dir()]
    folders = [p for p in folders if p.is_dir()]
    if not folders:
        faults.append("no recordings")
    for folder in folders:
        names = sorted(p.name for p in folder.iterdir())
        good = [m for n in names if (m := _FILE_NAME.fullmatch(n))]
        stray = [n for n in names if n != _SETTINGS and not _FILE_NAME.fullmatch(n)]
        faults += [f"stray file: {folder.name}/{n}" for n in stray]
        if not good:
            faults.append(f"empty sequence: {folder.name}")
        if [int(m[1]) for m in good] != list(range(1, len(good) + 1)):
            faults.append(f"the numbers in {folder.name} do not run from 01 without a gap")
        if len({m[2] for m in good}) != len(good):
            faults.append(f"two calls in {folder.name} have the same name")
    return faults


@dataclass(frozen=True)
class Settings:
    """What a sequence needs of its server beyond the usual."""

    #: Merged into the server's stack configuration.
    stack: Mapping[str, Any] = field(default_factory=dict)
    #: Whether the server, once the vault is built, cannot read the caller's files.
    caller_files_out_of_reach: bool = False


def read_settings(sequence: str, root: Path = RECORDINGS) -> Settings:
    """The settings of one sequence, from its ``settings.yaml`` if it has one.

    Raises:
        ValueError: The file holds anything but these two, or chooses a database.
    """
    path = root / sequence / _SETTINGS
    if not path.exists():
        return Settings()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    wanted = {"stack": dict, "caller_files_out_of_reach": bool}
    if not isinstance(data, dict) or not data or not set(data) <= set(wanted):
        raise ValueError(
            f"{sequence}/{_SETTINGS} may hold {' and '.join(wanted)}, and nothing else"
        )
    for name, value in data.items():
        if type(value) is not wanted[name]:
            raise ValueError(f"{sequence}/{_SETTINGS}: {name} is not a {wanted[name].__name__}")
    if taken := _NOT_SETTABLE & set(data.get("stack", {})):
        raise ValueError(f"{sequence}/{_SETTINGS}: a run makes its own {', '.join(taken)}")
    return Settings(**data)


def sequences(root: Path = RECORDINGS) -> list[str]:
    """The names of the recorded sequences. Raises when there is none."""
    found = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    if not found:
        raise FileNotFoundError(f"there are no recordings under {root.name}/")
    return found


def read_sequence(name: str, root: Path = RECORDINGS) -> dict[str, dict[str, Any]]:
    """The recordings of one sequence, in order, by call (``<sequence>/NN_<name>``)."""
    return {
        f"{name}/{path.stem}": json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / name).glob("*.json"))
    }


def read_all(root: Path = RECORDINGS) -> dict[str, dict[str, Any]]:
    """Every recording, by call."""
    return {call: r for name in sequences(root) for call, r in read_sequence(name, root).items()}


def listed_calls() -> list[str]:
    """Every call recorded so far, as ``recorded_calls.txt`` lists them."""
    return CALL_LIST.read_text(encoding="utf-8").split()


def recording_faults(recording: Mapping[str, Any], *, answered: bool = True) -> list[str]:
    """What is wrong with one recording file."""
    expected = _ALL_KEYS if answered else _REQUEST_KEYS
    if answered and recording.get("headers"):
        # Only an answer that has headers worth comparing holds them.
        expected |= {"headers"}
    if set(recording) != expected:
        return [f"has the keys {sorted(recording)}, not {sorted(expected)}"]
    request = recording["request"]
    faults = request_faults(request)
    if "tool" in request and request["tool"] != recording["operation"]:
        faults.append(f"is for {recording['operation']} but calls {request['tool']}")
    if not isinstance(recording["operation"], str) or not recording["operation"]:
        faults.append("names no operation")
    expect = recording["expect"]
    if not isinstance(expect, dict) or not (
        (expect.get("succeeded") is True and set(expect) <= {"succeeded", "item_errors"})
        or (set(expect) == {"refused"} and isinstance(expect["refused"], str))
    ):
        faults.append("does not say what must happen")
    if answered:
        if recording["recorded_from"] != VERSION_3:
            faults.append(f"was recorded from {recording['recorded_from']}")
        happened = outcome(surface_of(request), Answer(recording["status"], recording["body"]))
        if happened != expect:
            faults.append(f"expects {expect} but holds {happened}")
    return faults


@dataclass
class Played:
    """One call as it went: its answer, the names as they stood, and what the store showed."""

    call: str
    answer: Answer | None
    names: Names
    stored: list[Finding] = field(default_factory=list)


def call_name(call: str) -> str:
    """The name of a call without its sequence and number, for use in placeholders."""
    return re.sub(r"^\d\d_", "", call.rpartition("/")[2])


def play(
    server: Server,
    recordings: Mapping[str, Mapping[str, Any]],
    before: list[Finding],
    settings: Settings = Settings(),
) -> Iterator[Played]:
    """Build the vault, then send each request in turn.

    After each answer the server comes to rest and the stored values are named again,
    before the answer is compared. The last call also carries what was stored and never
    read back. ``before`` receives what was wrong with the stored
    values before the first call.
    """
    copy_files(server.files)
    names = name_run(server)
    vaults = Vaults(names, build_vault(server, names), server.fingerprints)
    before += vaults.before
    if settings.caller_files_out_of_reach:
        server.put_caller_files_out_of_reach()
    last = list(recordings)[-1]
    for call, recording in recordings.items():
        name = call_name(call)
        try:
            request = names.fill(recording["request"])
        except ValueError as exc:
            yield Played(call, None, names, [Finding("request", str(exc))])
            continue
        name_request(names, request)
        answer = send(server, request)
        server.settle()
        stored = vaults.after(name, answer.body)
        names.call = name
        yield Played(call, answer, names, stored + (vaults.faults() if call == last else []))


def check(
    recordings: Mapping[str, Mapping[str, Any]],
    played: Iterable[Played],
    entries: Sequence[Mapping[str, Any]] = (),
) -> list[Finding]:
    """Compare each call with its recording. Returns every difference no entry allows.

    A recording without an answer is a finding.
    """
    findings: list[Finding] = []
    compared: list[str] = []
    for one in played:
        found = list(one.stored)
        if one.call not in recordings:
            found.append(Finding("call", "has no recording"))
        elif one.call in compared:
            found.append(Finding("call", "replayed twice"))
        elif one.answer is not None:
            different = compare_answer(recordings[one.call], one.answer, one.names)
            different = [replace(f, call=one.call) for f in different]
            own = [e for e in entries if e["call"] == one.call]
            found += apply_differences(own, different, one.names)
            compared.append(one.call)
        findings += [replace(f, call=one.call) for f in found]
    missed = [call for call in recordings if call not in compared]
    return findings + [Finding("call", "not replayed", call=call) for call in missed]


def run_once(
    sequence: str,
    recordings: Mapping[str, Mapping[str, Any]],
    checkout: Checkout,
    settings: Settings = Settings(),
    extra: Mapping[str, Any] = MappingProxyType({}),
    entries: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[Finding], list[Finding]]:
    """Play one sequence once. Returns the differences, and apart the times on a whole second."""
    before: list[Finding] = []
    with running_server(checkout, settings.stack, **extra) as server:
        findings = check(recordings, play(server, recordings, before, settings), entries)
    findings = [replace(f, call=f"{sequence}/before the first call") for f in before] + findings
    return split_whole_seconds(findings)


def repeated(first: Sequence[Finding], second: Sequence[Finding]) -> list[Finding]:
    """The findings of ``first`` that ``second`` has in the same place."""
    places = {(f.call, f.path) for f in second}
    return [f for f in first if (f.call, f.path) in places]


def replay(
    sequence: str, checkout: Checkout, root: Path = RECORDINGS, **extra: Any
) -> list[Finding]:
    """Replay one sequence on ``checkout``. Returns every difference nothing allows.

    A time that falls exactly on a second is stored without a fraction, once in a
    million. So when a run has such a time, the sequence runs once more, and only a
    place where it happens again counts.
    """
    recordings = read_sequence(sequence, root)
    entries = read_differences(DIFFERENCES, read_all(root)) if root == RECORDINGS else []
    settings = read_settings(sequence, root)
    findings, whole_seconds = run_once(sequence, recordings, checkout, settings, extra, entries)
    if whole_seconds:
        again, whole_again = run_once(sequence, recordings, checkout, settings, extra, entries)
        findings += [f for f in again if f not in findings]
        findings += repeated(whole_seconds, whole_again)
    return findings
