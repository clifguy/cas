"""Only a refusal of the user's own sign-in is reported as a lapsed one."""

import base64
import json

import httpx
import msal
import pytest
import requests

from app.backend.auth.oidc import MsalOidcService
from app.backend.auth.sage_client import DelegatedSageClient
from app.backend.transport import HttpSageTransport
from tests.helpers.bff_session import SESSION_ID, auth_app, bff_settings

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

    def __init__(self, status, body):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)


class _Provider:
    """The identity provider: both of its endpoints do as told."""

    def __init__(self, token_reply, discovery_reply=None):
        self.posts = 0
        self._token_reply = token_reply
        self._discovery_reply = discovery_reply

    def get(self, url, **kwargs):
        return self._discovery_reply or _Reply(200, _DISCOVERED | {"metadata": []})

    def post(self, url, **kwargs):
        self.posts += 1
        if isinstance(self._token_reply, Exception):
            raise self._token_reply
        return self._token_reply

    def close(self):
        return None


def _part(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def _expired_cache():

    claims = {"oid": "u", "sub": "u", "iss": "i", "aud": "c", "exp": 9999999999}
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
                "refresh_token": "refresh",
                "client_info": _part({"uid": "u", "utid": "t"}),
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
