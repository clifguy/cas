"""OIDC sign-in and delegated downstream-token acquisition via MSAL.

Wraps a Microsoft Authentication Library confidential-client application. The
backend-for-frontend runs the interactive authorization-code flow itself,
holding the client credential server-side, then -- for each call it makes to
SAGE on the user's behalf -- acquires a SAGE-audienced token that carries the
*delegated* user identity. SAGE is never called as a service principal. The
token cache is serializable, so it round-trips through the externalized session
store and any replica can refresh the downstream token.

The flow correctness (PKCE, state, nonce) is the library's responsibility; this
module owns only the wiring and the serialized-cache round-trip.

The library's calls block on network I/O, so callers on an event loop run them
in a worker thread. Each call builds a fresh library application, because a
user's token cache binds to the application at construction and one shared
application would mix users' tokens; the applications of one service share a
single HTTP cache, so the tenant's discovery document is fetched once per
process rather than once per call.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Protocol

from app.backend.auth.config import BffAuthSettings

logger = logging.getLogger(__name__)

#: Token-endpoint errors that only a new interactive sign-in can clear: the
#: refresh token was revoked or expired, the account was disabled, or the
#: tenant now asks the user for something. Any other error is a fault of the
#: provider or of this deployment, and signing in again would not help.
_SIGN_IN_REQUIRED = ("invalid_grant", "interaction_required", "login_required", "consent_required")


@dataclass
class LoginChallenge:
    """The authorization-code challenge to hand the browser, plus the flow to persist."""

    authorization_url: str
    state: str
    flow: dict[str, Any]


@dataclass
class LoginResult:
    """The outcome of redeeming an authorization code."""

    subject: str
    claims: dict[str, Any]
    token_cache: str


@dataclass
class TokenGrant:
    """A delegated access token, plus the session's token cache when it changed.

    ``token_cache`` is the re-serialized cache when acquiring the token altered
    it (a refresh rotated the tokens it holds), and ``None`` when it did not.
    """

    access_token: str
    token_cache: str | None


class AuthError(Exception):
    """An OIDC or token operation failed (no code, token-endpoint error, ...)."""


class IdentityProviderUnavailableError(Exception):
    """The identity provider gave no answer about the user's session.

    Not an :class:`AuthError`: the session may still be good, so a caller must
    not report the sign-in as lapsed.
    """


class OidcService(Protocol):
    """The auth operations the router depends on, independent of the library."""

    def begin_login(self, redirect_uri: str) -> LoginChallenge: ...

    def complete_login(
        self, flow: dict[str, Any], auth_response: dict[str, Any]
    ) -> LoginResult: ...

    def acquire_sage_token(self, token_cache: str) -> TokenGrant: ...


def _usable_token(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value.isascii()
        and value.isprintable()
        and " " not in value
    )


def _usable_lifetime(payload: dict[str, Any]) -> bool:
    """Whether the lifetime MSAL will store can be compared with a clock later.

    MSAL stores any integer, and every later lookup in that cache converts it
    to a float.
    """
    lifetime = payload.get("expires_in", payload.get("expires_on") or 0)
    try:
        float(int(lifetime))
    except TypeError, ValueError, OverflowError:
        return False
    return True


class _RenewalHttpClient:
    """Check token replies before MSAL can discard an empty object or log a body."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return self._client.get(*args, **kwargs)

    def post(self, *args: Any, **kwargs: Any) -> Any:
        response = self._client.post(*args, **kwargs)
        try:
            payload = json.loads(response.text)
        except ValueError:
            payload = None
        # MSAL raises on a 5xx, even while the token it was renewing early is
        # still good. It throttles a 429 alike, and falls back to that token.
        status = 429 if response.status_code >= 500 else response.status_code
        if isinstance(payload, dict) and status == response.status_code:
            if response.status_code == 200:
                # Unlike expires_in, MSAL adds refresh_in directly to the current
                # second, then reads the stored timestamp as an integer string.
                interval = payload.get("refresh_in", 0)
                # MSAL replaces the cached refresh token whenever the key is
                # present. Omission keeps the existing token for the next renewal.
                if (
                    "error" not in payload
                    and type(interval) is int
                    and interval >= 0
                    and _usable_lifetime(payload)
                    and _usable_token(payload.get("access_token"))
                    and ("refresh_token" not in payload or _usable_token(payload["refresh_token"]))
                ):
                    return response
            elif (
                "access_token" not in payload
                and "refresh_token" not in payload
                and isinstance(payload.get("error"), str)
                and payload["error"]
            ):
                return response

        # MSAL remembers provider backoff only after it receives a response.
        # Keep the throttle inputs even when the body cannot be passed on.
        logger.warning("Invalid identity provider reply (HTTP %s)", response.status_code)
        return SimpleNamespace(
            status_code=status,
            headers=response.headers,
            text='{"error":"temporarily_unavailable"}',
        )

    def close(self) -> None:
        self._client.close()


class _NoNetworkClient:
    """Fail every call as an unreachable provider would."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def get(self, *args: Any, **kwargs: Any) -> Any:
        raise self._error

    def post(self, *args: Any, **kwargs: Any) -> Any:
        raise self._error

    def close(self) -> None:
        return None


class MsalOidcService:
    """MSAL-backed :class:`OidcService` for a Microsoft Entra confidential client."""

    def __init__(self, settings: BffAuthSettings, *, http_client: Any = None) -> None:
        self._settings = settings
        self._http_client = http_client
        # Shared by every application this service builds; the library keeps
        # discovery responses here, each entry expiring on its own schedule.
        self._http_cache: dict[str, Any] = {}

    def _application(self, cache: Any = None, *, renewal_client: Any = None) -> Any:
        import msal

        return msal.ConfidentialClientApplication(
            self._settings.client_id,
            authority=self._settings.authority,
            client_credential=self._settings.client_secret,
            token_cache=cache,
            http_cache=self._http_cache,
            http_client=renewal_client if renewal_client is not None else self._http_client,
        )

    def begin_login(self, redirect_uri: str) -> LoginChallenge:
        flow = self._application().initiate_auth_code_flow(
            scopes=[self._settings.sage_scope],
            redirect_uri=redirect_uri,
        )
        if "auth_uri" not in flow or "state" not in flow:
            raise AuthError("identity provider did not return an authorization URL")
        return LoginChallenge(authorization_url=flow["auth_uri"], state=flow["state"], flow=flow)

    def complete_login(self, flow: dict[str, Any], auth_response: dict[str, Any]) -> LoginResult:
        import msal

        cache = msal.SerializableTokenCache()
        result = self._application(cache=cache).acquire_token_by_auth_code_flow(flow, auth_response)
        if "error" in result or "id_token_claims" not in result:
            detail = (
                result.get("error_description") or result.get("error") or "token exchange failed"
            )
            raise AuthError(str(detail))
        claims = result["id_token_claims"]
        subject = claims.get("oid") or claims.get("sub") or ""
        return LoginResult(subject=subject, claims=claims, token_cache=cache.serialize())

    def _silent_result(self, token_cache: str, client: Any) -> tuple[Any, Any]:
        """Return the library's silent answer, with the cache it was given from."""
        import msal

        cache = msal.SerializableTokenCache()
        if token_cache:
            cache.deserialize(token_cache)
        application = self._application(cache=cache, renewal_client=client)
        accounts = application.get_accounts()
        if not accounts:
            return cache, None
        return cache, application.acquire_token_silent_with_error(
            [self._settings.sage_scope], account=accounts[0]
        )

    def acquire_sage_token(self, token_cache: str) -> TokenGrant:
        """Return a delegated SAGE token, refreshing it when it has expired.

        Raises :class:`AuthError` when only a new sign-in can produce a token,
        and :class:`IdentityProviderUnavailableError` when the provider could
        not be reached or failed for a reason that is not the user's.
        """
        from msal.exceptions import MsalError
        from requests import RequestException, Session, adapters

        # Discovery and token parsing can fail before MSAL returns a result.
        faults = (
            RequestException,
            MsalError,
            ValueError,
            KeyError,
            IndexError,
            RuntimeError,
            OverflowError,
            TypeError,
            AttributeError,
        )
        client = self._http_client
        if client is None:
            client = Session()
            # Preserve the connection retry used by MSAL's default requests session.
            client.mount("https://", adapters.HTTPAdapter(max_retries=1))
        try:
            cache, result = self._silent_result(token_cache, _RenewalHttpClient(client))
        except faults as exc:
            logger.warning("Identity provider unavailable: %s", type(exc).__name__)
            # MSAL returns to the token it was renewing early after a transport
            # error, but not after a reply it fails to store. Ask again from the
            # saved cache, which holds nothing of that reply.
            try:
                cache, result = self._silent_result(
                    token_cache, _NoNetworkClient(RequestException("renewal already failed"))
                )
            except faults:
                result = None
            if not isinstance(result, dict) or "access_token" not in result:
                raise IdentityProviderUnavailableError(
                    "the identity provider could not be reached"
                ) from exc
        finally:
            if self._http_client is None:
                client.close()
        if result is None:
            raise AuthError("could not acquire a delegated SAGE token from the session")
        if not isinstance(result, dict) or (
            "access_token" in result and not _usable_token(result["access_token"])
        ):
            raise IdentityProviderUnavailableError("invalid delegated token response")
        if "access_token" not in result:
            error = result.get("error")
            if error in _SIGN_IN_REQUIRED:
                raise AuthError("could not acquire a delegated SAGE token from the session")
            # An answer in no form the protocol defines says nothing about the user.
            reason = error if isinstance(error, str) else "an answer without an error code"
            logger.warning("Identity provider refused a token refresh: %s", reason)
            raise IdentityProviderUnavailableError(f"the identity provider answered {reason}")
        changed = cache.serialize() if cache.has_state_changed else None
        return TokenGrant(access_token=result["access_token"], token_cache=changed)
