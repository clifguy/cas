"""Only a refusal of the user's own sign-in is reported as a lapsed one."""

import base64
import contextlib
import json
import time
from types import SimpleNamespace

import httpx
import msal
import pytest
import requests

from app.backend.auth.oidc import MsalOidcService
from app.backend.auth.sage_client import DelegatedSageClient
from app.backend.transport import HttpSageTransport
from tests.helpers.bff_session import SESSION_ID, auth_app, bff_settings, live_session

AUTHORITY = "https://login.microsoftonline.com/t"
_LAPSED = (401, "auth_required")
_UNAVAILABLE = (503, "identity_provider_unavailable")
_DISCOVERED = {
    "tenant_discovery_endpoint": f"{AUTHORITY}/v2.0/.well-known/openid-configuration",
    "issuer": f"{AUTHORITY}/v2.0",
    "authorization_endpoint": f"{AUTHORITY}/oauth2/v2.0/authorize",
    "token_endpoint": f"{AUTHORITY}/oauth2/v2.0/token",
}


class _Reply:
    headers: dict = {}

    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = body if isinstance(body, str) else json.dumps(body)


class _Provider:
    """The identity provider: both of its endpoints do as told."""

    def __init__(self, token_reply, discovery_reply=None):
        self.posts = 0
        self.redeemed = []
        self._token_reply = token_reply
        self._discovery_reply = discovery_reply

    def get(self, url, **kwargs):
        return self._discovery_reply or _Reply(200, _DISCOVERED | {"metadata": []})

    def post(self, url, **kwargs):
        self.posts += 1
        self.redeemed.append(kwargs["data"]["refresh_token"])
        if isinstance(self._token_reply, Exception):
            raise self._token_reply
        return self._token_reply

    def close(self):
        return None


def _part(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def _expired_cache(user="u", refresh_token="refresh"):  # noqa: S107 -- synthetic token
    claims = {"oid": user, "sub": user, "iss": "i", "aud": "c", "exp": 9999999999}
    scope = bff_settings().sage_scope
    cache = msal.SerializableTokenCache()
    cache.add(
        {
            "client_id": "c",
            "scope": [scope],
            "token_endpoint": f"{AUTHORITY}/oauth2/v2.0/token",
            "environment": "login.microsoftonline.com",
            "response": {
                "access_token": "old",
                "expires_in": 1,
                "scope": scope,
                "refresh_token": refresh_token,
                "client_info": _part({"uid": user, "utid": "t"}),
                "id_token": f"x.{_part(claims)}.y",
            },
        }
    )
    return cache.serialize()


@pytest.mark.parametrize(
    ("provider", "answer"),
    [
        (_Provider(_Reply(400, {"error": "invalid_grant", "suberror": "bad_token"})), _LAPSED),
        (_Provider(_Reply(400, {"error": "interaction_required"})), _LAPSED),
        (_Provider(_Reply(400, {"error": "login_required"})), _LAPSED),
        (_Provider(_Reply(400, {"error": "consent_required"})), _LAPSED),
        (None, _LAPSED),
        (_Provider(_Reply(429, {})), _UNAVAILABLE),
        (_Provider(_Reply(429, [])), _UNAVAILABLE),
        (_Provider(_Reply(429, None)), _UNAVAILABLE),
        (_Provider(_Reply(200, {"access_token": None})), _UNAVAILABLE),
        (_Provider(_Reply(200, {"access_token": ""})), _UNAVAILABLE),
        (_Provider(_Reply(200, {"access_token": 123})), _UNAVAILABLE),
        (_Provider(_Reply(200, {"access_token": "new", "id_token": "incomplete"})), _UNAVAILABLE),
        (_Provider(_Reply(503, "<html>busy</html>")), _UNAVAILABLE),
        (_Provider(_Reply(403, "<html>busy</html>")), _UNAVAILABLE),
        (_Provider(requests.ConnectionError("no route")), _UNAVAILABLE),
        (_Provider(requests.Timeout("slow")), _UNAVAILABLE),
        (_Provider(_Reply(503, {"error": "temporarily_unavailable"})), _UNAVAILABLE),
        (_Provider(_Reply(429, {"error": "temporarily_unavailable"})), _UNAVAILABLE),
        (_Provider(_Reply(429, "<html>busy</html>")), _UNAVAILABLE),
        (_Provider(_Reply(429, {"message": "Too many requests"})), _UNAVAILABLE),
        (_Provider(_Reply(400, {"error": {"code": "busy"}})), _UNAVAILABLE),
        (_Provider(_Reply(401, {"error": "invalid_client"})), _UNAVAILABLE),
        (_Provider(None, _Reply(304, "")), _UNAVAILABLE),
        # Read again after a refusal, for the authority's other names.
        (
            _Provider(_Reply(400, {"error": "invalid_grant"}), _Reply(200, _DISCOVERED)),
            _UNAVAILABLE,
        ),
    ],
    ids=[
        "revoked",
        "interaction",
        "login",
        "consent",
        "empty-cache",
        "empty-object",
        "array",
        "null",
        "null-token",
        "empty-token",
        "numeric-token",
        "incomplete-id-token",
        "503-html",
        "403-retry-after",
        "connect",
        "timeout",
        "5xx",
        "429",
        "429-html",
        "429-no-error",
        "error-object",
        "secret",
        "discovery",
        "discovery-incomplete",
    ],
)
async def test_a_failed_renewal_is_classified_by_whose_fault_it_is(provider, answer, caplog):
    app = await auth_app(with_session=True)
    session = await app.state.bff_auth.store.get_session(SESSION_ID)
    session.token_cache = _expired_cache() if provider else ""
    await app.state.bff_auth.store.create_session(session)
    sent = []
    sage = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)),
        base_url="http://sage.test",
    )
    retry = (
        provider
        and isinstance(provider._token_reply, _Reply)
        and provider._token_reply.status_code in {429, 503, 403}
    )
    if retry:
        provider._token_reply.headers = {"Retry-After": "60"}
    oidc = MsalOidcService(bff_settings(), http_client=provider or _Provider(None))
    app.state.sage_transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", oidc, client=sage)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://bff.test",
        cookies={bff_settings().session_cookie_name: SESSION_ID},
    ) as client:
        reads = []

        async def body():
            reads.append(True)
            yield b"payload"

        buffered = await client.get("/sage_vaults")
        response = await client.post("/sage_vaults/v/documents:batch", content=body())
    assert "<html>busy</html>" not in caplog.text
    assert not reads
    status, code = answer
    assert (buffered.status_code, buffered.json()["code"]) == answer
    assert (response.status_code, sent) == (status, [])
    assert response.json()["code"] == code
    if retry:
        assert provider.posts == 1


def test_a_valid_renewal_uses_and_closes_the_default_session(monkeypatch):
    closed = []
    reply = _Reply(200, {"access_token": "renewed", "expires_in": 3600, "token_type": "Bearer"})
    provider = _Provider(reply)
    monkeypatch.setattr(requests.Session, "get", lambda self, *a, **kw: provider.get(*a, **kw))
    monkeypatch.setattr(requests.Session, "post", lambda self, *a, **kw: provider.post(*a, **kw))
    monkeypatch.setattr(requests.Session, "close", lambda self: closed.append(True))
    grant = MsalOidcService(bff_settings()).acquire_sage_token(_expired_cache())
    assert grant.access_token == "renewed"
    assert closed == [True]


@pytest.mark.parametrize("bad_token", [None, "", " ", 7, [], {}])
async def test_rejected_rotation_preserves_the_session_for_recovery(bad_token):
    await _check_recovery({"refresh_token": bad_token})


@pytest.mark.parametrize("interval", [1800.0, 1800.1, True, -1])
async def test_invalid_refresh_interval_does_not_break_the_next_cache_lookup(interval):
    await _check_recovery({"refresh_in": interval})


async def _check_recovery(invalid_fields):
    app = await auth_app(with_session=True)
    store = app.state.bff_auth.store
    original = _expired_cache()
    await store.update_token_cache(SESSION_ID, original)
    success = {
        "access_token": "renewed",
        "expires_in": 3600,
        "token_type": "Bearer",
        # Match the cached account so the next request selects this token.
        "client_info": _part({"uid": "u", "utid": "t"}),
    }
    provider = _Provider(_Reply(200, {**success, **invalid_fields}))
    oidc = MsalOidcService(bff_settings(), http_client=provider)
    sent = []
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={})),
            base_url="http://sage.test",
        ) as sage,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://bff.test",
            cookies={bff_settings().session_cookie_name: SESSION_ID},
        ) as client,
    ):
        app.state.sage_transport = HttpSageTransport(
            DelegatedSageClient("http://sage.test", oidc, client=sage, store=store)
        )
        refused = await client.get("/sage_vaults")
        assert refused.status_code == 503
        assert refused.json()["code"] == "identity_provider_unavailable"
        assert not sent
        assert (await store.get_session(SESSION_ID)).token_cache == original

        provider._token_reply = _Reply(
            200, {**success, "refresh_token": "rotated", "refresh_in": 1800}
        )
        recovered = await client.get("/sage_vaults")
        assert recovered.status_code == 200
        assert len(sent) == 1 and provider.posts == 2
        saved = json.loads((await store.get_session(SESSION_ID)).token_cache)
        assert [item["secret"] for item in saved["RefreshToken"].values()] == ["rotated"]
        cached = await client.post("/sage_vaults/v/documents:batch", content=b"body")
        assert cached.status_code == 200
        assert len(sent) == 2 and provider.posts == 2


class _Clock:
    """The time the library sees; everything else keeps the real one."""

    def __init__(self):
        self.ahead = 0

    def time(self):
        return time.time() + self.ahead

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    for module in ("application", "token_cache", "individual_cache"):
        monkeypatch.setattr(f"msal.{module}.time", clock)
    return clock


def _grant(access_token, *, user="u", **fields):
    return _Reply(
        200,
        {
            "access_token": access_token,
            "expires_in": 3600,
            "token_type": "Bearer",
            "client_info": _part({"uid": user, "utid": "t"}),
            **fields,
        },
    )


@contextlib.asynccontextmanager
async def _web(provider, caches=None):
    """The web backend over real MSAL, with one signed-in session for each cache."""
    app = await auth_app(with_session=False)
    store = app.state.bff_auth.store
    for session_id, cache in (caches or {SESSION_ID: _expired_cache()}).items():
        session = live_session()
        session.session_id, session.token_cache = session_id, cache
        await store.create_session(session)
    sent, reads = [], []

    async def sage_app(request):
        sent.append((request.headers["Authorization"], await request.aread()))
        return httpx.Response(200, json={})

    async def body():
        reads.append(True)
        yield b"payload"

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(sage_app), base_url="http://sage.test"
        ) as sage,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://bff.test",
        ) as client,
    ):
        oidc = MsalOidcService(bff_settings(), http_client=provider)
        app.state.sage_transport = HttpSageTransport(
            DelegatedSageClient("http://sage.test", oidc, client=sage, store=store)
        )

        async def call(method="GET", session_id=SESSION_ID):
            headers = {"Cookie": f"{bff_settings().session_cookie_name}={session_id}"}
            if method == "GET":
                return await client.get("/sage_vaults", headers=headers)
            path = "/sage_vaults/v/documents:batch"
            return await client.post(path, content=body(), headers=headers)

        async def saved(session_id=SESSION_ID):
            return (await store.get_session(session_id)).token_cache

        yield SimpleNamespace(call=call, saved=saved, sent=sent, reads=reads)


def _answer(response):
    return response.status_code, response.json().get("code")


@pytest.mark.parametrize(
    ("fault", "remembered"),
    [
        (_Reply(429, {"error": "temporarily_unavailable"}, {"Retry-After": "60"}), True),
        (_Reply(503, "<html>busy</html>", {"Retry-After": "60"}), True),
        (_Reply(403, "<html>busy</html>", {"Retry-After": "60"}), True),
        (_grant("renewed", refresh_token=None), False),
        (requests.ConnectionError("no route"), False),
    ],
    ids=["429", "503-html", "403-html", "bad-rotation", "connect"],
)
async def test_a_session_recovers_from_a_fault_and_renews_again(clock, caplog, fault, remembered):
    provider = _Provider(fault)
    original = _expired_cache()
    async with _web(provider, {SESSION_ID: original}) as web:
        assert _answer(await web.call()) == _UNAVAILABLE
        assert _answer(await web.call("POST")) == _UNAVAILABLE
        assert provider.posts == (1 if remembered else 2)
        assert (web.sent, web.reads) == ([], [])
        assert await web.saved() == original

        clock.ahead += 61
        provider._token_reply = _grant("second", refresh_token="rotated-1")
        assert (await web.call()).status_code == 200
        posts = provider.posts
        assert (await web.call("POST")).status_code == 200
        assert provider.posts == posts
        assert web.sent == [("Bearer second", b""), ("Bearer second", b"payload")]

        clock.ahead += 3601
        provider._token_reply = _grant("third", refresh_token="rotated-2")
        assert (await web.call("POST")).status_code == 200
        assert provider.posts == posts + 1
        assert provider.redeemed[-2:] == ["refresh", "rotated-1"]
        assert web.sent[-1] == ("Bearer third", b"payload")
    assert "<html>busy</html>" not in caplog.text
    assert not [t for t in ("second", "third", "rotated-1", "rotated-2") if t in caplog.text]


async def test_a_renewal_without_rotation_keeps_the_refresh_token(clock):
    provider = _Provider(_grant("second"))
    async with _web(provider) as web:
        assert (await web.call()).status_code == 200
        clock.ahead += 3601
        provider._token_reply = _grant("third")
        assert (await web.call()).status_code == 200
        assert provider.redeemed == ["refresh", "refresh"]
        assert [bearer for bearer, _ in web.sent] == ["Bearer second", "Bearer third"]


async def test_a_grant_too_short_to_cache_is_used_and_renewed(clock):
    provider = _Provider(_grant("second", expires_in=60, refresh_token="rotated-1"))
    async with _web(provider) as web:
        assert (await web.call()).status_code == 200
        provider._token_reply = _grant("third", expires_in="3600", refresh_token="rotated-2")
        assert (await web.call()).status_code == 200
        assert (await web.call()).status_code == 200
        assert provider.redeemed == ["refresh", "rotated-1"]
        assert [bearer for bearer, _ in web.sent] == ["Bearer second", *["Bearer third"] * 2]


_BEYOND_A_CLOCK = 10**400


@pytest.mark.parametrize(
    "fields",
    [
        {"expires_in": None},
        {"expires_in": "3600.5"},
        {"expires_in": float("inf")},
        {"expires_in": _BEYOND_A_CLOCK},
        {"expires_in": str(_BEYOND_A_CLOCK)},
        {"expires_in": None, "expires_on": 1},
        {"ext_expires_in": float("inf")},
        {"refresh_in": _BEYOND_A_CLOCK},
        {"client_info": "!"},
        {"client_info": None},
        {"scope": None},
        {"id_token": f"x.{_part({'sub': 'u', 'aud': 'other', 'exp': 9999999999})}.y"},
    ],
    ids=lambda fields: "-".join(f"{k}={str(v)[:8]}" for k, v in fields.items()),
)
async def test_an_unreadable_optional_field_does_not_end_the_session(fields):
    await _check_recovery(fields)


async def test_an_unreadable_expiry_time_does_not_end_the_session(clock):
    reply = _grant("renewed", expires_on=_BEYOND_A_CLOCK)
    body = json.loads(reply.text)
    del body["expires_in"]
    provider = _Provider(_Reply(200, body))
    async with _web(provider) as web:
        assert _answer(await web.call()) == _UNAVAILABLE
        provider._token_reply = _grant("second")
        assert (await web.call()).status_code == 200


@pytest.mark.parametrize(
    "fault",
    [
        _Reply(503, "<html>busy</html>"),
        _Reply(503, {"error": "temporarily_unavailable"}),
        _Reply(500, {"error": "invalid_grant"}),
        _Reply(429, {}),
        _Reply(200, {}),
        requests.Timeout("slow"),
        _grant("unread", id_token="incomplete"),
        _grant("unread", client_info="!"),
        _grant("unread", ext_expires_in=float("inf")),
        _grant("unread", scope=None),
        _grant("unread", refresh_in=_BEYOND_A_CLOCK),
    ],
    ids=[
        "503-html",
        "503",
        "500-invalid-grant",
        "429",
        "empty",
        "timeout",
        "id-token",
        "client-info",
        "extended-lifetime",
        "scope",
        "interval",
    ],
)
async def test_an_early_renewal_that_fails_leaves_the_current_token_in_use(clock, fault):
    provider = _Provider(_grant("second", refresh_in=1800, refresh_token="rotated-1"))
    async with _web(provider) as web:
        assert (await web.call()).status_code == 200
        # Past the time to renew early, well before the token expires.
        clock.ahead += 1900
        provider._token_reply = fault
        before = await web.saved()
        assert (await web.call()).status_code == 200
        assert provider.posts == 2
        assert (await web.call("POST")).status_code == 200
        if getattr(fault, "status_code", 0) >= 429:
            assert provider.posts == 2
        assert {bearer for bearer, _ in web.sent} == {"Bearer second"}
        assert await web.saved() == before

        clock.ahead += 1800
        assert _answer(await web.call()) == _UNAVAILABLE
        assert len(web.sent) == 3

        clock.ahead += 61
        provider._token_reply = _grant("third")
        assert (await web.call()).status_code == 200
        assert provider.redeemed[-1] == "rotated-1"


async def test_one_session_s_fault_does_not_reach_another(clock):
    provider = _Provider(_Reply(429, {}, {"Retry-After": "60"}))
    other = "sid-2"
    caches = {SESSION_ID: _expired_cache(), other: _expired_cache("v", "refresh-v")}
    async with _web(provider, caches) as web:
        assert _answer(await web.call()) == _UNAVAILABLE
        provider._token_reply = _grant("second-v", user="v", refresh_token="rotated-v")
        assert (await web.call(session_id=other)).status_code == 200
        assert (await web.call(session_id=other)).status_code == 200
        assert _answer(await web.call()) == _UNAVAILABLE
        assert provider.redeemed == ["refresh", "refresh-v"]
        assert {bearer for bearer, _ in web.sent} == {"Bearer second-v"}
        assert await web.saved() == caches[SESSION_ID]
        kept = json.loads(await web.saved(other))
        assert [item["secret"] for item in kept["RefreshToken"].values()] == ["rotated-v"]
