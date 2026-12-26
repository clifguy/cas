"""An upload crosses the web backend and SAGE in pieces, held to a ceiling."""

import asyncio
import contextlib
import hashlib
import io
import json
import tempfile
import tracemalloc
from pathlib import Path

import httpx
import pytest
from starlette import formparsers

from app.backend import transport
from app.backend.auth.sage_client import DelegatedSageClient
from app.backend.transport import HttpSageTransport
from sage import mcp_server
from sage.services.batch_ingest import BatchIngestService, IngestSummary
from sage.services.batch_ingest_stream import UploadedFile, stream_uploaded_batch_ingest
from tests.deploy._stub_server import serve_uvicorn_on_this_loop
from tests.helpers.bff_session import SESSION_ID, StubOidc, auth_app, bff_settings
from tests.helpers.writer_schedules import LIMIT
from tests.sage.test_batch_ingest_endpoint import batch_app  # noqa: F401
from tests.sage.test_lost_client_runs import HeldFile

MIB = 1024 * 1024
BOUNDARY = "pieces"
PIECE = 65536


class _Watched:
    """An ASGI app that counts the body bytes it has received."""

    def __init__(self, app):
        self._app = app
        self.received = 0

    async def __call__(self, scope, receive, send):
        async def counted():
            message = await receive()
            self.received += len(message.get("body", b""))
            return message

        await self._app(scope, counted, send)


@contextlib.asynccontextmanager
async def _web_backend(sage_url, *, timeout=None, connections=100):
    """The web backend on a socket, passing requests on to ``sage_url``."""
    app = await auth_app(with_session=True)
    sage = httpx.AsyncClient(
        base_url=sage_url,
        timeout=timeout or 30,
        limits=httpx.Limits(max_connections=connections, max_keepalive_connections=20),
    )
    app.state.sage_transport = HttpSageTransport(
        DelegatedSageClient(sage_url, StubOidc(), client=sage)
    )
    watched = _Watched(app)
    async with sage, serve_uvicorn_on_this_loop(watched) as url:
        yield url, watched


async def _discard(scope, receive, send):
    """A SAGE that reads an upload, keeps none of it, and answers."""
    while (await receive()).get("more_body", False):
        pass
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def _parts(sizes):
    """The body's pieces and its length, for one markdown file per size."""
    heads = [
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            f'filename="f{n}.md"\r\nContent-Type: text/markdown\r\n\r\n'
        ).encode()
        for n in range(len(sizes))
    ]
    meta = json.dumps({"files": [{"source_type": "markdown"}] * len(sizes)})
    tail = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'
        f"{meta}\r\n--{BOUNDARY}--\r\n"
    ).encode()

    def pieces():
        for head, size in zip(heads, sizes, strict=True):
            yield head
            for start in range(0, size, PIECE):
                yield b"z" * min(PIECE, size - start)
            yield b"\r\n"
        yield tail

    return pieces, sum(map(len, heads)) + sum(sizes) + 2 * len(sizes) + len(tail)


async def _post(url, sizes, *, vault_id="v", declare=True, between=None):
    pieces, length = _parts(sizes)

    async def body():
        for piece in pieces():
            if between is not None:
                await between()
            yield piece

    headers = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
    if declare:
        headers["content-length"] = str(length)
    async with httpx.AsyncClient(
        base_url=url, timeout=60, cookies={bff_settings().session_cookie_name: SESSION_ID}
    ) as client:
        return await client.post(
            f"/sage_vaults/{vault_id}/documents:batch", content=body(), headers=headers
        )


async def test_the_web_backend_holds_no_upload():
    async with (
        serve_uvicorn_on_this_loop(_discard) as sage_url,
        _web_backend(sage_url) as (url, watched),
    ):
        # What a first request loads is not what an upload costs.
        assert (await _post(url, [1024])).status_code == 200
        watched.received = 0
        tracemalloc.start()
        try:
            response = await _post(url, [64 * MIB])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert response.status_code == 200, response.text
    assert watched.received > 64 * MIB
    assert peak < 16 * MIB, f"{peak / MIB:.1f} MiB held for a 64 MiB upload"


@pytest.fixture
def digests(monkeypatch):
    """Stand in for the pipeline: record what was staged, ingest nothing."""
    seen = []

    async def run(self, files, **kwargs):
        for entry in files:
            with open(entry.file_path, "rb") as staged:
                seen.append(hashlib.file_digest(staged, "sha256").hexdigest())
        return IngestSummary()

    monkeypatch.setattr(BatchIngestService, "run", run)
    return seen


@pytest.mark.parametrize(
    ("count", "size", "allowance"),
    [
        pytest.param(4, 16 * MIB, 16 * MIB, id="a few large files"),
        # The allowance is for the files' own upkeep, which their size does not change.
        pytest.param(200, MIB // 2, 48 * MIB, id="many small files"),
    ],
)
async def test_an_upload_larger_than_the_allowance_passes_through_both_services(
    batch_app,  # noqa: F811
    digests,
    count,
    size,
    allowance,
):
    sage_app, vault_id, _ = batch_app
    async with serve_uvicorn_on_this_loop(sage_app) as sage_url, _web_backend(sage_url) as (url, _):
        assert (await _post(url, [1024], vault_id=vault_id)).status_code == 200
        digests.clear()
        tracemalloc.start()
        try:
            response = await _post(url, [size] * count, vault_id=vault_id)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert response.status_code == 200, response.text
    assert digests == [hashlib.sha256(b"z" * size).hexdigest()] * count
    assert peak < allowance, f"{peak / MIB:.1f} MiB held for {count * size / MIB:.0f} MiB"


async def test_a_steady_upload_outlasts_the_write_timeout():
    """SAGE takes the body slowly but steadily, for longer than one write may take."""
    write_limit, size = 1.0, 16 * MIB
    received = 0

    async def slow_sage(scope, receive, send):
        nonlocal received
        clock = asyncio.get_running_loop().time
        started, more = clock(), True
        while more:
            message = await receive()
            received += len(message.get("body", b""))
            more = message.get("more_body", False)
            # No piece is taken before its share of twice the limit has passed.
            due = started + 2 * write_limit * received / size
            await asyncio.sleep(max(0, due - clock()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    limits = httpx.Timeout(connect=5, read=30, write=write_limit, pool=5)
    async with (
        serve_uvicorn_on_this_loop(slow_sage) as sage_url,
        _web_backend(sage_url, timeout=limits) as (url, _),
    ):
        response = await _post(url, [size])
    assert response.status_code == 200, response.text
    assert received > size


@pytest.mark.parametrize("through", ["web backend", "SAGE"])
@pytest.mark.parametrize("declare", [True, False])
async def test_a_batch_over_the_ceiling_is_refused(
    batch_app,  # noqa: F811
    digests,
    monkeypatch,
    tmp_path,
    through,
    declare,
):
    monkeypatch.setenv("SAGE_MAX_BATCH_UPLOAD_BYTES", str(MIB))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    staged = []
    make = tempfile.mkdtemp
    monkeypatch.setattr(
        tempfile, "mkdtemp", lambda *a, **k: staged.append(make(*a, **k)) or staged[-1]
    )
    sage_app, vault_id, _ = batch_app
    async with serve_uvicorn_on_this_loop(sage_app) as sage_url, _web_backend(sage_url) as (url, _):
        response = await _post(
            url if through == "web backend" else sage_url,
            [600 * 1024, 600 * 1024],
            vault_id=vault_id,
            declare=declare,
        )
    assert response.status_code == 413, response.text
    assert response.json()["code"] == "batch_upload_too_large"
    assert response.json()["detail"] == {"max_bytes": MIB}
    assert (digests, staged) == ([], [])


def _track_received(monkeypatch):
    opened = []
    make = formparsers.SpooledTemporaryFile

    def kept(*args, **kwargs):
        opened.append(make(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", kept)
    return opened


async def test_a_refused_upload_leaves_no_received_file_open(
    batch_app,  # noqa: F811
    monkeypatch,
):
    """A refusal part way closes what had arrived, without waiting for a collection.

    Anti-coincidental-pass: the files are held here, so that only an explicit
    close can close them.
    """
    monkeypatch.setenv("SAGE_MAX_BATCH_UPLOAD_BYTES", str(MIB))
    opened = _track_received(monkeypatch)
    sage_app, vault_id, _ = batch_app
    async with serve_uvicorn_on_this_loop(sage_app) as sage_url:
        response = await _post(sage_url, [600 * 1024] * 2, vault_id=vault_id, declare=False)
    assert response.status_code == 413, response.text
    assert [file.closed for file in opened] == [True, True]


def _file_part(n, size):
    head, *data, end = list(_parts([size])[0]())[:-1]
    return b"".join([head.replace(b"f0.md", f"f{n}.md".encode()), *data, end])


class _Finished:
    """An ASGI app that reports when it is through with a request."""

    def __init__(self, app):
        self._app = app
        self.done = asyncio.Event()

    async def __call__(self, scope, receive, send):
        try:
            await self._app(scope, receive, send)
        finally:
            if scope["type"] == "http":
                self.done.set()


@contextlib.asynccontextmanager
async def _raw_upload(url, vault_id, body, *, declare, operation="documents:batch"):
    """An upload written to a socket by hand: ``declare`` bytes, or one open chunk."""
    host, port = url.removeprefix("http://").split(":")
    framing = f"content-length: {declare}" if declare else "transfer-encoding: chunked"
    head = (
        f"POST /sage_vaults/{vault_id}/{operation} HTTP/1.1\r\nhost: {host}\r\n"
        f"content-type: multipart/form-data; boundary={BOUNDARY}\r\n"
        f"cookie: {bff_settings().session_cookie_name}={SESSION_ID}\r\n{framing}\r\n\r\n"
    ).encode()
    reader, writer = await asyncio.open_connection(host, int(port))
    try:
        # An empty chunk would end the body.
        writer.write(head + (body if declare or not body else b"%x\r\n%b\r\n" % (len(body), body)))
        await writer.drain()
        yield reader, writer
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def _raw_answer(reader):
    """The status and JSON body of the answer on a raw connection."""
    head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
    length = int(head.split("content-length: ")[1].split("\r\n")[0])
    return int(head.split()[1]), json.loads(await reader.readexactly(length))


async def _until(condition):
    async with asyncio.timeout(LIMIT):
        while not condition():
            await asyncio.sleep(0.005)


_MALFORMED_HEADER = f"--{BOUNDARY}\r\nno colon here\r\n\r\n".encode()
_NAMELESS_PART = f"--{BOUNDARY}\r\nContent-Disposition: form-data\r\n\r\n".encode()
_NAME_REQUIRED = 'The Content-Disposition header field "name" must be provided.'
_OPEN_PART = _file_part(2, 2 * MIB)[:-MIB]


@pytest.mark.parametrize(
    ("tail", "files", "status", "code", "message"),
    [
        (_MALFORMED_HEADER, 2, 400, "http_error", "There was an error parsing the body"),
        (_NAMELESS_PART, 2, 400, "http_error", _NAME_REQUIRED),
        (_OPEN_PART, 3, 422, "invalid_parameter", None),
        (b"", 2, 422, "invalid_parameter", None),
        (f"--{BOUNDARY}\r\n".encode(), 2, 422, "invalid_parameter", None),
        (f"--{BOUNDARY}--\r\n".encode(), 2, 422, "invalid_parameter", None),
    ],
    ids=[
        "malformed-header",
        "nameless-part",
        "ends-inside-a-file",
        "ends-before-a-boundary",
        "ends-after-a-boundary",
        "no-metadata",
    ],
)
async def test_an_upload_that_cannot_be_read_leaves_no_file_open(
    batch_app,  # noqa: F811
    monkeypatch,
    tail,
    files,
    status,
    code,
    message,
):
    """The files are held here, so that only an explicit close can close them."""
    opened = _track_received(monkeypatch)
    sage_app, vault_id, _ = batch_app
    served = _Finished(sage_app)
    body = _file_part(0, 2 * MIB) + _file_part(1, 2 * MIB) + tail
    try:
        async with serve_uvicorn_on_this_loop(served) as sage_url:
            async with (
                asyncio.timeout(LIMIT),
                _raw_upload(sage_url, vault_id, body, declare=len(body)) as (reader, _),
            ):
                answered, envelope = await _raw_answer(reader)
                await served.done.wait()
        assert (answered, envelope["code"]) == (status, code), envelope
        assert message is None or envelope["message"] == message
        assert [file.closed for file in opened] == [True] * files
    finally:
        for file in opened:
            file.close()


@pytest.mark.parametrize("declare", [True, False])
async def test_a_caller_that_leaves_sage_part_way_leaves_no_file_open(
    batch_app,  # noqa: F811
    digests,
    monkeypatch,
    declare,
):
    opened = _track_received(monkeypatch)
    sage_app, vault_id, _ = batch_app
    served = _Finished(sage_app)
    body = _file_part(0, 2 * MIB) + _file_part(1, 2 * MIB) + _OPEN_PART
    try:
        async with serve_uvicorn_on_this_loop(served) as sage_url:
            async with _raw_upload(
                sage_url, vault_id, body, declare=len(body) + MIB if declare else 0
            ):
                await _until(lambda: len(opened) == 3)
            async with asyncio.timeout(LIMIT):
                await served.done.wait()
        assert [file.closed for file in opened] == [True] * 3
        assert digests == []
    finally:
        for file in opened:
            file.close()


async def test_a_cancelled_receipt_leaves_no_file_open(batch_app, monkeypatch):  # noqa: F811
    opened = _track_received(monkeypatch)
    sage_app, vault_id, _ = batch_app
    body = _file_part(0, 2 * MIB) + _OPEN_PART
    waiting, messages = asyncio.Event(), [body]

    async def receive():
        if messages:
            return {"type": "http.request", "body": messages.pop(), "more_body": True}
        waiting.set()
        return await asyncio.Future()

    async def send(message):
        raise AssertionError(f"a cancelled call answered: {message}")

    path = f"/sage_vaults/{vault_id}/documents:batch"
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "server": ("test", 80),
        "client": ("test", 1),
        "headers": [
            (b"host", b"test"),
            (b"content-type", f"multipart/form-data; boundary={BOUNDARY}".encode()),
        ],
    }
    call = asyncio.create_task(sage_app(scope, receive, send))
    try:
        async with asyncio.timeout(LIMIT):
            await waiting.wait()
            assert [file.closed for file in opened] == [False, False]
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        assert [file.closed for file in opened] == [True, True]
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        for file in opened:
            file.close()


async def test_a_file_that_will_not_close_does_not_keep_the_others_open(
    batch_app,  # noqa: F811
    monkeypatch,
):
    opened = _track_received(monkeypatch)
    sage_app, vault_id, _ = batch_app
    stuck = []

    def fail_first(file):
        real = file.close

        def close():
            if not stuck:
                stuck.append(file)
                raise OSError("disk went away")
            real()

        return close

    keep = formparsers.SpooledTemporaryFile

    def make(*args, **kwargs):
        file = keep(*args, **kwargs)
        monkeypatch.setattr(file, "close", fail_first(file))
        return file

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", make)
    body = _file_part(0, 2 * MIB) + _file_part(1, 2 * MIB) + _MALFORMED_HEADER
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=sage_app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/sage_vaults/{vault_id}/documents:batch",
                content=body,
                headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
            )
        assert (response.status_code, response.json()["code"]) == (400, "http_error")
        assert stuck == opened[:1]
        assert opened[1].closed
    finally:
        for file in opened:
            file.close()


class _Slots:
    """A SAGE that takes a body whole, and answers GETs only ``together`` at a time."""

    def __init__(self, together):
        self._gate = asyncio.Barrier(together)
        self.uploads = self.lost = 0

    async def __call__(self, scope, receive, send):
        if scope["method"] == "GET":
            await self._gate.wait()
        else:
            self.uploads += 1
            while (message := await receive()).get("more_body", False):
                pass
            if message["type"] == "http.disconnect":
                self.lost += 1
                return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


def _let_the_browser_be_silent(monkeypatch, seconds):
    monkeypatch.setattr(transport, "BODY_SILENCE_SECONDS", seconds, raising=False)


@pytest.mark.parametrize("operation", ["documents:batch", "retrieval"])
@pytest.mark.parametrize("body", [b"", b"x" * 1000], ids=["no first byte", "part way"])
@pytest.mark.parametrize("declare", [1_000_000, 0])
async def test_uploads_that_stop_are_ended_and_free_their_connections(
    monkeypatch, operation, body, declare
):
    _let_the_browser_be_silent(monkeypatch, 0.5)
    sage = _Slots(together=2)
    cookies = {bff_settings().session_cookie_name: SESSION_ID}
    async with (
        serve_uvicorn_on_this_loop(sage) as sage_url,
        _web_backend(sage_url, connections=2) as (url, _),
        httpx.AsyncClient(base_url=url, timeout=LIMIT, cookies=cookies) as browser,
        asyncio.timeout(LIMIT),
        _raw_upload(url, "v", body, declare=declare, operation=operation) as (first, _),
        _raw_upload(url, "v", body, declare=declare, operation=operation) as (second, _),
    ):
        await _until(lambda: sage.uploads == 2)
        # Both connections are taken. Two calls that SAGE answers only side by
        # side need both back.
        calls = asyncio.gather(*(browser.get("/sage_vaults") for _ in range(2)))
        async with asyncio.timeout(4):
            for reader in (first, second):
                status, envelope = await _raw_answer(reader)
                assert (status, envelope["code"]) == (408, "request_body_timeout"), envelope
            assert [answer.status_code for answer in await calls] == [200, 200]
        await _until(lambda: sage.lost == 2)


async def test_a_paced_upload_outlasts_the_limit_that_ends_a_silent_one(monkeypatch):
    limit = 1.0
    _let_the_browser_be_silent(monkeypatch, limit)
    clock = asyncio.get_running_loop().time

    async def paced():
        started = clock()
        response = await _post(url, [8 * PIECE], between=lambda: asyncio.sleep(0.3 * limit))
        return response, clock() - started

    async with (
        serve_uvicorn_on_this_loop(_discard) as sage_url,
        _web_backend(sage_url, connections=2) as (url, _),
        _raw_upload(url, "v", b"x" * 1000, declare=1_000_000) as (silent, _),
    ):
        sending = asyncio.create_task(paced())
        async with asyncio.timeout(LIMIT):
            status, envelope = await _raw_answer(silent)
            assert not sending.done()
            response, took = await sending
    assert (status, envelope["code"]) == (408, "request_body_timeout"), envelope
    assert response.status_code == 200, response.text
    assert took > 3 * limit


async def test_a_paced_batch_reports_each_file_while_the_next_step_is_still_to_come(
    batch_app,  # noqa: F811
    monkeypatch,
):
    """The limit on a silent browser ends with its last byte, however long SAGE then works."""
    limit = 0.5
    _let_the_browser_be_silent(monkeypatch, limit)
    sage_app, vault_id, _ = batch_app
    services = sage_app.state.vault_registry[vault_id]
    index, working, go_on = services.ingestion_service._stage2_indexing, asyncio.Event(), []

    async def held(*args, **kwargs):
        go_on.append(asyncio.Event())
        working.set()
        await go_on[-1].wait()
        return await index(*args, **kwargs)

    monkeypatch.setattr(services.ingestion_service, "_stage2_indexing", held)
    contents = {"one.md": b"# One\n\nFirst file.\n", "two.md": b"# Two\n\nSecond file.\n"}
    meta = json.dumps({"infer_edges": False, "files": [{"source_type": "markdown"}] * 2})
    body = b"".join(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
        "Content-Type: text/markdown\r\n\r\n".encode()
        + content
        + b"\r\n"
        for name, content in contents.items()
    )
    body += (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'
        f"{meta}\r\n--{BOUNDARY}--\r\n"
    ).encode()

    async def paced():
        step = len(body) // 8 + 1
        for start in range(0, len(body), step):
            await asyncio.sleep(0.4 * limit)
            yield body[start : start + step]

    received, whole = "", []

    async def next_event(text):
        """The next event, once the blank line that ends it is here."""
        nonlocal received
        while "\n\n" not in received:
            received += await anext(text)
        event, received = received.split("\n\n", 1)
        whole.append(json.loads(event.removeprefix("data: ")))
        return whole[-1]

    cookies = {bff_settings().session_cookie_name: SESSION_ID}
    headers = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
    async with (
        asyncio.timeout(3 * LIMIT),
        serve_uvicorn_on_this_loop(sage_app) as sage_url,
        _web_backend(sage_url, connections=1) as (url, _),
        httpx.AsyncClient(base_url=url, timeout=LIMIT, cookies=cookies) as browser,
    ):
        try:
            async with browser.stream(
                "POST",
                f"/sage_vaults/{vault_id}/documents:batch",
                content=paced(),
                headers=headers,
            ) as answer:
                assert answer.status_code == 200, await answer.aread()
                text = answer.aiter_text()
                for n, name in enumerate(contents):
                    started = await next_event(text)
                    assert (started["filename"], started["status"]) == (name, "started")
                    await working.wait()
                    working.clear()
                    # The event is here whole, and the file is still being worked on.
                    assert (received, len(go_on)) == ("", n + 1)
                    await asyncio.sleep(1.5 * limit)
                    go_on[n].set()
                    completed = await next_event(text)
                    assert (completed["filename"], completed["status"]) == (name, "completed")
                summary = await next_event(text)
                assert [piece async for piece in text] == [] and received == ""
        finally:
            for event in go_on:
                event.set()
        assert summary["event_type"] == "summary"
        assert (summary["documents_created"], summary["error_count"]) == (
            {"new": 2, "new_version": 0},
            0,
        )
        # The one connection is free again, and gives back what was sent.
        for event, content in zip(whole[1:4:2], contents.values(), strict=True):
            stored = await browser.get(
                f"/sage_vaults/{vault_id}/documents/{event['document_id']}/content"
            )
            assert (stored.status_code, stored.content) == (200, content)


@pytest.mark.parametrize("declare", [True, False])
@pytest.mark.parametrize("whole", [False, True], ids=["part of a file", "a whole form"])
async def test_a_form_that_stops_ingests_nothing_and_leaves_no_file_open(
    batch_app,  # noqa: F811
    digests,
    monkeypatch,
    tmp_path,
    declare,
    whole,
):
    """A form complete to its last delimiter is still part of a body that has not ended."""
    _let_the_browser_be_silent(monkeypatch, 0.5)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    opened, staged, make = _track_received(monkeypatch), [], tempfile.mkdtemp
    monkeypatch.setattr(
        tempfile, "mkdtemp", lambda *a, **k: staged.append(make(*a, **k)) or staged[-1]
    )
    sage_app, vault_id, _ = batch_app
    served = _Finished(sage_app)
    pieces, _ = _parts([2 * MIB, 2 * MIB])
    body = b"".join(pieces()) if whole else _file_part(0, 2 * MIB) + _OPEN_PART
    try:
        async with (
            serve_uvicorn_on_this_loop(served) as sage_url,
            _web_backend(sage_url, connections=1) as (url, _),
        ):
            async with (
                _raw_upload(url, vault_id, body, declare=len(body) + 1 if declare else 0) as (
                    reader,
                    _,
                ),
                asyncio.timeout(LIMIT / 2),
            ):
                status, envelope = await _raw_answer(reader)
                assert (status, envelope["code"]) == (408, "request_body_timeout"), envelope
                await served.done.wait()
            assert [file.closed for file in opened[:2]] == [True, True]
            assert (digests, staged) == ([], [])
            response = await _post(url, [1000], vault_id=vault_id)
        assert response.status_code == 200, response.text
        assert len(digests) == 1
    finally:
        for file in opened:
            file.close()


@pytest.mark.parametrize(("service", "status"), [("web backend", 200), ("SAGE", 400)])
async def test_the_ceiling_is_for_batch_uploads_alone(
    batch_app,  # noqa: F811
    monkeypatch,
    service,
    status,
):
    """Another call's body may be larger: it is passed on, or judged on its content."""
    monkeypatch.setenv("SAGE_MAX_BATCH_UPLOAD_BYTES", "1")
    app, vault_id, _ = batch_app
    if service == "web backend":
        app = await auth_app(with_session=True)
        sage = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
            base_url="http://sage.test",
        )
        app.state.sage_transport = HttpSageTransport(
            DelegatedSageClient("http://sage.test", StubOidc(), client=sage)
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={bff_settings().session_cookie_name: SESSION_ID},
    ) as client:
        response = await client.post(f"/sage_vaults/{vault_id}/documents", json={})
    assert response.status_code == status, response.text


async def test_an_upload_at_the_ceiling_is_admitted(batch_app, digests, monkeypatch):  # noqa: F811
    # The transfer channel has its own, smaller ceiling, which does not apply here.
    monkeypatch.setenv("SAGE_MAX_TRANSFER_BYTES", "10")
    monkeypatch.setenv("SAGE_MAX_BATCH_UPLOAD_BYTES", str(_parts([1000])[1]))
    sage_app, vault_id, _ = batch_app
    async with serve_uvicorn_on_this_loop(sage_app) as sage_url, _web_backend(sage_url) as (url, _):
        response = await _post(url, [1000], vault_id=vault_id)
    assert response.status_code == 200, response.text
    assert len(digests) == 1


@pytest.mark.parametrize("service", ["web backend", "SAGE"])
async def test_a_declared_length_over_the_ceiling_is_refused_unread(
    batch_app,  # noqa: F811
    monkeypatch,
    service,
):
    monkeypatch.setenv("SAGE_MAX_BATCH_UPLOAD_BYTES", str(MIB))
    app, vault_id, _ = batch_app
    sent, read = [], 0
    if service == "web backend":
        app = await auth_app(with_session=True)
        sage = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)),
            base_url="http://sage.test",
        )
        app.state.sage_transport = HttpSageTransport(
            DelegatedSageClient("http://sage.test", StubOidc(), client=sage)
        )

    async def body():
        nonlocal read
        for _ in range(17):
            read += 1
            yield b"x" * PIECE

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={bff_settings().session_cookie_name: SESSION_ID},
    ) as client:
        response = await client.post(
            f"/sage_vaults/{vault_id}/documents:batch",
            content=body(),
            headers={
                "content-type": f"multipart/form-data; boundary={BOUNDARY}",
                "content-length": str(17 * PIECE),
            },
        )
    assert response.status_code == 413, response.text
    assert (read, sent) == (0, [])


@pytest.mark.parametrize("declare", [True, False])
async def test_an_upload_cut_off_part_way_ingests_nothing(
    batch_app,  # noqa: F811
    monkeypatch,
    tmp_path,
    declare,
):
    """The browser goes away in the middle of an upload; a part must not count."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sage_app, vault_id, _ = batch_app
    opened = _track_received(monkeypatch)
    sent = 0

    async with serve_uvicorn_on_this_loop(sage_app) as sage_url:
        async with _web_backend(sage_url) as (url, watched):

            async def drop():
                nonlocal sent
                sent += 1
                if sent == 40:
                    async with asyncio.timeout(10):
                        while watched.received < MIB:
                            await asyncio.sleep(0.01)
                    raise ConnectionResetError

            with pytest.raises(ConnectionResetError):
                await _post(url, [MIB, 2 * MIB], vault_id=vault_id, declare=declare, between=drop)
    # Both servers have finished every request they began.
    assert opened and all(file.closed for file in opened)
    store = mcp_server._vaults[vault_id].graph_store
    docs, _ = await store.query_documents(limit=5, default_exclude_failed=False)
    assert docs == []
    assert list(Path(tmp_path).glob("sage-batch-ingest-*")) == []


@pytest.mark.parametrize("operation", ["documents:batch", "retrieval"])
async def test_the_declared_length_travels_with_the_forwarded_body(operation):
    received = []

    async def sage(request):
        received.append((request.headers.get("content-length"), await request.aread()))
        return httpx.Response(200)

    app = await auth_app(with_session=True)
    client = httpx.AsyncClient(transport=httpx.MockTransport(sage), base_url="http://sage.test")
    app.state.sage_transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", StubOidc(), client=client)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://bff.test",
        cookies={bff_settings().session_cookie_name: SESSION_ID},
    ) as browser:
        await browser.post(f"/sage_vaults/v/{operation}", content=b'{"a": 1}')
    assert received == [("8", b'{"a": 1}')]


async def test_the_received_copy_is_given_up_before_the_batch_runs(batch_app, monkeypatch):  # noqa: F811
    """A second copy of every upload would otherwise fill the disk through the batch."""
    _, vault_id, _ = batch_app
    received = [io.BytesIO(b"# one"), io.BytesIO(b"# two")]
    closed = []

    async def run(self, files, **kwargs):
        closed.extend(copy.closed for copy in received)
        return IngestSummary()

    monkeypatch.setattr(BatchIngestService, "run", run)
    uploads = [UploadedFile(f"f{n}.md", copy, "markdown") for n, copy in enumerate(received)]
    async for _ in stream_uploaded_batch_ingest(uploads, mcp_server._vaults[vault_id]):
        pass
    assert closed == [True, True]


async def test_a_cancelled_staging_leaves_nothing_behind(batch_app, monkeypatch, tmp_path):  # noqa: F811
    """A copy cannot be stopped, so the call waits for it before it removes the folder."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _, vault_id, _ = batch_app
    held = HeldFile(b"# two")
    uploads = [
        UploadedFile("one.md", io.BytesIO(b"# one"), "markdown"),
        UploadedFile("two.md", held, "markdown"),
    ]
    stream = stream_uploaded_batch_ingest(uploads, mcp_server._vaults[vault_id])
    call = asyncio.create_task(anext(stream))
    try:
        async with asyncio.timeout(LIMIT):
            await held.reading.wait()
            call.cancel()
            for _ in range(20):
                await asyncio.sleep(0)
            assert not call.done(), "the call ended while its copy was still running"
            assert list(tmp_path.glob("sage-batch-ingest-*/0/one.md"))
            held.release()
            with pytest.raises(asyncio.CancelledError):
                await call
    finally:
        held.release()
        await asyncio.gather(call, return_exceptions=True)
    assert not list(tmp_path.glob("sage-batch-ingest-*"))
