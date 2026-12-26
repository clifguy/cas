"""A session whose SAGE token cannot be renewed is sent back to sign-in."""

import httpx
import pytest

from app.backend.auth.oidc import AuthError
from app.backend.auth.sage_client import DelegatedSageClient
from app.backend.transport import HttpSageTransport
from tests.helpers.bff_session import SESSION_ID, StubOidc, auth_app, bff_settings


class _Unrenewable(StubOidc):
    def acquire_sage_token(self, token_cache):
        raise AuthError("could not acquire a delegated SAGE token from the session")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/sage_vaults"),
        ("GET", "/sage_vaults/v/documents/00000000_a/content"),
        ("POST", "/sage_vaults/v/documents:batch"),
    ],
)
async def test_unrenewable_token_is_auth_required_before_the_body_is_read(method, path):
    app = await auth_app(with_session=True)
    app.state.sage_transport = HttpSageTransport(
        DelegatedSageClient("http://sage.test", _Unrenewable())
    )
    read = 0

    async def body():
        nonlocal read
        for _ in range(4):
            read += 1
            yield b"x" * 1024

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://bff.test",
        cookies={bff_settings().session_cookie_name: SESSION_ID},
    ) as client:
        response = await client.request(method, path, content=body() if method == "POST" else None)
    assert response.status_code == 401
    assert response.json()["code"] == "auth_required"
    assert read == 0
