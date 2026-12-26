"""Per-query evidence and completion records."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.private_evaluation import evidence
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import private_directory, put, short_directory

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


@pytest.fixture
def base() -> Iterator[Path]:
    with short_directory() as folder:
        yield folder


def refusal(call: Callable[[], object]) -> Reason:
    with pytest.raises(Refused) as caught:
        call()
    return caught.value.reason


def test_every_query_outcome_is_read_back(base: Path) -> None:
    path = base / "queries.jsonl"
    with evidence.QueryLog(path, ["1", "2"]) as log:
        log.scored("1", {"ranks": [1, 2], "score": 0.5})
        log.excluded("2", "target_outside_population", {"absent": ["x"]})
        assert log.finish() == {"scored": 1, "excluded": 1}
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows == [
        {"evidence": {"ranks": [1, 2], "score": 0.5}, "id": "1", "outcome": "scored"},
        {
            "evidence": {"absent": ["x"]},
            "id": "2",
            "outcome": "excluded",
            "reason": "target_outside_population",
        },
    ]


def test_missing_repeated_and_unapproved_queries_are_refused(base: Path) -> None:
    with evidence.QueryLog(base / "log", ["1", "2"]) as log:
        log.scored("1", {})
        assert refusal(log.finish) is Reason.QUERY_UNACCOUNTED
        assert refusal(lambda: log.scored("1", {})) is Reason.QUERY_REPEATED
        assert refusal(lambda: log.scored("3", {})) is Reason.QUERY_UNKNOWN
        assert refusal(lambda: log.excluded("2", " ", {})) is Reason.EVIDENCE_FORMAT


@pytest.mark.parametrize("value", [{1: "x"}, {"x": (1,)}, {"x": float("nan")}, {"x": object()}])
def test_evidence_json_cannot_represent_is_refused(base: Path, value: dict) -> None:
    with evidence.QueryLog(base / "log", ["1"]) as log:
        assert refusal(lambda: log.scored("1", value)) is Reason.EVIDENCE_FORMAT


def test_altered_log_is_noticed_before_completion(base: Path) -> None:
    with evidence.QueryLog(base / "log", ["1"]) as log:
        log.scored("1", {"x": 1})
        (base / "log").write_text('{"id": "1", "outcome": "scored", "evidence": {"x": 2}}\n')
        assert refusal(log.finish) is Reason.EVIDENCE_CHANGED


@pytest.fixture
def run(base: Path) -> Path:
    folder = private_directory(base / "run")
    put(folder / "manifest.json", {"experiment": "population-check"})
    put(folder / "queries.jsonl", b'{"id":"1"}\n')
    put(folder / "diagnostics.log", b"started\n")
    evidence.complete(folder, NOW)
    return folder


def test_completed_run_verifies(run: Path) -> None:
    evidence.verify(run)
    record = json.loads((run / "complete.json").read_text())
    assert record["files"] == {
        name: hashlib.sha256((run / name).read_bytes()).hexdigest()
        for name in ("manifest.json", "queries.jsonl")
    }
    (run / "diagnostics.log").write_text("the log may still grow")
    evidence.verify(run)


def test_altered_missing_and_added_evidence_fail_verification(run: Path) -> None:
    log = run / "queries.jsonl"
    original = log.read_bytes()
    log.write_bytes(original + b"\n")
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED
    log.write_bytes(original)
    evidence.verify(run)
    (run / "added").touch()
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED
    (run / "added").unlink()
    log.unlink()
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED
    # A link to identical bytes elsewhere is still not the evidence.
    same = run.parent / "same"
    same.write_bytes(original)
    log.symlink_to(same)
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED
    log.unlink()
    log.write_bytes(original)
    evidence.verify(run)
    os.mkfifo(run / "pipe")
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED


def test_run_without_completion_is_never_valid(run: Path) -> None:
    (run / "complete.json").unlink()
    assert refusal(lambda: evidence.verify(run)) is Reason.INCOMPLETE
