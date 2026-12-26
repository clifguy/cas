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


class _Reply:
    headers: dict = {}

    def __init__(self, status, body):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class _Provider:
    """The identity provider: both of its endpoints do as told."""

    def __init__(self, token_reply, discovery_reply=None):
        self._token_reply = token_reply
        self._discovery_reply = discovery_reply

    def get(self, url, **kwargs):
        return self._discovery_reply or _Reply(
            200,
            {
                "tenant_discovery_endpoint": f"{AUTHORITY}/v2.0/.well-known/openid-configuration",
                "issuer": f"{AUTHORITY}/v2.0",
                "authorization_endpoint": f"{AUTHORITY}/oauth2/v2.0/authorize",
                "token_endpoint": f"{AUTHORITY}/oauth2/v2.0/token",
                "metadata": [],
            },
        )

    def post(self, url, **kwargs):
        if isinstance(self._token_reply, Exception):
            raise self._token_reply
        return self._token_reply

    def close(self):
        return None


def _expired_cache():
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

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
                "client_info": part({"uid": "u", "utid": "t"}),
                "id_token": f"x.{part(claims)}.y",
            },
        }
    )
    return cache.serialize()


@pytest.mark.parametrize(
    ("provider", "answer"),
    [
        (
            _Provider(_Reply(400, {"error": "invalid_grant", "suberror": "bad_token"})),
            401,
            "auth_required",
        ),
        (_Provider(_Reply(400, {"error": "interaction_required"})), _LAPSED),
        (_Provider(requests.ConnectionError("no route")), _UNAVAILABLE),
        (_Provider(requests.Timeout("slow")), _UNAVAILABLE),
        (
            _Provider(_Reply(503, {"error": "temporarily_unavailable"})),
            503,
            "identity_provider_unavailable",
        ),
        (
            _Provider(_Reply(429, {"error": "temporarily_unavailable"})),
            503,
            "identity_provider_unavailable",
        ),
        (_Provider(_Reply(429, "<html>busy</html>")), _UNAVAILABLE),
        (_Provider(_Reply(401, {"error": "invalid_client"})), _UNAVAILABLE),
        (_Provider(None, _Reply(304, "")), _UNAVAILABLE),
    ],
    ids=[
        "revoked",
        "interaction",
        "connect",
        "timeout",
        "5xx",
        "429",
        "429-html",
        "secret",
        "discovery",
    ],
)
async def test_a_failed_renewal_is_classified_by_whose_fault_it_is(provider, answer):
    app = await auth_app(with_session=True)
    session = await app.state.bff_auth.store.get_session(SESSION_ID)
    session.token_cache = _expired_cache()
    await app.state.bff_auth.store.create_session(session)
    sent = []
    sage = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)),
        base_url="http://sage.test",
    )
    oidc = MsalOidcService(bff_settings(), http_client=provider)
    app.state.sage_transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", oidc, client=sage)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://bff.test",
        cookies={bff_settings().session_cookie_name: SESSION_ID},
    ) as client:
        response = await client.get("/sage_vaults")
    assert sent == []
    assert (response.status_code, response.json()["code"]) == answer
