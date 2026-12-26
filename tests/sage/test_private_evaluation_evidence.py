"""Per-query evidence, completion records, history, caches and exports."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.private_evaluation import evidence, export
from scripts.private_evaluation.cache import CacheIdentity, VectorCache
from scripts.private_evaluation.experiments import REGISTRY
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import SENTINELS, private_directory, put, short_directory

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
    put(folder / "manifest.json", {"mode": "fresh", "experiment": "population-check"})
    put(folder / "queries.jsonl", b'{"id":"1"}\n')
    put(folder / "diagnostics.log", b"started\n")
    evidence.complete(folder, NOW)
    return folder


def test_completed_run_verifies_as_fresh(run: Path) -> None:
    assert evidence.verify(run) == "fresh"
    record = json.loads((run / "complete.json").read_text())
    assert record["files"] == {
        name: hashlib.sha256((run / name).read_bytes()).hexdigest()
        for name in ("manifest.json", "queries.jsonl")
    }
    (run / "diagnostics.log").write_text("the log may still grow")
    assert evidence.verify(run) == "fresh"


def test_altered_missing_and_added_evidence_fail_verification(run: Path) -> None:
    log = run / "queries.jsonl"
    original = log.read_bytes()
    log.write_bytes(original + b"\n")
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED
    log.write_bytes(original)
    assert evidence.verify(run) == "fresh"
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
    assert evidence.verify(run) == "fresh"
    os.mkfifo(run / "pipe")
    assert refusal(lambda: evidence.verify(run)) is Reason.EVIDENCE_CHANGED


def test_run_without_completion_is_never_valid(run: Path) -> None:
    (run / "complete.json").unlink()
    assert refusal(lambda: evidence.verify(run)) is Reason.INCOMPLETE


@pytest.fixture
def archive(base: Path) -> Path:
    folder = private_directory(base / "archive")
    private_directory(folder / "nested")
    put(folder / "approval.json", b'{"approved_by": "earlier"}')
    put(folder / "nested" / "results.json", b"[1]")
    # A record that would mark a fresh run, had it not come from an archive.
    put(folder / "complete.json", {"mode": "fresh", "files": {}})
    return folder


def _state(folder: Path) -> dict[str, tuple[bytes, int, int]]:
    return {
        str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
        for p in folder.rglob("*")
        if p.is_file()
    }


def test_history_is_copied_unchanged_and_never_reads_as_fresh(base: Path, archive: Path) -> None:
    before = _state(archive)
    target = base / "history"
    evidence.import_history(archive, target, NOW)
    assert _state(archive) == before
    assert {k: v[0] for k, v in _state(target / "files").items()} == {
        k: v[0] for k, v in before.items()
    }
    assert evidence.verify(target) == "historical_reuse"
    assert not (target / "complete.json").exists()
    copied = target / "files" / "nested" / "results.json"
    assert copied.stat().st_mode & 0o777 == 0o400
    copied.chmod(0o600)
    copied.write_bytes(b"[2]")
    assert refusal(lambda: evidence.verify(target)) is Reason.EVIDENCE_CHANGED


def test_record_that_misstates_its_own_mode_is_refused(
    base: Path, run: Path, archive: Path
) -> None:
    evidence.import_history(archive, base / "history", NOW)
    for path, other in (
        (run / "complete.json", "historical_reuse"),
        (base / "history" / "record.json", "fresh"),
    ):
        evidence.verify(path.parent)
        put(path, json.loads(path.read_text()) | {"mode": other})
        assert refusal(lambda path=path: evidence.verify(path.parent)) is Reason.EVIDENCE_CHANGED


def test_history_never_overwrites_and_refuses_links(base: Path, archive: Path) -> None:
    evidence.import_history(archive, base / "history", NOW)
    with pytest.raises(FileExistsError):
        evidence.import_history(archive, base / "history", NOW)
    (archive / "elsewhere").symlink_to("/etc/hosts")
    assert (
        refusal(lambda: evidence.import_history(archive, base / "second", NOW)) is Reason.INPUT_FILE
    )


def test_history_changing_during_the_copy_is_refused(
    base: Path, archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = evidence.write_new

    def interfere(path: Path, data: bytes, mode: int = 0o600) -> None:
        write(path, data, mode)
        if path.name == "results.json":
            (archive / "nested" / "results.json").write_bytes(b"[9]")

    monkeypatch.setattr(evidence, "write_new", interfere)
    assert (
        refusal(lambda: evidence.import_history(archive, base / "history", NOW))
        is Reason.INPUT_CHANGED
    )
    assert not (base / "history" / "record.json").exists()


IDENTITY = CacheIdentity("owner", "deployment", "vault", "model", "revision", 3)


def test_cached_vectors_survive_reopening(base: Path) -> None:
    path = base / "vectors.sqlite"
    with VectorCache(path, IDENTITY) as cache:
        cache.put({"one": [1.0, 0.5, 0.25]})
    assert path.stat().st_mode & 0o777 == 0o600
    with VectorCache(path, IDENTITY) as cache:
        assert cache.get(["one", "two"]) == {"one": [1.0, 0.5, 0.25]}


@pytest.mark.parametrize("field", [f.name for f in dataclasses.fields(CacheIdentity)])
def test_cache_of_another_identity_is_refused_and_kept(base: Path, field: str) -> None:
    path = base / "vectors.sqlite"
    with VectorCache(path, IDENTITY) as cache:
        cache.put({"one": [1.0, 0.5, 0.25]})
    before = path.read_bytes()
    other = dataclasses.replace(IDENTITY, **{field: 4 if field == "dimension" else "other"})
    assert other.filename != IDENTITY.filename
    assert refusal(lambda: VectorCache(path, other)) is Reason.CACHE_MISMATCH
    assert path.read_bytes() == before


def test_cache_whose_creation_was_cut_short_is_built_again(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = base / "vectors.sqlite"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", lambda *_: pytest.fail("stopped"))
        with pytest.raises(pytest.fail.Exception):
            VectorCache(path, IDENTITY)
    assert not path.exists() and list(base.iterdir())
    with VectorCache(path, IDENTITY) as cache:
        cache.put({"one": [1.0, 0.5, 0.25]})
    assert [p.name for p in base.iterdir()] == [path.name]


def test_cache_refuses_foreign_files_and_bad_vectors(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (base / "other").write_bytes(b"not a cache")
    (base / "other").chmod(0o600)
    assert refusal(lambda: VectorCache(base / "other", IDENTITY)) is Reason.CACHE_MISMATCH
    (base / "link").symlink_to(base / "absent")
    assert refusal(lambda: VectorCache(base / "link", IDENTITY)) is Reason.CACHE_MISMATCH
    with VectorCache(base / "open", IDENTITY):
        (base / "open").chmod(0o640)
    assert refusal(lambda: VectorCache(base / "open", IDENTITY)) is Reason.CACHE_MISMATCH
    (base / "open").chmod(0o600)
    with monkeypatch.context() as patch:
        patch.setattr(os, "getuid", lambda: base.stat().st_uid + 1)
        assert refusal(lambda: VectorCache(base / "open", IDENTITY)) is Reason.CACHE_MISMATCH
    with VectorCache(base / "vectors", IDENTITY) as cache:
        for bad in ([1.0], [1.0, float("inf"), 0.0]):
            assert refusal(lambda bad=bad: cache.put({"x": bad})) is Reason.CACHE_VECTOR
        assert cache.get(["x"]) == {}


@pytest.fixture
def candidate(base: Path, run: Path) -> Path:
    folder = base / "export"
    export.prepare(run, folder)
    return folder


def authorize(folder: Path, **changes: object) -> None:
    record = {
        "authorized_by": "Owner",
        "authorized_at": "2026-06-01T11:00:00Z",
        "candidate_sha256": hashlib.sha256((folder / "candidate.json").read_bytes()).hexdigest(),
    }
    record.update(changes)
    put(folder / "authorization.json", record)


def test_authorized_export_contains_only_fixed_vocabulary(base: Path, candidate: Path) -> None:
    authorize(candidate)
    export.release(candidate, base / "public.json", NOW)
    known = REGISTRY["population-check"]
    assert json.loads((base / "public.json").read_text()) == {
        "format": 1,
        "experiment": known.name,
        "description": known.description,
        "metrics": list(known.metrics),
    }
    with pytest.raises(FileExistsError):
        export.release(candidate, base / "public.json", NOW)


def test_export_requires_a_current_authorization(base: Path, candidate: Path) -> None:
    target = base / "public.json"
    assert refusal(lambda: export.release(candidate, target, NOW)) is Reason.INPUT_MISSING
    for changes, reason in (
        ({"candidate_sha256": "0" * 64}, Reason.EXPORT_UNAUTHORIZED),
        ({"authorized_by": ""}, Reason.APPROVAL_REVIEWER),
        ({"authorized_at": "2026-06-01T11:00:00"}, Reason.APPROVAL_TIMEZONE),
        ({"note": "x"}, Reason.APPROVAL_FIELDS),
    ):
        authorize(candidate, **changes)
        assert refusal(lambda: export.release(candidate, target, NOW)) is reason
    assert not target.exists()


@pytest.mark.parametrize(
    "change",
    [
        {"experiment": SENTINELS["query"]},
        {"description": SENTINELS["query"]},
        {"metrics": [SENTINELS["query"]]},
        {"count": 3},
        {"format": 2},
    ],
)
def test_authorization_cannot_widen_the_vocabulary(
    base: Path, candidate: Path, change: dict
) -> None:
    value = json.loads((candidate / "candidate.json").read_text())
    put(candidate / "candidate.json", value | change)
    authorize(candidate)
    assert (
        refusal(lambda: export.release(candidate, base / "public.json", NOW))
        is Reason.EXPORT_VOCABULARY
    )
    assert not os.path.lexists(base / "public.json")


def test_only_a_verified_fresh_run_can_be_exported(base: Path, run: Path, archive: Path) -> None:
    evidence.import_history(archive, base / "history", NOW)
    assert (
        refusal(lambda: export.prepare(base / "history", base / "first"))
        is Reason.EXPORT_UNAUTHORIZED
    )
    (run / "queries.jsonl").write_bytes(b"changed")
    assert refusal(lambda: export.prepare(run, base / "second")) is Reason.EVIDENCE_CHANGED
    assert not (base / "first").exists() and not (base / "second").exists()
