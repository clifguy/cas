"""The web backend asks SAGE for progress events uncompressed, and for nothing else so."""

import asyncio
import zlib

import httpx
import pytest

from app.backend.auth.sage_client import DelegatedSageClient
from app.backend.transport import HttpSageTransport
from tests.deploy._stub_server import serve_uvicorn_on_this_loop
from tests.helpers.bff_session import (
    SESSION_ID,
    StubOidc,
    auth_app,
    bff_settings,
    sessioned_client,
)

EVENT = b'data: {"n": 1}\n\n'


@pytest.mark.parametrize("route", ["documents:batch", "maintenance/reabstract-deferred"])
async def test_an_event_arrives_whole_before_the_next_is_written(route):
    """An intermediary that compresses holds the end of what it was last given."""
    read = asyncio.Event()

    async def compressing_sage(scope, receive, send):
        while (await receive()).get("more_body"):
            pass
        accepts = dict(scope["headers"]).get(b"accept-encoding", b"").decode()
        gzip = zlib.compressobj(wbits=31) if "gzip" in accepts else None
        headers = [(b"content-type", b"text/event-stream")]
        if gzip:
            headers.append((b"content-encoding", b"gzip"))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        first = gzip.compress(EVENT) if gzip else EVENT
        await send({"type": "http.response.body", "body": first, "more_body": True})
        await read.wait()
        await send({"type": "http.response.body", "body": gzip.flush() if gzip else b""})

    app = await auth_app(with_session=True)
    async with (
        serve_uvicorn_on_this_loop(compressing_sage) as sage_url,
        httpx.AsyncClient(base_url=sage_url) as sage,
        serve_uvicorn_on_this_loop(app) as url,
        httpx.AsyncClient(
            base_url=url, cookies={bff_settings().session_cookie_name: SESSION_ID}
        ) as browser,
    ):
        app.state.sage_transport = HttpSageTransport(
            DelegatedSageClient(sage_url, StubOidc(), client=sage)
        )
        try:
            async with asyncio.timeout(5):
                async with browser.stream("POST", f"/sage_vaults/v/{route}", content=b"{}") as got:
                    assert got.status_code == 200
                    assert await anext(got.aiter_bytes()) == EVENT
                    read.set()
        finally:
            read.set()


@pytest.mark.parametrize("path", ["/sage_vaults", "/sage_vaults/v/documents/00000000_a/content"])
async def test_other_calls_still_accept_compression(path):
    accepted = []

    def sage(request):
        accepted.append(request.headers["accept-encoding"])
        return httpx.Response(200)

    app = await auth_app(with_session=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(sage), base_url="http://sage.test"
    ) as client:
        app.state.sage_transport = HttpSageTransport(
            DelegatedSageClient("http://sage.test", StubOidc(), client=client)
        )
        async with sessioned_client(app) as browser:
            assert (await browser.get(path)).status_code == 200
    assert [("gzip" in value) for value in accepted] == [True]
