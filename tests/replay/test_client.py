"""Requests, answers, and the server they go to."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from sage.services.streamed_run import KEEPALIVE
from tests.replay import server as server_module
from tests.replay.client import read_response, read_tool_result, request_faults, send
from tests.replay.comparison import Names, UnreadableAnswer, outcome
from tests.replay.planted import CLAIM_HELD_LONGER
from tests.replay.server import (
    FINAL_STATUSES,
    Databases,
    Server,
    ServerFault,
    maintenance_dsn,
    running_server,
    this_checkout,
)
from tests.replay.vault import CONFIG, VAULT, build_vault, copy_files, name_run

ROOT = f"/sage_vaults/{VAULT}"
EVENTS = "text/event-stream; charset=utf-8"


def _write(server: Server, name: str, text: str) -> str:
    path = server.files / name
    path.write_text(text)
    return str(path)


@pytest.fixture(scope="module")
def built() -> Iterator[tuple[Server, Names]]:
    """This checkout with the invented vault, and an address for upload recipes."""
    settings = {"transfer": {"public_base_url": "https://sage.example.org"}}
    with running_server(this_checkout(), settings) as server:
        copy_files(server.files)
        names = name_run(server)
        build_vault(server, names)
        yield server, names


def test_web_app_route_is_reached(built: tuple[Server, Names]) -> None:
    server, _ = built
    answer = send(
        server,
        {
            "method": "POST",
            "path": "/app/scan",
            "json": {"vault_id": VAULT, "directory": str(server.files)},
        },
    )
    assert outcome("rest", answer) == {"succeeded": True}
    assert "opening-hours-v1.md" in json.dumps(answer.body)


def test_event_stream_is_read(built: tuple[Server, Names]) -> None:
    server, _ = built
    path = _write(server, "tea.md", "# Tea rota\n\nAsk Ada.\n")
    files = [{"file_path": path, "source_type": "markdown"}]
    answer = send(
        server,
        {"method": "POST", "path": "/app/ingest", "json": {"vault_id": VAULT, "files": files}},
    )
    server.settle()
    assert outcome("rest", answer) == {"succeeded": True}
    assert answer.body["content_type"].startswith("text/event-stream")
    assert len(answer.body["events"]) > 1


def test_multipart_is_sent(built: tuple[Server, Names]) -> None:
    server, _ = built
    paths = [_write(server, f"bell-{n}.md", f"# Bell\n\nRing {n} times.\n") for n in (1, 2)]
    request = {"method": "POST", "path": f"{ROOT}/documents:batch", "files": paths}
    refused = send(server, request)
    assert outcome("rest", refused) == {"refused": "invalid_parameter"}
    answer = send(server, {**request, "form": {"metadata": '{"files":[{},{}]}'}})
    server.settle()
    assert outcome("rest", answer) == {"succeeded": True}


def test_unknown_tool_is_an_error(built: tuple[Server, Names]) -> None:
    answer = send(built[0], {"mount": "/mcp", "tool": "no_such_tool", "arguments": {}})
    assert answer.status == "error"
    assert outcome("mcp", answer) == {"refused": "Unknown tool: no_such_tool"}


def test_maintenance_mount_is_reached(built: tuple[Server, Names]) -> None:
    request = {"mount": "/mcp_maint", "tool": "get_vault_stats", "arguments": {"vault_id": VAULT}}
    assert outcome("mcp", send(built[0], request)) == {"succeeded": True}


def test_file_is_read_as_bytes(built: tuple[Server, Names]) -> None:
    content = b"# Opening hours\n"
    for kind, body in (
        ("text/markdown; charset=utf-8", {"text": content.decode()}),
        (
            "application/pdf",
            {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()},
        ),
    ):
        response = httpx.Response(200, headers={"content-type": kind}, content=content)
        assert read_response(response).body == {"content_type": kind, **body}
    server, names = built
    path = names.fill(f"{ROOT}/documents/<document opening1>_opening_hours/content")
    answer = send(server, {"method": "GET", "path": path})
    assert answer.body["text"] == (server.files / "opening-hours-v1.md").read_text()
    assert answer.headers == {
        "content-disposition": 'attachment; filename="opening-hours-v1.md"',
        "content-security-policy": "sandbox",
        "x-content-type-options": "nosniff",
    }


def test_extra_configuration_reaches_the_server(built: tuple[Server, Names]) -> None:
    """An upload recipe names the configured address, and the upload completes."""
    server, _ = built
    # No later test may need the caller's files in reach.
    server.put_caller_files_out_of_reach()
    source = _write(server, "kite.md", "# Kite\n\nFlown on windy days.\n")
    call = {"vault_id": VAULT, "source": "/elsewhere/kite.md", "metadata": {"title": "Kite"}}
    offered = send(server, {"mount": "/mcp", "tool": "ingest_document", "arguments": call}).body
    [leg] = offered["uploads"]
    assert leg["url"].startswith("https://sage.example.org/")
    upload = {"method": "PUT", "path": "/upload", "content": source}
    sent = send(server, {**upload, "headers": {"X-Upload-Token": leg["token"]}})
    assert outcome("rest", sent) == {"succeeded": True}
    finish = {"vault_id": VAULT, "transfer_token": leg["token"], "metadata": {"title": "Kite"}}
    done = send(server, {"mount": "/mcp", "tool": "ingest_document", "arguments": finish})
    server.settle()
    assert outcome("mcp", done) == {"succeeded": True}
    assert done.body["title"] == "Kite"


@pytest.mark.parametrize("line", ["event: done", "id: 4", ": ping", "retry: 5"])
def test_event_stream_line_is_not_dropped(line: str) -> None:
    def read(text: str) -> Any:
        content = text.encode()
        return read_response(httpx.Response(200, headers={"content-type": EVENTS}, content=content))

    assert read('data: {"a": 1}\n\n').body["events"] == [{"a": 1}]
    with pytest.raises(UnreadableAnswer, match="event-stream line"):
        read(f'{line}\ndata: {{"a": 1}}\n\n')


def _events(text: str) -> Any:
    response = httpx.Response(200, headers={"content-type": EVENTS}, content=text.encode())
    return read_response(response).body["events"]


def test_keepalive_is_passed_over() -> None:
    """Version 3 sends it after a silence, so whether it comes is a matter of time."""
    first, second = 'data: {"a": 1}\n\n', 'data: {"a": 2}\n\n'
    for text in (
        f"{KEEPALIVE}{first}{second}",
        f"{first}{KEEPALIVE}{KEEPALIVE}{second}",
        f"{first}{second}{KEEPALIVE}",
    ):
        assert _events(text) == [{"a": 1}, {"a": 2}]


@pytest.mark.parametrize(
    "text",
    [
        ": keepalive \n\n",
        ": keepalive 2\n\n",
        ":keepalive\n\n",
        "event: keepalive\n\n",
        ": keepalive\n",
        ': keepalive\ndata: {"a": 1}\n\n',
        'data: {"a": 1}\n: keepalive\n\n',
    ],
)
def test_no_other_line_passes_as_a_keepalive(text: str) -> None:
    with pytest.raises(UnreadableAnswer):
        _events(f'data: {{"a": 0}}\n\n{text}')


@pytest.mark.parametrize(
    "text",
    ['data: {"a": 1}\ndata: {"a": 2}\n\n', 'data: {"a": 1}\n', 'data: {"a": 1}'],
    ids=["two events in one", "no blank line", "no end of line"],
)
def test_event_must_end_with_a_blank_line(text: str) -> None:
    with pytest.raises(UnreadableAnswer, match="blank line|in the middle of an event"):
        read_response(httpx.Response(200, headers={"content-type": EVENTS}, content=text.encode()))


def test_unread_part_of_an_answer_is_refused() -> None:
    def read(result: Any, status: int = 200) -> Any:
        return read_tool_result(
            httpx.Response(status, json={"jsonrpc": "2.0", "id": 1, "result": result})
        )

    text = {"type": "text", "text": "{}"}
    assert read({"content": [text], "isError": False}).status == "ok"
    for result in (
        {"content": [text], "isError": False, "structuredContent": {}},
        {"content": [text, text], "isError": False},
        {"content": [], "isError": False},
        {"content": [{**text, "annotations": {}}], "isError": False},
        {"content": [text]},
    ):
        with pytest.raises(UnreadableAnswer):
            read(result)
    with pytest.raises(UnreadableAnswer, match="HTTP 500"):
        read({"content": [text], "isError": False}, status=500)


@pytest.mark.parametrize(
    ("request_", "fault"),
    [
        ({"method": "GET"}, "missing path"),
        ({"method": "GET", "path": "/x", "params": {}}, "unknown key params"),
        ({"method": "POST", "path": "/x", "json": {}, "files": []}, "more than one of"),
        ({"method": "POST", "path": "/x", "form": {}}, "form without files"),
        ({"mount": "/mcp", "tool": "x"}, "missing arguments"),
        ({"mount": "/other", "tool": "x", "arguments": {}}, "mount is not one of"),
        ({"mount": "/mcp", "tool": "x", "arguments": {}, "path": "/"}, "unknown key path"),
    ],
)
def test_no_part_of_a_request_is_ignored(request_: dict[str, Any], fault: str) -> None:
    assert any(fault in found for found in request_faults(request_))


def test_each_request_has_a_connection_of_its_own(tmp_path: Path) -> None:
    """A server may close a connection after an answer, without saying so beforehand."""
    connections: list[Any] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            connections.append(self.request)
            super().setup()

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listening:
        listening.daemon_threads = True
        threading.Thread(target=listening.serve_forever, daemon=True).start()
        server = Server(
            this_checkout(), tmp_path, datetime.now(UTC), None, 0, "", "", "",  # type: ignore[arg-type]
            "", port=listening.server_port,
        )  # fmt: skip
        try:
            with server.http:
                for _ in range(3):
                    assert send(server, {"method": "GET", "path": "/x"}).body == {}
        finally:
            listening.shutdown()
    assert len(connections) == 3


def test_waiting_outlasts_the_claim() -> None:
    """A recompute sent after the status alone is refused; one sent after settling is not."""
    with running_server(this_checkout(), planted_fault=CLAIM_HELD_LONGER) as server:
        copy_files(server.files)
        create = {"method": "POST", "path": "/sage_vaults", "json": {"config": CONFIG}}
        names = name_run(server)
        assert send(server, names.fill(create)).status == 201
        source = {"source": str(server.files / "old-map.md")}
        stored = send(server, {"method": "POST", "path": f"{ROOT}/documents", "json": source})
        again = {
            "method": "POST",
            "path": f"{ROOT}/documents/{stored.body['document']['id']}/recompute-pipeline",
        }
        while server.unfinished():
            pass
        too_early = send(server, again)
        assert outcome("rest", too_early) == {"refused": "recompute_pipeline_already_in_flight"}
        server.settle()
        assert outcome("rest", send(server, again)) == {"succeeded": True}
        server.settle()


def test_final_statuses_are_the_servers_own() -> None:
    from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES

    assert FINAL_STATUSES == TERMINAL_PIPELINE_STATES


def test_settings_without_a_host_fail() -> None:
    """Such a server looks for the unreachable host, never for a local default."""
    with running_server(this_checkout(), {"postgres": {"host": None}}) as server:
        names = name_run(server)
        create = {"method": "POST", "path": "/sage_vaults", "json": {"config": CONFIG}}
        answer = send(server, names.fill(create))
        assert answer.status == 500
        # The reason is logged after the answer is sent, and may be wrapped.
        end = time.monotonic() + 30
        while "failedtoresolvehost" not in "".join(server.log().split()):
            assert time.monotonic() < end, server.log()[-3000:]
            time.sleep(0.05)


def test_server_stops_when_its_parent_is_gone() -> None:
    with running_server(this_checkout()) as server:
        assert server.process.stdin is not None
        server.process.stdin.close()
        assert server.process.wait(30) is not None


def test_only_recorded_databases_are_dropped() -> None:
    first, second = Databases(maintenance_dsn()), Databases(maintenance_dsn())
    name = first.create()
    try:
        with pytest.raises(ServerFault, match="was not created here"):
            second.drop(name)
        assert first.created == [name]
    finally:
        first.drop(name)
    with pytest.raises(ServerFault, match="was not created here"):
        first.drop(name)


def test_database_is_dropped_when_the_server_does_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[Databases] = []
    names: list[str] = []

    class Watched(Databases):
        def __init__(self, dsn: str) -> None:
            super().__init__(dsn)
            made.append(self)

        def create(self) -> str:
            names.append(super().create())
            return names[-1]

    monkeypatch.setattr(server_module, "Databases", Watched)
    with pytest.raises(ServerFault, match="planted: no start"):
        with running_server(this_checkout(), planted_fault="raise SystemExit('planted: no start')"):
            raise AssertionError("the server must not start")
    assert len(names) == 1
    assert made[0].created == []


@pytest.mark.parametrize("dsn", ["", "dbname=sage_test"])
def test_missing_database_address_is_named(dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAGE_TEST_PG_DSN", dsn)
    with pytest.raises(ServerFault, match="SAGE_TEST_PG_DSN"):
        with running_server(this_checkout()):
            raise AssertionError("the server must not start")
