"""Adding a call: what is recorded already never changes, whatever the new call shows."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.replay import record as record_module
from tests.replay import replay as replay_module
from tests.replay.comparison import RULES, Answer, Finding
from tests.replay.planted import LISTING_CRASHES, invented_names, invented_value
from tests.replay.record import NotRecorded, file_text, record, write
from tests.replay.replay import Played, call_name, check, folder_faults, read_sequence, replay
from tests.replay.server import Server, this_checkout, version_3
from tests.replay.vault import VAULT, build_vault

OK = {"succeeded": True}
#: The kinds a value can have without being known before the call.
KINDS = [kind for kind, rule in RULES.kinds.items() if rule["patterns"]]


def _request(**request: Any) -> dict[str, Any]:
    operation = request.get("tool", "anything")
    return {"operation": operation, "expect": OK, "request": request}


def _put(root: Path, *names: str, at: int = 1, **recording: Any) -> None:
    """Write unanswered calls from number ``at`` on, and move the later ones up."""
    folder = root / "s"
    folder.mkdir(parents=True, exist_ok=True)
    later = [p for p in sorted(folder.iterdir()) if int(p.name[:2]) >= at]
    for path in reversed(later):
        path.rename(folder / f"{int(path.name[:2]) + len(names):02d}{path.name[2:]}")
    for i, name in enumerate(names, at):
        (folder / f"{i:02d}_{name}.json").write_text(json.dumps(recording))


def _texts(root: Path) -> dict[str, str]:
    """Every recorded file, by the name of its call without the number."""
    return {call_name(c): file_text(r) for c, r in read_sequence("s", root).items()}


# --- every kind of value, with invented answers -----------------------------------


def _value(kind: str, label: str) -> str:
    """A whole text that holds one value of ``kind``, in the form of its example."""
    example = RULES.kinds[kind]["example"]
    pattern = next(p for k, p in RULES.patterns if k == kind and p.search(example))
    found = pattern.search(example)
    assert found is not None
    start, end = found.span(1)
    return example[:start] + invented_value(kind, label) + example[end:]


@pytest.fixture
def answering(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Recording and replaying with these bodies, by call name, and no server."""
    bodies: dict[str, Any] = {}

    def play(server: Any, recordings: Mapping[str, Any], before: Any) -> Iterator[Played]:
        names = invented_names()
        for call in recordings:
            names.call = call_name(call)
            yield Played(call, Answer(200, bodies[names.call]), names)

    monkeypatch.setattr(record_module, "play", play)
    monkeypatch.setattr(record_module, "running_server", lambda *a, **k: contextlib.nullcontext())
    return bodies


def _record(root: Path, *, afresh: bool = False) -> dict[str, str]:
    made = record("s", None, root, afresh=afresh)  # type: ignore[arg-type]
    if not afresh:
        write(made, root)
    return {call_name(call): file_text(r) for call, r in made.items()}


def _replayed(root: Path) -> list[Finding]:
    recordings = read_sequence("s", root)
    return check(recordings, record_module.play(None, recordings, []))  # type: ignore[arg-type]


@pytest.mark.parametrize("kind", KINDS)
def test_added_call_changes_no_recording(
    kind: str, answering: dict[str, Any], tmp_path: Path
) -> None:
    """At the end, in the middle and at the start, with values of its own and shared ones."""
    one, two, three, four, five = (_value(kind, n) for n in ("one", "two", "three", "four", "5"))
    call = _request(method="GET", path="/x")
    answering |= {"first": {"a": one}, "second": {"a": one, "b": two, "k": {two: 1}}}
    _put(tmp_path, "first", "second", **call)
    _record(tmp_path)
    for at, name, body in (
        (3, "last", {"a": three, "b": two}),
        # Shows, before "second" does, a value that the recording of "second" names.
        (2, "middle", {"b": two, "c": four, "again": [four, two]}),
        (1, "start", {"a": one, "d": five}),
    ):
        kept = _texts(tmp_path)
        answering[name] = body
        _put(tmp_path, name, at=at, **call)
        made = _record(tmp_path)
        assert {k: made[k] for k in kept} == kept
        assert folder_faults(tmp_path) == []
        assert _replayed(tmp_path) == []
        # Recording everything again gives the same files.
        assert _record(tmp_path, afresh=True) == made
    # Each value has one name, and each name one value.
    names = {m[0] for text in _texts(tmp_path).values() for m in RULES.mark.finditer(text)}
    # The secret half of the example token is the same each time.
    assert len(names) == (6 if kind == "token" else 5)
    answering["middle"] = {"b": four, "c": two, "again": [four, two]}
    assert {f.call for f in _replayed(tmp_path)} >= {"s/03_middle"}


def test_value_sent_first_by_an_added_call_keeps_its_name(tmp_path: Path) -> None:
    """A name taken from the sending call would change when an earlier call sends it too."""
    from tests.replay.known_values import name_request

    names = invented_names()
    sent = "ab" * 32
    name_request(names, {"json": {"hash": f"sha256:{sent}"}})
    assert names.by_value[sent] == f"<hash sent {sent}>"


# --- with version 3 itself --------------------------------------------------------

ROOT = f"/sage_vaults/{VAULT}"
UPLOAD = {"vault_id": VAULT, "source": "/elsewhere/kite.md", "metadata": {"title": "Kite"}}
RECIPE = _request(mount="/mcp", tool="ingest_document", arguments=UPLOAD)
CRASH = _request(mount="/mcp", tool="list_staging_edges", arguments={"vault_id": VAULT})
CRASH["expect"] = {"refused": "internal_error"}
#: The server closes the connection after this one; the next call must not notice.
CRASH_REST = _request(method="GET", path=f"{ROOT}/staging-edges")
CRASH_REST["expect"] = {"refused": "Internal Server Error"}
CHAIN = _request(
    method="POST", path=f"{ROOT}/chain", json={"document_id": "<document opening3>_opening_hours"}
)
ARCHIVE = _request(
    method="POST",
    path=f"{ROOT}/lifecycles",
    json={"items": [{"document_id": "<document roof>_roof_repair", "action": "archive"}]},
)
SETTINGS: dict[str, Any] = {
    "extra_config": {"transfer": {"public_base_url": "https://sage.example.org"}},
    "planted_fault": LISTING_CRASHES,
}


@pytest.fixture
def out_of_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server offers upload recipes, whose tokens and times are never stored."""

    def build(server: Server, names: Any) -> Any:
        store = build_vault(server, names)
        server.put_caller_files_out_of_reach()
        return store

    monkeypatch.setattr(replay_module, "build_vault", build)


@pytest.mark.usefixtures("out_of_reach")
def test_version_3_sequence_grows_without_changing(tmp_path: Path) -> None:
    """Tokens, times and error references of version 3, added at each place."""

    def new(text: str) -> set[str]:
        return set(re.findall(r"<(\w+) new ", text))

    with version_3() as old:

        def extend() -> dict[str, str]:
            kept = {k: v for k, v in _texts(tmp_path).items() if "recorded_from" in v}
            made = record("s", old, tmp_path, **SETTINGS)
            write(made, tmp_path)
            texts = _texts(tmp_path)
            assert {k: texts[k] for k in kept} == kept
            return texts

        _put(tmp_path, "recipe", **RECIPE)
        _put(tmp_path, "crash", at=2, **CRASH)
        _put(tmp_path, "crash_rest", at=3, **CRASH_REST)
        _put(tmp_path, "chain", at=4, **CHAIN)
        texts = extend()
        assert new(texts["recipe"]) == {"token", "time"}
        assert new(texts["crash"]) == {"reference"}
        _put(tmp_path, "recipe_end", at=5, **RECIPE)
        _put(tmp_path, "crash_end", at=6, **CRASH)
        extend()
        _put(tmp_path, "recipe_middle", at=2, **RECIPE)
        _put(tmp_path, "crash_middle", at=2, **CRASH)
        texts = extend()
        assert len(texts) == 8

        again = record("s", old, tmp_path, afresh=True, **SETTINGS)
        assert {call_name(c): file_text(r) for c, r in again.items()} == texts

        # A write put before recorded calls changes what those see, so it is refused.
        _put(tmp_path, "archive", at=1, **ARCHIVE)
        with pytest.raises(NotRecorded, match="archive changed the stored data"):
            record("s", old, tmp_path, **SETTINGS)
        (tmp_path / "s" / "01_archive.json").unlink()
        for path in sorted((tmp_path / "s").iterdir()):
            path.rename(path.with_name(f"{int(path.name[:2]) - 1:02d}{path.name[2:]}"))
    assert replay("s", this_checkout(), tmp_path, **SETTINGS) == []


def test_list_of_calls_follows_a_new_number_and_a_new_sequence(
    answering: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A call put in the middle moves later ones; a lost one is still noticed."""
    listed = tmp_path / "recorded_calls.txt"
    listed.write_text("other/01_a\n")
    root = tmp_path / "recordings"
    monkeypatch.setattr(replay_module, "CALL_LIST", listed)
    monkeypatch.setattr(record_module, "CALL_LIST", listed)
    monkeypatch.setattr(record_module, "RECORDINGS", root)
    monkeypatch.setattr(record_module, "version_3", contextlib.nullcontext)
    call = _request(method="GET", path="/x")
    answering |= {name: {"a": 1} for name in ("first", "middle", "second")}

    def listed_after(sequence: str) -> list[str]:
        monkeypatch.setattr("sys.argv", ["record", sequence])
        record_module.main()
        return listed.read_text().splitlines()

    _put(root, "first", "second", **call)
    assert listed_after("s") == ["other/01_a", "s/01_first", "s/02_second"]
    _put(root, "middle", at=2, **call)
    expected = ["other/01_a", "s/01_first", "s/02_middle", "s/03_second"]
    assert listed_after("s") == expected
    (root / "new").mkdir()
    (root / "new" / "01_first.json").write_text(json.dumps(call))
    assert listed_after("new") == ["new/01_first", *expected]
    (root / "s" / "03_second.json").unlink()
    with pytest.raises(NotRecorded, match="s/03_second: is listed but has no file"):
        listed_after("s")
    with pytest.raises(NotRecorded, match="there is no sequence called t"):
        listed_after("t")
