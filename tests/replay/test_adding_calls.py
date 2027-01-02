"""Adding a call: what is recorded already never changes, whatever the new call shows."""

from __future__ import annotations

import contextlib
import copy
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.replay import record as record_module
from tests.replay import replay as replay_module
from tests.replay.client import send
from tests.replay.comparison import RULES, Answer, Finding
from tests.replay.known_values import Vaults
from tests.replay.planted import (
    INVENTED,
    LISTING_CRASHES,
    TIMES_AHEAD,
    invented_names,
    invented_value,
)
from tests.replay.record import NotRecorded, file_text, record, write
from tests.replay.replay import Played, call_name, check, folder_faults, read_sequence, replay
from tests.replay.server import running_server, this_checkout, version_3
from tests.replay.vault import CONFIG, VAULT, build_vault, copy_files, name_run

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
    later = [p for p in sorted(folder.glob("*.json")) if int(p.name[:2]) >= at]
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

    def play(server: Any, recordings: Mapping[str, Any], *args: Any) -> Iterator[Played]:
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


def test_list_without_an_order_is_always_recorded_in_the_same_one(
    answering: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = {"operation": "anything", "path": "/rows", "reason": "no fixed order"}
    monkeypatch.setattr(record_module, "RULES", replace(RULES, unordered=(entry,)))
    monkeypatch.setattr("tests.replay.comparison.RULES", record_module.RULES)
    _put(tmp_path, "list", **_request(method="GET", path="/x"))
    known = {"rows": [{"n": 2, "at": _value("time", "b")}, {"n": 1, "at": _value("time", "a")}]}
    answering["list"] = known | {"other": [2, 1]}
    made = _record(tmp_path)
    answering["list"] = {"rows": known["rows"][::-1], "other": [2, 1]}
    assert _record(tmp_path, afresh=True) == made
    assert _replayed(tmp_path) == []
    answering["list"] = {"rows": known["rows"], "other": [1, 2]}
    assert [f.message for f in _replayed(tmp_path)] == ["list order changed"]


def test_value_listed_later_is_all_that_changes(
    answering: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A size or an order that was found to vary only after it was recorded."""
    _put(tmp_path, "size", **_request(method="GET", path="/x"))
    answering["size"] = {"rows": [{"n": 2}, {"n": 1}], "size": 5, "other": [2, 1], "count": 3}
    before = json.loads(_record(tmp_path)["size"])
    entry = {"operation": "anything", "reason": "it varies"}
    later = replace(
        RULES,
        unordered=({**entry, "path": "/rows"},),
        varying_numbers=({**entry, "path": "/size"},),
    )
    monkeypatch.setattr(record_module, "RULES", later)
    monkeypatch.setattr("tests.replay.comparison.RULES", later)
    answering["size"] = {**answering["size"], "rows": [{"n": 1}, {"n": 2}], "size": 6}
    made = _record(tmp_path)
    before["body"] |= {"rows": [{"n": 1}, {"n": 2}], "size": "<integer>"}
    assert json.loads(made["size"]) == before
    assert _record(tmp_path, afresh=True) == made
    answering["size"] = {**answering["size"], "count": 4}
    with pytest.raises(NotRecorded, match="/count: value changed"):
        _record(tmp_path)


@pytest.mark.parametrize("day", [0, -3, 3])
def test_todays_date_is_not_recorded(day: int, answering: dict[str, Any], tmp_path: Path) -> None:
    """It would be right today and wrong tomorrow."""
    date = (datetime.now(UTC) + timedelta(days=day)).date().isoformat()
    _put(tmp_path, "store", **_request(method="GET", path="/x"))
    answering["store"] = {"document": {"document_date": date}}
    if day:
        _record(tmp_path)
    else:
        with pytest.raises(NotRecorded, match=r"/document/document_date: holds today's date"):
            _record(tmp_path)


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
#: The server offers upload recipes, whose tokens and times are never stored.
OFFERS_RECIPES = """
stack: {transfer: {public_base_url: 'https://sage.example.org'}}
caller_files_out_of_reach: true
"""


def test_version_3_sequence_grows_without_changing(tmp_path: Path) -> None:
    """Tokens, times and error references of version 3, added at each place."""

    def new(text: str) -> set[str]:
        return set(re.findall(r"<(\w+) new ", text))

    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "settings.yaml").write_text(OFFERS_RECIPES)
    with version_3() as old:

        def extend() -> dict[str, str]:
            kept = {k: v for k, v in _texts(tmp_path).items() if "recorded_from" in v}
            made = record("s", old, tmp_path, planted_fault=LISTING_CRASHES)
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

        again = record("s", old, tmp_path, afresh=True, planted_fault=LISTING_CRASHES)
        assert {call_name(c): file_text(r) for c, r in again.items()} == texts

        # A write put before recorded calls changes what those see, so it is refused.
        _put(tmp_path, "archive", at=1, **ARCHIVE)
        with pytest.raises(NotRecorded, match="archive changed the stored data"):
            record("s", old, tmp_path, planted_fault=LISTING_CRASHES)
        (tmp_path / "s" / "01_archive.json").unlink()
        for path in sorted((tmp_path / "s").glob("*.json")):
            path.rename(path.with_name(f"{int(path.name[:2]) - 1:02d}{path.name[2:]}"))
    assert replay("s", this_checkout(), tmp_path, planted_fault=LISTING_CRASHES) == []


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
    monkeypatch.setattr(record_module, "confirm", lambda *a: None)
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


# --- a sequence with settings of its own, and one with a second vault -------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "stacks: {}",
        "stack: 1",
        "caller_files_out_of_reach: 1",
        "stack: {}\nother: 1",
        "stack: {postgres: {}}",
        "stack: {storage_backend: x}",
    ],
)
def test_wrong_settings_are_refused(text: str, tmp_path: Path) -> None:
    write(INVENTED, tmp_path)
    (tmp_path / "invented" / "settings.yaml").write_text(text)
    assert folder_faults(tmp_path) == []
    with pytest.raises(ValueError, match=r"invented/settings\.yaml"):
        replay("invented", this_checkout(), tmp_path)
    with pytest.raises(ValueError, match=r"invented/settings\.yaml"):
        record("invented", this_checkout(), tmp_path)


SECOND = copy.deepcopy(CONFIG)
SECOND["vault"] |= {
    "id": "boat_house",
    "name": "Boat House",
    "storage_root": "<place vaults>/boat_house/sources",
    "brain_root": "<place vaults>/boat_house/brain",
}
OTHER_ROOT = "/sage_vaults/boat_house"
NEW_DOCUMENT = "<document store_in_second>_opening_hours"


def _in_second(method: str, path: str, **more: Any) -> dict[str, Any]:
    return _request(method=method, path=f"{OTHER_ROOT}{path}", **more)


def test_second_vault_must_be_read_back(tmp_path: Path) -> None:
    """What a call stores in a vault of its own is named, checked and read back too."""
    calls = {
        "create_second": _request(method="POST", path="/sage_vaults", json={"config": SECOND}),
        "store_in_second": _in_second(
            "POST",
            "/documents",
            json={
                "source": "<place files>/opening-hours-v1.md",
                "metadata": {"title": "Opening hours", "doc_type": "policy"},
            },
        ),
    }
    for n, (name, call) in enumerate(calls.items(), 1):
        _put(tmp_path, name, at=n, **call)
    with pytest.raises(NotRecorded, match="was not read back after store_in_second") as caught:
        record("s", this_checkout(), tmp_path)
    assert "stored documents store_in_second" in str(caught.value)
    listing = {"mode": "catalog", "limit": 100}
    _put(tmp_path, "list_second", at=3, **_in_second("POST", "/discover", json=listing))
    with pytest.raises(NotRecorded, match="store_in_second, by itself"):
        record("s", this_checkout(), tmp_path)
    _put(tmp_path, "read_second", at=4, **_in_second("GET", f"/documents/{NEW_DOCUMENT}"))
    made = record("s", this_checkout(), tmp_path)
    shown = made["s/04_read_second"]["body"]
    assert shown["created_at"] == "<time store_in_second.created_at>Z"
    meta = made["s/03_list_second"]["body"]["read_meta"]
    fingerprint = "sha256:<hash settings of boat_house after create_second>"
    assert meta["vault_config_fingerprint"] == fingerprint
    write(made, tmp_path)
    found = replay("s", this_checkout(), tmp_path, planted_fault=TIMES_AHEAD)
    assert "stored documents store_in_second.created_at" in {f.path for f in found}


def test_vault_that_one_call_creates_and_fills_must_be_read_back() -> None:
    """What was there when the vault was first seen was stored by that call."""
    with running_server(this_checkout()) as server:
        copy_files(server.files)
        names = name_run(server)
        vaults = Vaults(names, build_vault(server, names), server.fingerprints)
        create = {"method": "POST", "path": "/sage_vaults", "json": {"config": SECOND}}
        store = {"source": "<place files>/opening-hours-v1.md"}
        for request in (
            create,
            {"method": "POST", "path": f"{OTHER_ROOT}/documents", "json": store},
        ):
            assert send(server, names.fill(request)).status == 201
            server.settle()
        vaults.after("both", {})
        assert {f.path for f in vaults.faults()} == {
            "stored documents both",
            "stored documents both, by itself",
        }
