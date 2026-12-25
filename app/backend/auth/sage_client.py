"""HTTP client that calls SAGE on behalf of the signed-in user.

Every request carries the delegated, SAGE-audienced bearer token acquired from
the user's session, so the user's identity reaches SAGE on every call and SAGE
is never called as a service principal. This is the transport a standalone
backend-for-frontend uses to reach SAGE over HTTP; the in-process deployment
keeps its direct service calls.

Acquiring the token may refresh it, which rotates the tokens in the session's
cache; the client then writes the new cache back to the session store so the
next request, on any replica, starts from the current refresh token.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.backend.auth.oidc import OidcService
from app.backend.auth.session_store import Session, SessionStore

#: Explicit, generous request budget for the SAGE HTTP hop, replacing httpx's
#: 5 s default read timeout. SAGE can answer a read slower than 5 s when a
#: replica is warming from scale-to-zero, an abstract model is loading cold, or
#: a vector query runs long; the 5 s default cut those slow-but-successful
#: responses off and surfaced them as transport failures. The read/write budget
#: sits above that tail; connect and pool stay tight because a stalled
#: connection or an exhausted pool is a fast-fail condition, not a slow answer.
_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0)

#: How long an event stream from SAGE may be silent. SAGE sends a line every
#: 15 seconds while it works, so a longer silence means trouble on the way. A
#: gateway in front of SAGE may drop a connection idle for four minutes. This sits
#: above that limit: the gateway, not this client, is what cuts a silence short.
EVENT_STREAM_READ_SECONDS = 300.0


class DelegatedSageClient:
    """Reach SAGE over HTTP, attaching the session's delegated bearer token."""

    def __init__(
        self,
        base_url: str,
        oidc: OidcService,
        *,
        store: SessionStore | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._oidc = oidc
        self._store = store
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url, timeout=_DEFAULT_TIMEOUT
        )

    async def _bearer(self, session: Session) -> str:
        """Acquire the session's delegated token, persisting a changed cache.

        The identity-provider call blocks, so it runs in a worker thread.
        """
        grant = await asyncio.to_thread(self._oidc.acquire_sage_token, session.token_cache)
        if grant.token_cache is not None and self._store is not None:
            await self._store.update_token_cache(session.session_id, grant.token_cache)
            session.token_cache = grant.token_cache
        return grant.access_token

    async def request(
        self, method: str, path: str, session: Session, **kwargs: Any
    ) -> httpx.Response:
        """Issue a request, deriving the bearer from the session's delegated token.

        Acquiring the token first means a session that cannot mint a delegated
        token raises before any request is sent -- the client never falls back
        to an anonymous or service-principal call.
        """
        token = await self._bearer(session)
        headers = dict(kwargs.pop("headers", None) or {})
        headers["Authorization"] = f"Bearer {token}"
        return await self._client.request(method, path, headers=headers, **kwargs)

    async def stream(
        self,
        method: str,
        path: str,
        session: Session,
        *,
        read_timeout: float | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Issue a request whose body is left unread, for chunked relaying.

        Same bearer-first discipline as ``request`` -- a session that cannot
        mint a delegated token raises before anything is sent. The returned
        response holds a live stream; the caller must ``aclose()`` it after
        consuming the body. ``read_timeout`` replaces the client's read budget
        for this one call.
        """
        token = await self._bearer(session)
        headers = dict(kwargs.pop("headers", None) or {})
        headers["Authorization"] = f"Bearer {token}"
        if read_timeout is not None:
            budget = self._client.timeout.as_dict() | {"read": read_timeout}
            kwargs["timeout"] = httpx.Timeout(**budget)
        request = self._client.build_request(method, path, headers=headers, **kwargs)
        return await self._client.send(request, stream=True)

    async def get(self, path: str, session: Session, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", path, session, **kwargs)

    async def post(self, path: str, session: Session, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", path, session, **kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()
