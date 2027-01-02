"""Stored values are named from the run's own files and database, and checked."""

from __future__ import annotations

import copy
import hashlib
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

from tests.replay import replay as replay_module
from tests.replay.client import send
from tests.replay.comparison import Answer, Finding, Names, compare_answer, outcome
from tests.replay.known_values import (
    ReadBack,
    Store,
    name_store,
    order_faults,
    split_whole_seconds,
)
from tests.replay.planted import (
    INDEXED_TOO_EARLY,
    LINKS_DELETED,
    NEVER_FINAL,
    OTHER_BUILD,
    OTHER_BUILD_IN_ANSWERS,
    SECOND_INDEXING_FAILS,
    TIMES_AHEAD,
    TIMES_IN_WHOLE_SECONDS,
)
from tests.replay.replay import play, read_sequence, replay
from tests.replay.server import Server, ServerFault, running_server, this_checkout, version_3
from tests.replay.vault import VAULT, build_vault, copy_files, name_run

ROOT = f"/sage_vaults/{VAULT}"
OPENING = "<document opening3>_opening_hours"
ENDS = {
    "source_id": "<document menu1>_cafe_menu",
    "target_id": "<document menu2>_cafe_menu",
    "edge_type": "references",
    "source_valid_from_version": "<document menu1>_cafe_menu",
    "target_valid_from_version": "<document menu2>_cafe_menu",
}


def _rest(method: str, path: str, body: Any = None) -> dict[str, Any]:
    request = {"method": method, "path": f"{ROOT}{path}"}
    return request if body is None else request | {"json": body}


ARCHIVE = {"items": [{"document_id": "<document roof>_roof_repair", "action": "archive"}]}
REQUESTS: dict[str, dict[str, Any]] = {
    "archive": _rest("POST", "/lifecycles", ARCHIVE),
    "links": _rest("POST", "/discover", {"mode": "catalog", "target": "edges"}),
    "staged": _rest("GET", "/staging-edges"),
    "document": _rest("GET", f"/documents/{OPENING}"),
    "chain": _rest("POST", "/chain", {"document_id": OPENING}),
    "store": _rest("POST", "/documents", {"source": "<place files>/lamp-request.md"}),
    "link": _rest("POST", "/edges", {"items": [ENDS]}),
}


@dataclass
class Captured:
    """A real answer, its recording, and the names as they stood."""

    recording: dict[str, Any]
    answer: Answer
    names: Names


def _certain(findings: list[Finding]) -> list[Finding]:
    """Without times on a whole second, one of which a faultless run may have."""
    return split_whole_seconds(findings)[0]


@pytest.fixture(scope="module")
def captured() -> Iterator[dict[str, Captured]]:
    """Answers of this checkout, each recorded against the values the run stored."""
    calls = {
        f"planted/{i:02d}_{name}": {"operation": name, "request": request}
        for i, (name, request) in enumerate(REQUESTS.items(), 1)
    }
    out: dict[str, Captured] = {}
    before: list[Finding] = []
    with running_server(this_checkout()) as server:
        for one in play(server, calls, before):
            assert one.answer is not None
            # The writes here are not read back; what they stored is compared directly.
            assert [f for f in _certain(one.stored) if "read back" not in f.message] == []
            assert outcome("rest", one.answer) == {"succeeded": True}, one.answer
            body = one.names.copy().render(one.answer.body, mint=True)
            name = one.call.partition("_")[2]
            recording = {"operation": name, "status": one.answer.status, "body": body}
            out[name] = Captured(recording, one.answer, one.names.copy())
    assert _certain(before) == []
    yield out


def _swap(first: dict[str, Any], a: str, second: dict[str, Any], b: str) -> None:
    first[a], second[b] = second[b], first[a]


def _links_swapped(body: Any, names: Names) -> None:
    _swap(body["results"][0], "edge_id", body["results"][1], "edge_id")


def _staged_gets_a_link_id(body: Any, names: Names) -> None:
    body["items"][0]["id"] = next(
        value
        for name, value in names.by_name.items()
        if name.startswith("<edge opening2 supersedes")
    )


def _references_swapped(body: Any, names: Names) -> None:
    coverage = body["processing_coverage"]
    coverage["projection"]["configuration_ref"] = coverage["inspection"]["configuration_ref"]


def _set(*path: str, to: Callable[[str], str]) -> Callable[[Any, Names], None]:
    def change(body: Any, names: Names) -> None:
        for key in path[:-1]:
            body = body[int(key) if isinstance(body, list) else key]
        body[path[-1]] = to(body[path[-1]])

    return change


WRONG_HASH = "sha256:" + hashlib.sha256(b"x").hexdigest()
OTHER_LINK = "11111111-2222-3333-4444-555555555555"
WRONG: dict[str, tuple[str, Callable[[Any, Names], None], set[str]]] = {
    "two link ids swapped": (
        "links",
        _links_swapped,
        {"/results/0/edge_id", "/results/1/edge_id"},
    ),
    "staged link given another link's id": ("staged", _staged_gets_a_link_id, {"/items/0/id"}),
    "stored time changed to 1999": (
        "document",
        _set("updated_at", to=lambda t: "1999" + t[4:]),
        {"/updated_at"},
    ),
    "stored time cut to seconds": (
        "document",
        # A time that is on a whole second already gets a fraction instead.
        _set("indexed_at", to=lambda t: t[:19] + ("Z" if "." in t else ".5Z")),
        {"/indexed_at"},
    ),
    "two times swapped": (
        "document",
        lambda b, n: _swap(b, "created_at", b, "indexed_at"),
        {"/created_at", "/indexed_at"},
    ),
    "file time": (
        "document",
        _set("source_modified_at", to=lambda t: "2001-01-01T00:00:00Z"),
        {"/source_modified_at"},
    ),
    "file hash": (
        "document",
        _set("source_content_hash", to=lambda t: WRONG_HASH),
        {"/source_content_hash"},
    ),
    "settings fingerprint": (
        "chain",
        _set("read_meta", "vault_config_fingerprint", to=lambda t: WRONG_HASH),
        {"/read_meta/vault_config_fingerprint"},
    ),
    "configuration hash": (
        "document",
        _references_swapped,
        {"/processing_coverage/projection/configuration_ref"},
    ),
    "build number": (
        "chain",
        _set("read_meta", "server_build", to=lambda t: t[:-1] + ("0" if t[-1] != "0" else "1")),
        {"/read_meta/server_build"},
    ),
    "new document's id": (
        "store",
        _set("document", "id", to=lambda t: "0a1b2c3d" + t[8:]),
        {"/document/id"},
    ),
    "new document's time": (
        "store",
        _set(
            "document", "created_at", to=lambda t: t[:-4] + ("111Z" if t[-4:] != "111Z" else "222Z")
        ),
        {"/document/created_at"},
    ),
    "new link's id": (
        "link",
        _set("results", "0", "edge", "id", to=lambda t: OTHER_LINK),
        {"/results/0/edge/id"},
    ),
}


@pytest.mark.parametrize("fault", WRONG)
def test_wrong_known_value_is_reported(fault: str, captured: Mapping[str, Captured]) -> None:
    call, change, expected = WRONG[fault]
    one = captured[call]
    assert compare_answer(one.recording, one.answer, one.names.copy()) == []
    body = copy.deepcopy(one.answer.body)
    change(body, one.names)
    found = compare_answer(one.recording, Answer(one.answer.status, body), one.names.copy())
    assert {f.path for f in found} == expected


# --- faults in the stored data ----------------------------------------------------


@pytest.fixture(scope="module")
def at_rest() -> Iterator[Server]:
    """This checkout with the invented vault, at rest."""
    with running_server(this_checkout()) as server:
        copy_files(server.files)
        build_vault(server, name_run(server))
        yield server


def _stored_findings(
    server: Server, statement: str, *, whole_seconds: bool = False
) -> list[tuple[str, str]]:
    """Change the run's own database, read what the check says, and change it back."""
    with psycopg.connect(server.dsn) as conn:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(VAULT)))
        if statement:
            conn.execute(statement)
        names = name_run(server)
        store = Store(conn, VAULT)
        rows = conn.execute("SELECT id, title, version_label FROM documents").fetchall()
        store.documents = {r[0]: f"{r[1]} {r[2] or r[0][:8]}" for r in rows}
        found = name_store(names, store)
        conn.rollback()
    return [(f.path, f.message) for f in (found if whole_seconds else _certain(found))]


WHOLE_SECOND = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS') || '+00:00'"


def _update(column: str, value: str) -> str:
    which = "title = 'Opening hours' AND version_label = 'v3'"
    return f"UPDATE documents SET {column} = {value} WHERE {which}"  # noqa: S608 -- constants here


def test_undamaged_store_has_no_finding(at_rest: Server) -> None:
    assert _stored_findings(at_rest, "") == []


def test_faultless_time_on_a_whole_second_fails_no_test(at_rest: Server) -> None:
    """The tests here read one run, so they leave out what only a second run could settle."""
    next_second = (
        "to_char(date_trunc('second', updated_at::timestamptz AT TIME ZONE 'UTC') "
        "+ interval '1 second', 'YYYY-MM-DD\"T\"HH24:MI:SS') || '+00:00'"
    )
    time.sleep(1)
    change = _update("updated_at", next_second)
    [(_, message)] = _stored_findings(at_rest, change, whole_seconds=True)
    assert message == "stored time has no fraction of a second"
    assert _stored_findings(at_rest, change) == []


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("indexed_at", "'1999-01-01T00:00:00.5+00:00'", "stored time is outside the run"),
        (
            "updated_at",
            "to_char(now() AT TIME ZONE 'UTC' + interval '20 hours', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS.US') || '+00:00'",
            "stored time is outside the run",
        ),
        (
            "updated_at",
            WHOLE_SECOND,
            "stored time has no fraction of a second",
        ),
    ],
    ids=["before the run", "later than now", "whole seconds"],
)
def test_impossible_stored_time_is_reported(
    column: str, value: str, message: str, at_rest: Server
) -> None:
    found = _stored_findings(at_rest, _update(column, value), whole_seconds=True)
    assert (f"stored documents Opening hours v3.{column}", message) in found


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("created_at", "updated_at", "created_at is later than projected_at"),
        ("projected_at", "updated_at", "projected_at is later than indexed_at"),
        ("indexed_at", "created_at", None),
        ("updated_at", "created_at", "indexed_at is later than updated_at"),
        ("indexed_at", "NULL", "no indexed_at"),
        ("projected_at", "NULL", "no projected_at"),
    ],
)
def test_stored_times_out_of_order_are_reported(
    column: str, value: str, message: str | None, at_rest: Server
) -> None:
    found = [m for _, m in _stored_findings(at_rest, _update(column, value))]
    if message is None:
        # Created, projected and indexed at one moment is still in order.
        assert found == []
    else:
        assert f"stored times out of order: {message}" in found


def test_stored_value_without_a_name_fails(at_rest: Server) -> None:
    extra = f"CREATE TABLE extra AS SELECT 'sha256:{'ab' * 32}'::text AS held"
    assert _stored_findings(at_rest, extra) == [("stored extra.held", "no rule names this hash")]


def test_database_cannot_confirm_a_wrong_file_hash(at_rest: Server) -> None:
    """The file's hash keeps its name; the wrong stored one gets another."""
    names = name_run(at_rest)
    right = hashlib.sha256((at_rest.files / "opening-hours-v3.md").read_bytes()).hexdigest()
    with psycopg.connect(at_rest.dsn) as conn:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(VAULT)))
        conn.execute(_update("source_content_hash", f"'{WRONG_HASH}'"))
        store = Store(conn, VAULT)
        store.documents = {r[0]: r[0] for r in conn.execute("SELECT id FROM documents")}
        name_store(names, store)
        conn.rollback()
    assert names.by_value[right] == "<hash file opening-hours-v3.md>"
    assert "source_content_hash" in names.by_value[WRONG_HASH.removeprefix("sha256:")]


# --- reading back what was stored -------------------------------------------------


@pytest.fixture
def following(at_rest: Server) -> Iterator[tuple[psycopg.Connection[Any], ReadBack, Any]]:
    """A store to change, what follows it, and the three lists of a vault."""
    with psycopg.connect(at_rest.dsn) as conn:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(VAULT)))
        store = Store(conn, VAULT)
        store.documents = {r[0]: r[0] for r in conn.execute("SELECT id FROM documents")}

        def lists() -> Any:
            def rows(query: str) -> list[dict[str, Any]]:
                cursor = conn.execute(query)  # type: ignore[call-overload]
                keys = [c.name for c in cursor.description]
                return [dict(zip(keys, row, strict=True)) for row in cursor]

            return {
                "documents": rows("SELECT id, title FROM documents"),
                "links": rows("SELECT id, source_id, target_id, edge_type, created_at FROM edges"),
                "staged": rows(
                    "SELECT id, source_id, target_id, edge_type, created_at FROM staging_edges"
                ),
            }

        yield conn, ReadBack(store), lists
        conn.rollback()


def _opening3(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id, updated_at FROM documents WHERE title = 'Opening hours' "
        "AND version_label = 'v3'"
    ).fetchone()
    assert row is not None
    # Spelled as an answer spells it.
    return {"id": row[0], "updated_at": row[1].replace("+00:00", "Z")}


def test_read_back_is_needed_only_after_a_change(following: Any) -> None:
    _, read_back, _ = following
    read_back.after("look", {})
    assert read_back.faults() == []


def test_everything_must_be_read_back_after_a_change(following: Any) -> None:
    conn, read_back, lists = following
    one = _opening3(conn)
    conn.execute(_update("title", "'Opening times'"))
    # A link made when a document changed holds its id and that time, but does not show it.
    conn.execute("UPDATE edges SET created_at = %s", (one["updated_at"].replace("Z", "+00:00"),))
    shown = lists()
    everything = [*shown["documents"], *shown["links"], *shown["staged"]]
    # The changing call's own answer does not count, whatever it shows.
    read_back.after("rename", [*everything, one])
    assert len(read_back.faults()) == len(everything) + 1
    assert all("after rename" in f.message for f in read_back.faults())
    # A light list of links leaves out most of each link, such as who made it.
    for links in (shown["links"], shown["staged"]):
        light = [{k: v for k, v in link.items() if k != "created_at"} for link in links]
        read_back.after("list links lightly", light)
    assert len(read_back.faults()) == len(everything) + 1
    # An end of a link is not the document.
    read_back.after("list links", shown["links"])
    assert len(read_back.faults()) == len(everything) + 1 - len(shown["links"])
    read_back.after("list staged", shown["staged"])
    read_back.after("list documents", shown["documents"])
    assert [f.path for f in read_back.faults()] == [f"stored documents {one['id']}, by itself"]
    read_back.after("read an old state", one | {"updated_at": "2001-01-01T00:00:00.5Z"})
    assert len(read_back.faults()) == 1
    read_back.after("read", one)
    assert read_back.faults() == []
    # Another change asks for all of it again.
    conn.execute("DELETE FROM edges WHERE edge_type = 'supersedes'")
    conn.execute("DELETE FROM staging_edges")
    read_back.after("unlink", {})
    read_back.after("list links", {"edges": [], "note": ""})
    assert {f.path for f in read_back.faults()} == {
        *(f"stored documents {d['id']}" for d in shown["documents"]),
        "stored edges, which is now empty: keep one row in it",
        "stored staging_edges, which is now empty: keep one row in it",
    }


def test_link_without_a_target_can_be_read_back(following: Any) -> None:
    """A link that retracts another one names that link, and no second document."""
    conn, read_back, lists = following
    conn.execute(
        "UPDATE edges SET edge_type = 'retracts', target_id = NULL, retracted_edge_id = id "
        "WHERE id = (SELECT min(id) FROM edges)"
    )
    shown = lists()
    read_back.after("retract", {})
    read_back.after("list documents", shown["documents"])
    read_back.after("list staged", shown["staged"])
    assert len(read_back.faults()) == len(shown["links"])
    # An answer leaves out a field that has no value.
    links = [{k: v for k, v in link.items() if v is not None} for link in shown["links"]]
    read_back.after("list links", links)
    assert read_back.faults() == []


# --- the order of stored times in version 3 ---------------------------------------


def _row(**changes: Any) -> dict[str, Any]:
    times = ("created_at", "projected_at", "indexed_at", "updated_at")
    row: dict[str, Any] = {c: f"2001-01-01T00:00:0{i}.5+00:00" for i, c in enumerate(times)}
    return (
        row
        | {
            "pipeline_status": "abstraction_complete",
            "processing_resume_stage": "abstraction",
        }
        | changes
    )


def test_document_that_failed_before_indexing_may_keep_its_earlier_time() -> None:
    late = "2001-01-01T00:00:02.9+00:00"
    assert order_faults(_row()) == []
    assert order_faults(_row(projected_at=late)) == ["projected_at is later than indexed_at"]
    failed = {"pipeline_status": "failed", "processing_resume_stage": "indexing"}
    assert order_faults(_row(projected_at=late, **failed)) == []
    assert order_faults(_row(indexed_at=None, **failed)) == []
    # Version 3 sets this one with the first row it writes, and never clears it.
    assert order_faults(_row(projected_at=None, **failed)) == ["no projected_at"]
    late_indexed = _row(indexed_at="2001-01-01T00:00:09.5+00:00", **failed)
    assert order_faults(late_indexed) == ["indexed_at is later than updated_at"]


def test_version_3_keeps_its_times_in_order() -> None:
    """Every way a document is processed or changed again, in version 3 itself."""
    steps: list[tuple[str, dict[str, Any]]] = [
        (
            f"recompute {name}",
            _rest("POST", f"/documents/<document {name}>_{slug}/recompute-pipeline"),
        )
        for name, slug in (
            ("opening3", "opening_hours"),
            ("opening1", "opening_hours"),
            ("torn", "torn_page"),
            ("closure1", "closure_notice"),
        )
    ]
    menu = "<document menu1>_cafe_menu"
    tool = {"mount": "/mcp", "tool": "recompute_abstract"}
    edition = {"source": "<place files>/opening-hours-v4.md"}
    edited = {
        "document_id": menu,
        "title": "Cafe menus",
        "tags": {"add": ["soup"]},
        "project": "Kitchen",
    }
    steps += [
        ("abstract", {**tool, "arguments": {"vault_id": VAULT, "document_id": menu}}),
        ("edit", _rest("POST", "/metadata", {"items": [edited]})),
        ("supersede", _rest("POST", "/documents", {**edition, "predecessor_id": OPENING})),
        ("store again", _rest("POST", "/documents", {**edition, "force": True})),
        (
            "complete",
            _rest("POST", "/lifecycles", {"items": [{"document_id": menu, "action": "complete"}]}),
        ),
    ]
    with version_3() as checkout, running_server(checkout) as server:
        copy_files(server.files)
        names = name_run(server)
        store = build_vault(server, names)
        assert split_whole_seconds(name_store(names, store))[0] == []
        for name, request in steps:
            answer = send(server, names.fill(request))
            happened = outcome("mcp" if "tool" in request else "rest", answer)
            assert happened == {"succeeded": True}, (name, answer.body)
            server.settle()
            found = name_store(names, store, name.replace(" ", "_"))
            assert split_whole_seconds(found)[0] == [], name


def test_version_3_keeps_the_earlier_time_when_indexing_fails() -> None:
    """Why one order is not required of a document that failed before it was indexed."""
    with version_3() as checkout:
        with running_server(checkout, planted_fault=SECOND_INDEXING_FAILS) as server:
            copy_files(server.files)
            names = name_run(server)
            store = build_vault(server, names)
            path = f"/documents/{OPENING}/recompute-pipeline"
            assert send(server, names.fill(_rest("POST", path))).status == 200
            server.settle()
            row = server.conn.execute(
                "SELECT pipeline_status, processing_resume_stage, projected_at > indexed_at "
                "FROM harbour_library.documents WHERE title = 'Opening hours' "
                "AND version_label = 'v3'"
            ).fetchone()
            assert row == ("failed", "indexing", True)
            assert split_whole_seconds(name_store(names, store, "recompute"))[0] == []


# --- faults in a running server ---------------------------------------------------


def test_document_that_never_ends_stops_the_run(own: Path) -> None:
    with pytest.raises(
        ServerFault, match=r"did not come to rest.*: 0 at work; .* is abstraction_in_progress"
    ):
        replay("own", this_checkout(), own, planted_fault=NEVER_FINAL, rest_limit=10.0)


def test_server_of_another_build_is_refused(own: Path) -> None:
    with pytest.raises(ServerFault, match=r"reports build 3\.20\.0\+0000000"):
        replay("own", this_checkout(), own, planted_fault=OTHER_BUILD)


def test_answer_naming_another_build_is_reported(own: Path) -> None:
    found = replay("own", this_checkout(), own, planted_fault=OTHER_BUILD_IN_ANSWERS)
    named = {c for c, r in read_sequence("own", own).items() if "read_meta" in r["body"]}
    assert {(f.call, f.path) for f in found} == {(c, "/read_meta/server_build") for c in named}
    assert len(named) >= 3


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        (TIMES_AHEAD, "stored time is outside the run"),
        (TIMES_IN_WHOLE_SECONDS, "stored time has no fraction of a second"),
        (INDEXED_TOO_EARLY, "stored times out of order: created_at is later than indexed_at"),
    ],
    ids=["20 hours ahead", "whole seconds", "indexed before it existed"],
)
def test_server_that_stores_wrong_times_is_reported(fault: str, message: str, own: Path) -> None:
    found = replay("own", this_checkout(), own, planted_fault=fault)
    assert message in {f.message for f in found}


def test_links_deleted_by_a_write_are_reported(own: Path) -> None:
    """The write's own answer does not show it; the calls that read back do."""
    found = replay("own", this_checkout(), own, planted_fault=LINKS_DELETED)
    assert "own/07_list_links" in {f.call for f in found}
    assert "own/03_store_version" not in {f.call for f in found}


def test_one_time_on_a_whole_second_is_not_a_fault(
    own: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second run settles it: only a place where it happens again counts."""
    message = "stored time has no fraction of a second"
    chance = Finding("stored documents x.created_at", message, call="own/a")
    elsewhere = replace(chance, path="stored documents y.created_at")
    other = Finding("/a", "value changed", 1, 2, call="own/a")

    def runs(*results: tuple[list[Finding], list[Finding]]) -> list[Finding]:
        left = list(results)
        monkeypatch.setattr(replay_module, "run_once", lambda *a: left.pop(0))
        found = replay("own", this_checkout(), own)
        assert left == []
        return found

    assert runs(([], [])) == []
    assert runs(([], [chance]), ([], [])) == []
    assert runs(([], [chance]), ([], [elsewhere])) == []
    assert runs(([], [chance]), ([], [chance])) == [chance]
    assert runs(([], [chance]), ([other], [])) == [other]
    assert split_whole_seconds([chance, other]) == ([other], [chance])


def test_stored_values_are_named_before_the_first_call(captured: Mapping[str, Captured]) -> None:
    """The first call changes a stored time, and both the old and the new one have a name."""
    named = list(captured["archive"].names.by_name)
    for name in (
        "<document opening3>",
        "<edge opening2 supersedes opening1.id>",
        "<edge mention references request staged.id>",
        "<time opening3.indexed_at>",
        "<time roof.updated_at>",
        "<time roof.updated_at after archive>",
        "<hash configuration 1 of opening1>",
        "<hash file opening-hours-v3.md>",
        "<hash vault settings>",
    ):
        assert name in named
