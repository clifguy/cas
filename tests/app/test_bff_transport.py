"""Tests for the backend-for-frontend -> SAGE transport seam (CAS-ADR-042).

The seam is one port (`SageTransport`) with two profile-selected bindings: an
in-process binding that dispatches against the co-located SAGE app, and an HTTP
binding that reaches SAGE over the wire carrying the user's delegated bearer.
These tests pin the port contract, the two bindings' distinct behavior, their
parity on a read, and the profile-registry selection.

Test IDs follow TX-NNN (Transport).
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.requests import ClientDisconnect

from app.backend import transport as transport_module
from app.backend.auth.oidc import AuthError, TokenGrant
from app.backend.auth.sage_client import DelegatedSageClient
from app.backend.auth.session_store import Session
from app.backend.transport import (
    HttpSageTransport,
    InProcessSageTransport,
    SageResponse,
    SageStreamingResponse,
    SageTransport,
    resolve_bff_transport,
)
from sage import profiles
from sage.api.errors import SAGEError
from sage.config import SageCoreConfig


def _session() -> Session:
    return Session(
        session_id="sid-1",
        subject="user-1",
        claims={"name": "Test User"},
        token_cache="cache-blob",
        expires_at=time.time() + 3600,
    )


class _StubOidc:
    """Minimal OidcService: mint a fixed token from the cache, or refuse.

    ``token=None`` models a session that cannot produce a delegated token, so
    ``acquire_sage_token`` raises before any HTTP traffic.
    """

    def __init__(self, token: str | None = "delegated-token") -> None:  # noqa: S107 -- test fixture token, not a real secret
        self._token = token
        self.calls: list[str] = []

    def acquire_sage_token(self, token_cache: str) -> TokenGrant:
        self.calls.append(token_cache)
        if self._token is None:
            raise AuthError("no delegated token available")
        return TokenGrant(access_token=self._token, token_cache=None)


def _mock_sage(
    recorder: list[httpx.Request],
    *,
    status: int = 200,
    json_body: dict | None = None,
) -> httpx.MockTransport:
    """An httpx transport that records every request and returns a fixed body."""

    def handler(request: httpx.Request) -> httpx.Response:
        recorder.append(request)
        return httpx.Response(status, json=json_body if json_body is not None else {"ok": True})

    return httpx.MockTransport(handler)


def _recording_sage_app(received: dict) -> FastAPI:
    """A tiny in-process SAGE app recording the Authorization header it sees."""
    app = FastAPI()

    @app.get("/sage_vaults/{vault}/stats")
    async def stats(vault: str, request: Request) -> dict:
        received["authorization"] = request.headers.get("authorization")
        received["vault"] = vault
        return {"vault": vault, "via": "in-process"}

    return app


def _shared_sage_app() -> FastAPI:
    """A SAGE app both bindings target, to assert read parity."""
    app = FastAPI()

    @app.get("/sage_vaults/{vault}/stats")
    async def stats(vault: str) -> dict:
        return {"vault": vault, "value": 42}

    return app


def test_tx_001_abc_rejects_incomplete_binding():
    """A `SageTransport` subclass that does not implement `request` cannot be
    instantiated.

    Anti-coincidental-pass: if `request` lost its `@abstractmethod`, the
    incomplete subclass would instantiate and this would not raise.
    """

    class Incomplete(SageTransport):
        pass

    with pytest.raises(TypeError):
        Incomplete()  # type: ignore[abstract]


def test_tx_002_both_bindings_satisfy_port():
    """Both real bindings are `SageTransport` subclasses and instantiate."""
    http = HttpSageTransport(DelegatedSageClient("http://sage.test", _StubOidc()))
    inproc = InProcessSageTransport(FastAPI())
    assert isinstance(http, SageTransport)
    assert isinstance(inproc, SageTransport)


async def test_tx_003_http_binding_attaches_delegated_bearer():
    """The HTTP binding carries `Authorization: Bearer <token>` on the call.

    Anti-coincidental-pass: drop the header (or skip `acquire_sage_token`) and
    the captured upstream request would carry no bearer.
    """
    recorder: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=_mock_sage(recorder), base_url="http://sage.test")
    transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", _StubOidc("tok-abc"), client=client)
    )

    response = await transport.request("GET", "/sage_vaults/cas/stats", session=_session())

    assert isinstance(response, SageResponse)
    assert response.status_code == 200
    assert len(recorder) == 1
    assert recorder[0].headers["authorization"] == "Bearer tok-abc"


async def test_tx_004_http_binding_never_calls_sage_without_a_token():
    """When the session cannot mint a token, the HTTP binding raises and SAGE
    is never reached.

    Anti-coincidental-pass: a binding that issued the request before minting
    the token would record an upstream call.
    """
    recorder: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=_mock_sage(recorder), base_url="http://sage.test")
    transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", _StubOidc(None), client=client)
    )

    with pytest.raises(AuthError):
        await transport.request("GET", "/sage_vaults/cas/stats", session=_session())

    assert recorder == []


async def test_tx_004b_http_binding_requires_a_session():
    """The HTTP binding refuses a call with no session before minting a token
    or reaching SAGE.

    Anti-coincidental-pass: a binding that skipped the session check would call
    `acquire_sage_token` (recorded) and/or reach the mock transport.
    """
    recorder: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=_mock_sage(recorder), base_url="http://sage.test")
    oidc = _StubOidc()
    transport = HttpSageTransport(DelegatedSageClient("http://sage.test", oidc, client=client))

    with pytest.raises(SAGEError) as excinfo:
        await transport.request("GET", "/sage_vaults/cas/stats", session=None)

    assert excinfo.value.status_code == 401
    assert recorder == []
    assert oidc.calls == []


async def test_tx_005_inprocess_binding_dispatches_without_a_bearer():
    """The in-process binding reaches the co-located SAGE app and carries no
    delegated bearer -- proving it is the direct, in-process path, distinct
    from the delegated-token HTTP binding.

    Anti-coincidental-pass: if `InProcessSageTransport` were an alias of the
    HTTP binding it would require a session and attach a bearer, so the
    recorded Authorization header would be non-null (and the no-session call
    would raise).
    """
    received: dict = {}
    transport = InProcessSageTransport(_recording_sage_app(received))

    response = await transport.request("GET", "/sage_vaults/cas/stats")

    assert response.status_code == 200
    assert b"in-process" in response.content
    assert received["vault"] == "cas"
    assert received["authorization"] is None


async def test_tx_006_parity_equivalent_result_for_a_read():
    """Both bindings, pointed at the same logical SAGE, return the same status
    and body for a read.

    Anti-coincidental-pass: pointing one binding at a different SAGE app would
    diverge the bodies; a binding that ignored its target and returned an empty
    body would diverge too.
    """
    sage_app = _shared_sage_app()
    inproc = InProcessSageTransport(sage_app)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sage_app), base_url="http://sage.test"
    )
    http = HttpSageTransport(
        DelegatedSageClient("http://sage.test", _StubOidc(), client=http_client)
    )

    via_inproc = await inproc.request("GET", "/sage_vaults/cas/stats")
    via_http = await http.request("GET", "/sage_vaults/cas/stats", session=_session())

    assert via_inproc.status_code == via_http.status_code == 200
    assert via_inproc.content == via_http.content


def test_tx_007_registration_and_profile_resolution():
    """Importing the transport module registers the seam for both profiles, and
    `resolve_bff_transport` selects the binding the active profile names.

    Anti-coincidental-pass: registering only one profile, or swapping the two
    builders, would make a resolution return the wrong binding type.
    """
    assert profiles.LOCAL_PROFILE in profiles.registered_profiles()
    assert profiles.CLOUD_PROFILE in profiles.registered_profiles()

    local_cfg = SageCoreConfig(profile="local")
    cloud_cfg = SageCoreConfig(profile="cloud")

    inproc = resolve_bff_transport(local_cfg, sage_app=FastAPI())
    http = resolve_bff_transport(
        cloud_cfg, sage_client=DelegatedSageClient("http://sage.test", _StubOidc())
    )

    assert isinstance(inproc, InProcessSageTransport)
    assert isinstance(http, HttpSageTransport)


async def test_tx_009_http_binding_streams_lazily_with_bearer():
    """`stream()` on the HTTP binding returns before the upstream body has been
    produced, carries the delegated bearer, and delivers the chunks on demand.

    Anti-coincidental-pass: an implementation routed through the buffered
    `request()` exhausts the upstream body before returning, so the laziness
    flag would already be flipped.
    """
    recorder: list[httpx.Request] = []
    produced = {"all": False}

    async def body():
        yield b"chunk-1"
        yield b"chunk-2"
        produced["all"] = True

    def handler(request: httpx.Request) -> httpx.Response:
        recorder.append(request)
        return httpx.Response(200, content=body())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://sage.test")
    transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", _StubOidc("tok-abc"), client=client)
    )

    sr = await transport.stream("GET", "/sage_vaults/cas/documents/d1/content", session=_session())

    assert isinstance(sr, SageStreamingResponse)
    assert sr.status_code == 200
    assert produced["all"] is False  # nothing consumed yet: the body is still lazy
    chunks = [chunk async for chunk in sr.stream]
    assert b"".join(chunks) == b"chunk-1chunk-2"
    assert produced["all"] is True
    await sr.aclose()
    assert recorder[0].headers["authorization"] == "Bearer tok-abc"


async def test_tx_010_inprocess_binding_keeps_client_alive_until_aclose():
    """The in-process binding's streamed body stays consumable after `stream()`
    returns, and `aclose` completes cleanly after full consumption.

    Scope note: httpx's ASGITransport runs the dispatched app to completion
    inside `send` and replays the collected chunks, so this binding cannot
    exhibit (or violate) bounded-memory laziness -- a per-call ``async with``
    client shape would pass here too. This test pins the port shape
    (post-return consumability + clean aclose) for the in-process binding;
    genuine stream laziness is the HTTP binding's contract, pinned by
    TX-009's produced-all flag.
    """
    from fastapi.responses import StreamingResponse

    app = FastAPI()

    @app.get("/sage_vaults/{vault}/documents/{doc}/content")
    async def content(vault: str, doc: str) -> StreamingResponse:
        async def chunks():
            yield b"alpha-"
            yield b"beta-"
            yield b"gamma"

        return StreamingResponse(chunks(), media_type="application/octet-stream")

    transport = InProcessSageTransport(app)

    sr = await transport.stream("GET", "/sage_vaults/cas/documents/d1/content")

    body = b"".join([chunk async for chunk in sr.stream])
    await sr.aclose()
    assert sr.status_code == 200
    assert body == b"alpha-beta-gamma"


async def test_tx_011_http_stream_requires_session():
    """`stream()` with no session refuses with the structured 401 before
    minting a token or reaching SAGE (mirror of TX-004b for the streaming
    method).

    Anti-coincidental-pass: a binding that skipped the session check would call
    `acquire_sage_token` (recorded) and/or reach the mock transport.
    """
    recorder: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=_mock_sage(recorder), base_url="http://sage.test")
    oidc = _StubOidc()
    transport = HttpSageTransport(DelegatedSageClient("http://sage.test", oidc, client=client))

    with pytest.raises(SAGEError) as excinfo:
        await transport.stream("GET", "/sage_vaults/cas/documents/d1/content", session=None)

    assert excinfo.value.status_code == 401
    assert recorder == []
    assert oidc.calls == []


async def test_tx_012_stream_parity_across_bindings():
    """Both bindings, pointed at the same streaming SAGE route, deliver the
    same status and joined body (mirror of TX-006 for the streaming method).

    Anti-coincidental-pass: per-binding divergence in header or body handling
    (e.g. one binding truncating or double-reading the stream) diverges the
    joined bodies.
    """
    from fastapi.responses import StreamingResponse

    app = FastAPI()

    @app.get("/sage_vaults/{vault}/documents/{doc}/content")
    async def content(vault: str, doc: str) -> StreamingResponse:
        async def chunks():
            yield b"one-"
            yield b"two"

        return StreamingResponse(chunks(), media_type="application/octet-stream")

    inproc = InProcessSageTransport(app)
    http_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sage.test"
    )
    http = HttpSageTransport(
        DelegatedSageClient("http://sage.test", _StubOidc(), client=http_client)
    )

    via_inproc = await inproc.stream("GET", "/sage_vaults/cas/documents/d1/content")
    via_http = await http.stream("GET", "/sage_vaults/cas/documents/d1/content", session=_session())

    inproc_body = b"".join([chunk async for chunk in via_inproc.stream])
    http_body = b"".join([chunk async for chunk in via_http.stream])
    await via_inproc.aclose()
    await via_http.aclose()

    assert via_inproc.status_code == via_http.status_code == 200
    assert inproc_body == http_body == b"one-two"


def test_tx_008_sage_client_builds_an_explicit_generous_timeout():
    """A `DelegatedSageClient` that builds its own `httpx.AsyncClient` gives it an
    explicit, generous timeout instead of inheriting httpx's 5 s default read
    timeout, so a slow-but-successful SAGE response (cold abstract-model load,
    pgvector query latency, a scale-from-zero replica warm-up) is not cut off
    mid-flight and surfaced as a spurious upstream failure.

    Anti-coincidental-pass: without the explicit timeout the client carries
    httpx's `Timeout(5.0)` default, so `.read` would be 5.0, not 30.0.
    """
    client = DelegatedSageClient("http://sage.test", _StubOidc())

    timeout = client._client.timeout
    assert timeout.read == 30.0
    assert timeout.write == 30.0
    assert timeout.connect == 5.0
    assert timeout.pool == 5.0


async def test_a_streams_read_limit_replaces_only_the_read_limit():
    """An unreachable SAGE is still reported quickly on a route that may be silent."""
    seen: list[dict[str, float]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200)

    client = DelegatedSageClient("http://sage.test", _StubOidc())
    client._client._transport = httpx.MockTransport(answer)
    for limit in (None, 300.0):
        await (await client.stream("GET", "/x", _session(), read_timeout=limit)).aclose()
    general = {"connect": 5.0, "read": 30.0, "write": 30.0, "pool": 5.0}
    assert seen == [general, general | {"read": 300.0}]
    await client.aclose()


def _echo_sage_app() -> FastAPI:
    """A SAGE app answering one POST with the body and every query value it got,
    once buffered and once as a stream."""
    from fastapi.responses import StreamingResponse

    app = FastAPI()

    async def _echo(request: Request) -> bytes:
        body = await request.body()
        tags = ",".join(request.query_params.getlist("tag"))
        return f"{body.decode()}|{tags}".encode()

    @app.post("/sage_vaults/{vault}/echo")
    async def echo(vault: str, request: Request) -> StreamingResponse:
        payload = await _echo(request)

        async def chunks():
            yield payload

        return StreamingResponse(chunks(), media_type="text/plain")

    return app


@pytest.mark.parametrize("port_method", ["request", "stream"])
@pytest.mark.parametrize("binding", ["in-process", "http"])
async def test_tx_013_bindings_forward_body_and_repeated_query_names(binding, port_method):
    """Both bindings, through both port methods, deliver the request body and
    every value of a query name given more than once, in order.

    Anti-coincidental-pass: a binding that turns the parameters into a mapping
    keeps one value per name, and a `stream()` that drops `content` delivers an
    empty body.
    """
    app = _echo_sage_app()
    if binding == "in-process":
        transport: SageTransport = InProcessSageTransport(app)
        kwargs: dict = {}
    else:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sage.test"
        )
        transport = HttpSageTransport(
            DelegatedSageClient("http://sage.test", _StubOidc(), client=client)
        )
        kwargs = {"session": _session()}
    params = [("tag", "a"), ("tag", "b")]

    if port_method == "request":
        response = await transport.request(
            "POST", "/sage_vaults/cas/echo", params=params, content=b"payload", **kwargs
        )
        body = response.content
    else:
        streamed = await transport.stream(
            "POST", "/sage_vaults/cas/echo", params=params, content=b"payload", **kwargs
        )
        body = b"".join([chunk async for chunk in streamed.stream])
        await streamed.aclose()

    assert body == b"payload|a,b"


class _Body:
    """Body pieces that also report when their source was closed."""

    def __init__(self, *pieces, then=None):
        self._pieces, self._then = pieces, then
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        try:
            for piece in self._pieces:
                yield piece
            self.waiting.set()
            if self._then is not None:
                await self._then()
        finally:
            self.closed = True


class _Sage(httpx.AsyncBaseTransport):
    """SAGE played by a function that takes the body itself, piece by piece.

    httpx's own mock transport reads the whole body before it calls the function.
    """

    def __init__(self, answer):
        self._answer = answer

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._answer(request)


@contextlib.asynccontextmanager
async def _hosted(answer, oidc=None):
    """The hosted binding over a SAGE played by ``answer``."""
    async with httpx.AsyncClient(transport=_Sage(answer), base_url="http://sage.test") as client:
        yield HttpSageTransport(
            DelegatedSageClient("http://sage.test", oidc or _StubOidc(), client=client)
        )


async def _send(transport, port_method, content) -> bytes:
    """Send ``content`` through one port method, and return the answer's body."""
    call = getattr(transport, port_method)
    async with asyncio.timeout(5):
        answer = await call("POST", "/sage_vaults/cas/echo", session=_session(), content=content)
        if port_method == "request":
            return answer.content
        try:
            return b"".join([piece async for piece in answer.stream])
        finally:
            await answer.aclose()


async def _echo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=await request.aread())


@pytest.fixture
def silence(monkeypatch) -> float:
    """A short limit on how long the browser may send nothing."""
    monkeypatch.setattr(transport_module, "BODY_SILENCE_SECONDS", 0.2, raising=False)
    return 0.2


_BOTH = pytest.mark.parametrize("port_method", ["request", "stream"])


def test_a_browser_may_be_silent_for_thirty_seconds():
    assert transport_module.BODY_SILENCE_SECONDS == 30.0


@_BOTH
@pytest.mark.parametrize("pieces", [(), (b"one",)], ids=["no first piece", "part way"])
async def test_a_body_that_stops_is_refused_and_closed(silence, port_method, pieces):
    body = _Body(*pieces, then=asyncio.Event().wait)
    async with _hosted(_echo) as transport:
        with pytest.raises(SAGEError) as refused:
            await _send(transport, port_method, body)
    assert (refused.value.status_code, refused.value.code) == (408, "request_body_timeout")
    assert body.closed


@_BOTH
async def test_empty_frames_do_not_count_as_progress(silence, port_method):
    """The browser's side goes on sending events that carry no bytes."""

    async def receive():
        await asyncio.sleep(silence / 4)
        return {"type": "http.request", "body": b"", "more_body": True}

    browser = Request({"type": "http", "method": "POST", "headers": []}, receive)
    async with _hosted(_echo) as transport:
        with pytest.raises(SAGEError) as refused:
            await _send(transport, port_method, browser.stream())
    assert refused.value.code == "request_body_timeout"


@_BOTH
async def test_only_waiting_for_the_browser_counts(silence, port_method):
    """Signing the call, a SAGE slow to take each piece, and its slow answer are
    each longer than the limit; the pieces were there whenever they were asked for."""

    class SlowOidc(_StubOidc):
        def acquire_sage_token(self, token_cache: str) -> TokenGrant:
            time.sleep(2 * silence)
            return super().acquire_sage_token(token_cache)

    async def slow(request: httpx.Request) -> httpx.Response:
        taken = []
        async for piece in request.stream:
            await asyncio.sleep(1.5 * silence)
            taken.append(piece)

        async def answer():
            for piece in taken:
                await asyncio.sleep(1.5 * silence)
                yield piece

        return httpx.Response(200, content=answer())

    async with _hosted(slow, SlowOidc()) as transport:
        assert await _send(transport, port_method, _Body(b"one", b"two")) == b"onetwo"


@_BOTH
async def test_a_slow_body_may_take_longer_than_the_limit_in_all(silence, port_method):
    async def paced():
        for _ in range(8):
            await asyncio.sleep(silence / 4)
            yield b"x"

    async with _hosted(_echo) as transport:
        assert await _send(transport, port_method, paced()) == b"x" * 8


@_BOTH
@pytest.mark.parametrize("fault", [ClientDisconnect, TimeoutError], ids=lambda f: f.__name__)
async def test_a_fault_in_the_body_is_passed_on_as_it_is(silence, port_method, fault):
    """A departed browser, or a timeout that is not this limit's, is not a silence."""
    raised = fault()

    async def fail():
        raise raised

    async with _hosted(_echo) as transport:
        with pytest.raises(fault) as seen:
            await _send(transport, port_method, _Body(b"one", then=fail))
    assert seen.value is raised


@_BOTH
@pytest.mark.parametrize("fault", [httpx.WriteTimeout, httpx.PoolTimeout, httpx.ConnectError])
async def test_a_sage_that_fails_part_way_is_reported_and_the_body_closed(
    silence, port_method, fault
):
    async def fail(request: httpx.Request) -> httpx.Response:
        async for _ in request.stream:
            raise fault("no longer there")
        raise AssertionError("the body was empty")

    body = _Body(b"one", b"two")
    async with _hosted(fail) as transport:
        with pytest.raises(fault):
            await _send(transport, port_method, body)
        assert body.closed


@_BOTH
async def test_a_cancelled_call_closes_the_body(silence, port_method, monkeypatch):
    monkeypatch.setattr(transport_module, "BODY_SILENCE_SECONDS", 60, raising=False)
    body = _Body(b"one", then=asyncio.Event().wait)
    async with _hosted(_echo) as transport:
        call = asyncio.create_task(_send(transport, port_method, body))
        async with asyncio.timeout(5):
            await body.waiting.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert body.closed


@_BOTH
async def test_a_refused_call_pulls_nothing(silence, port_method):
    body = _Body(b"one")
    async with _hosted(_echo, _StubOidc(None)) as transport:
        with pytest.raises(AuthError):
            await _send(transport, port_method, body)
    assert not body.waiting.is_set()


@_BOTH
@pytest.mark.parametrize("content", [b"payload", None])
async def test_a_body_already_in_hand_is_sent_as_it_is(silence, port_method, content):
    sent: list[httpx.Request] = []

    async def record(request: httpx.Request) -> httpx.Response:
        await request.aread()
        sent.append(request)
        return httpx.Response(200)

    async with _hosted(record) as transport:
        await _send(transport, port_method, content)
    assert sent[0].content == (content or b"")
    assert "transfer-encoding" not in sent[0].headers
