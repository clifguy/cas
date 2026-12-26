"""Every delivery of a stored file reports the size of the bytes it sends.

A document library may state no size, or an old one, in a file's metadata until the
file is read. The real Graph client runs here against a library that does so.
"""

import asyncio
import base64
import contextlib
import gzip
import hashlib
import json
import tempfile
import threading
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import sage.mcp_init as mcp_init
from sage.api._disposition import SourceResponse
from sage.api.errors import (
    ContentTooLargeError,
    VaultSourceStoreRefusedError,
    VaultSourceStoreUnavailableError,
)
from sage.app import create_app
from sage.config import StackTransferConfig
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import Document
from sage.services.documents import DocumentsService
from sage.services.transfer import get_transfer_store, reset_transfer_store
from sage.vault_source_binding import _SOURCE_CHUNK_BYTES, OpenedSource
from tests.helpers.slow_library import HOLD, LIMIT, slow_library
from tests.helpers.vault_source_selection import select_vault_source_binding

BODY = b"# Stored\n\n" + b"0123456789abcdef" * 10_000
PATH = "imports/stored.md"
DOC = "deadbeef_stored"
STATED = {"zero": 0, "too small": 7, "too large": len(BODY) + 999, "right": len(BODY)}


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


Got = namedtuple("Got", "size received digest")


def got(size, body):
    """What a delivery reported and sent, short enough for a failure to print."""
    return Got(size, len(body), digest(body))


WHOLE = got(len(BODY), BODY)


async def record(graph_store):
    now = datetime.now(timezone.utc)
    await graph_store.insert_document(
        Document(
            id=DOC,
            title="Stored",
            source_type=SourceType.MARKDOWN,
            source_path=PATH,
            lifecycle_status="active",
            source_content_hash=digest(BODY),
            stored_content_hash=digest(BODY),
            adapter_version="0.1.0",
            created_by="testuser",
            created_at=now,
            last_modified_by="testuser",
            updated_at=now,
            projected_at=now,
            pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
        )
    )


@pytest.fixture
async def library(monkeypatch, graph_store, minimal_config):
    library = slow_library(monkeypatch)
    library.items[f"vaults/{minimal_config.vault.id}/{PATH}"] = BODY
    await record(graph_store)
    return library


@pytest.fixture
def documents(graph_store, minimal_config):
    return DocumentsService(graph_store, minimal_config)


@pytest.fixture
def app(documents, minimal_config):
    app = create_app()
    app.state.vault_registry = {
        minimal_config.vault.id: SimpleNamespace(config=minimal_config, documents_service=documents)
    }
    reset_transfer_store()
    yield app
    reset_transfer_store()


def content_request(config):
    return f"/sage_vaults/{config.vault.id}/documents/{DOC}/content", {}


def transfer_request(config):
    """A download whose recipe recorded a size that is not the file's."""
    minted = get_transfer_store().mint_download_source(
        config.vault.id,
        document_id=DOC,
        source_path=PATH,
        filename="stored.md",
        content_hash=digest(BODY),
        content_size=3,
        ttl_seconds=60,
    )
    return f"/download/{minted.transfer_id}", {"X-Download-Token": minted.token}


ROUTES = {"content route": content_request, "transfer download": transfer_request}


async def fetch(app, config, route):
    path, headers = ROUTES[route](config)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, headers=headers)


@pytest.fixture
def recipe(documents, monkeypatch):
    async def mint():
        config = mcp_init.get_stack_config().model_copy(
            update={"transfer": StackTransferConfig(public_base_url="https://sage.example.org")}
        )
        with monkeypatch.context() as patch:
            patch.setattr(mcp_init, "caller_local_filesystem_reachable", lambda: False)
            patch.setattr(mcp_init, "get_stack_config", lambda: config)
            return await documents.get_document_with_content(DOC, False, "/caller/out.md")

    return mint


@pytest.fixture
def deliver(app, documents, minimal_config, recipe, tmp_path):
    async def run(how):
        if how in ROUTES:
            reply = await fetch(app, minimal_config, how)
            assert reply.status_code == 200, reply.text
            return got(int(reply.headers["Content-Length"]), reply.content)
        if how == "inline":
            read = await documents.get_document_with_content(DOC, True, None)
            assert read.read_meta.body_length == read.content_size
            return got(read.content_size, base64.b64decode(read.content))
        if how == "to a path":
            read = await documents.get_document_with_content(DOC, False, str(tmp_path / "out.md"))
            assert read.content_hash == digest(BODY)
            return got(read.content_size, (tmp_path / "out.md").read_bytes())
        minted = await recipe()
        assert minted.content_hash == digest(BODY)
        return got(minted.content_size, BODY)

    return run


DELIVERIES = [*ROUTES, "inline", "to a path", "recipe"]


@pytest.mark.parametrize("stated", STATED)
@pytest.mark.parametrize("how", DELIVERIES)
async def test_the_size_is_that_of_the_bytes_delivered(how, stated, library, deliver):
    library.stated = STATED[stated]
    assert await deliver(how) == WHOLE
    assert library.replies == 0


async def test_a_recipe_takes_its_digest_and_size_from_one_read(library, recipe):
    reads = []

    def longer_each_time(body):
        reads.append(body + b"x" * len(reads))
        return library.whole(reads[-1])

    library.reply = longer_each_time
    minted = await recipe()
    assert (minted.content_size, minted.content_hash) == (len(reads[0]), digest(reads[0]))


@pytest.mark.parametrize("headers", [None, {}], ids=["sized", "counted"])
def test_a_file_is_sent_in_bounded_chunks(headers, library, minimal_config):
    library.reply = lambda body: library.whole(body, headers=headers)
    store = mcp_init.resolve_stack_vault_source_store(None)
    with store.open_source(minimal_config.vault.id, Path("unused"), PATH) as source:
        chunks = list(source)
    assert b"".join(chunks) == BODY
    assert max(map(len, chunks)) <= _SOURCE_CHUNK_BYTES


@pytest.mark.parametrize("how", DELIVERIES)
async def test_a_file_kept_on_disk_is_delivered_whole(
    how, monkeypatch, graph_store, minimal_config, tmp_vault_dir, deliver
):
    select_vault_source_binding(monkeypatch, "filesystem")
    stored = tmp_vault_dir / "sources" / PATH
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(BODY)
    await record(graph_store)
    assert await deliver(how) == WHOLE


UNSIZED = {
    "no length": lambda lib, body: lib.whole(body, headers={}),
    "unreadable length": lambda lib, body: lib.whole(body, headers={"Content-Length": "many"}),
    "two lengths": lambda lib, body: lib.whole(
        body, headers=[("Content-Length", "5"), ("Content-Length", "5")]
    ),
    "chunked": lambda lib, body: lib.whole(
        body, headers={"Transfer-Encoding": "chunked", "Content-Length": "5"}
    ),
    "encoded": lambda lib, body: lib.whole(
        gzip.compress(body), headers={"Content-Encoding": "gzip", "Content-Length": "5"}
    ),
}


@pytest.mark.parametrize("how", [*ROUTES, "inline"])
@pytest.mark.parametrize("unsized", UNSIZED)
async def test_a_reply_that_does_not_say_its_size_is_counted_first(
    how, unsized, library, deliver, monkeypatch
):
    copies, make = [], tempfile.TemporaryFile

    def kept(*args, **kwargs):
        copies.append(make(*args, **kwargs))
        return copies[-1]

    monkeypatch.setattr(tempfile, "TemporaryFile", kept)
    library.reply = lambda body: UNSIZED[unsized](library, body)
    assert await deliver(how) == WHOLE
    assert library.replies == 0
    assert [copy.closed for copy in copies] == [True]


def refuse_to_connect(library, body):
    raise httpx.ConnectError("dropped")


def fail_while_counting(library, body):
    return library.whole(body[:60_000], headers={}, fault=httpx.ReadError("dropped"))


FAILURES = {
    "denied": (lambda lib, body: httpx.Response(403, text="tenant detail"), 502),
    "gone": (lambda lib, body: httpx.Response(404), 502),
    "throttled": (lambda lib, body: httpx.Response(503), 503),
    "partial": (lambda lib, body: httpx.Response(206, content=body[:9]), 503),
    "no connection": (refuse_to_connect, 503),
    "cut short while counted": (fail_while_counting, 503),
}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("failure", FAILURES)
async def test_a_failure_to_open_is_answered_before_any_byte(
    route, failure, library, app, minimal_config
):
    reply_with, status = FAILURES[failure]
    library.reply = lambda body: reply_with(library, body)
    reply = await fetch(app, minimal_config, route)
    assert reply.status_code == status
    assert reply.json()["code"].startswith("vault_source_store_")
    assert "tenant detail" not in json.dumps(reply.json())
    assert library.replies == 0


@pytest.mark.parametrize("route", ROUTES)
async def test_no_room_to_count_a_reply_is_answered_before_any_byte(
    route, library, app, minimal_config, monkeypatch
):
    class Full:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def write(self, chunk):
            raise OSError(28, "No space left on device")

    library.reply = lambda body: library.whole(body, headers={})
    monkeypatch.setattr(tempfile, "TemporaryFile", Full)
    reply = await fetch(app, minimal_config, route)
    assert (reply.status_code, library.replies) == (503, 0)


@pytest.mark.parametrize("stated", [0, 10**12])
async def test_the_inline_limit_is_held_to_the_content(stated, library, documents, monkeypatch):
    library.stated = stated
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", str(len(BODY)))
    assert (await documents.get_document_with_content(DOC, True, None)).content_size == len(BODY)
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", str(len(BODY) - 1))
    with pytest.raises(ContentTooLargeError) as refused:
        await documents.get_document_with_content(DOC, True, None)
    assert refused.value.detail["size_bytes"] == len(BODY)
    assert library.replies == 0


async def test_a_file_over_the_inline_limit_is_refused_unread(library, documents, monkeypatch):
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", "10")
    library.reply = lambda body: library.whole(
        b"", headers={"Content-Length": "11"}, fault=httpx.ReadError("read")
    )
    with pytest.raises(ContentTooLargeError):
        await documents.get_document_with_content(DOC, True, None)


async def test_more_bytes_than_stated_are_held_to_the_inline_limit(library, documents, monkeypatch):
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", "10")
    library.reply = lambda body: library.whole(b"x" * 11, headers={"Content-Length": "7"})
    with pytest.raises(ContentTooLargeError) as refused:
        await documents.get_document_with_content(DOC, True, None)
    assert refused.value.detail["size_bytes"] == 11
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", "11")
    assert (await documents.get_document_with_content(DOC, True, None)).content_size == 11


@pytest.mark.parametrize("route", ROUTES)
async def test_a_transfer_that_breaks_ends_short_of_its_length(route, library, app, minimal_config):
    library.reply = lambda body: library.whole(
        body[:100_000],
        headers={"Content-Length": str(len(body))},
        fault=httpx.RemoteProtocolError("incomplete"),
    )
    reply = await fetch(app, minimal_config, route)
    assert int(reply.headers["Content-Length"]) == len(BODY)
    assert len(reply.content) < len(BODY)
    assert digest(reply.content) == digest(BODY[: len(reply.content)])
    assert library.replies == 0


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("sent", [0, 1, 2], ids=["at the headers", "first chunk", "second chunk"])
@pytest.mark.parametrize("server", ["2.4", "2.3"], ids=["send fails", "disconnect told"])
async def test_a_client_that_leaves_frees_the_connection(
    route, sent, server, library, app, minimal_config
):
    """Told of the loss by a failed send, or by a message, as the server's version has it."""
    path, headers = ROUTES[route](minimal_config)
    gone, messages = asyncio.Event(), []
    asked = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        if asked:
            return asked.pop()
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        if len(messages) > sent:
            gone.set()
            if server == "2.4":
                raise OSError("client gone")
            await asyncio.sleep(HOLD)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": server},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test")]
        + [(name.lower().encode(), value.encode()) for name, value in headers.items()],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    with contextlib.suppress(Exception):
        await asyncio.wait_for(app(scope, receive, send), LIMIT)
    assert messages[0]["status"] == 200
    assert len(messages) == sent + 1
    assert library.replies == 0


@pytest.mark.parametrize("route", ROUTES)
async def test_a_caller_cancelled_while_the_file_opens_frees_the_connection(
    route, library, app, minimal_config
):
    reached, release = threading.Event(), threading.Event()

    def held(body):
        reply = library.whole(body)
        reached.set()
        release.wait(HOLD)
        return reply

    library.reply = held
    read = asyncio.create_task(fetch(app, minimal_config, route))
    try:
        assert await asyncio.to_thread(reached.wait, LIMIT)
        read.cancel()
        await asyncio.sleep(0.02)
        assert library.replies == 1
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert library.replies == 0


def test_a_response_that_cannot_be_built_closes_its_source():
    closed = []
    source = OpenedSource(1, iter([b"x"]), lambda: closed.append(True))
    with pytest.raises(TypeError):
        SourceResponse(source, filename=None, media_type="text/plain")
    assert closed == [True]


@pytest.mark.parametrize(
    ("fault", "error"),
    [(503, VaultSourceStoreUnavailableError), (403, VaultSourceStoreRefusedError)],
)
async def test_a_refusal_to_open_is_typed_for_every_reader(fault, error, library, deliver):
    library.reply = lambda body: httpx.Response(fault)
    for how in ("inline", "to a path", "recipe"):
        with pytest.raises(error):
            await deliver(how)
