"""Tests for the Foundry-hosted abstraction provider and its binding.

The SDK's own Foundry client runs here against a stand-in transport, so the
assertions read the HTTP requests that would leave the process -- destination,
authorization and body -- rather than the arguments of a mocked client. No
network and no credential is involved.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx
import pytest

from sage.adapters import abstraction_foundry as foundry
from sage.adapters.abstraction_foundry import FoundryAbstractionProvider
from sage.adapters.abstraction_prompt import wrap_source_document
from sage.adapters.interfaces import (
    AbstractionInputTooLargeError,
    AbstractionThrottledError,
    BoundedEvidenceText,
    NonRetryableAbstractionError,
)
from sage.adapters.stubs import StubAbstractionProvider
from sage.config import SageCoreConfig, StackAbstractionConfig
from sage.mcp_init import _cloud_abstraction_binding, build_stack_abstraction_provider

MODEL = "claude-haiku-5-5"
_ANSWER = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": MODEL,
    "content": [{"type": "text", "text": "An abstract."}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 5, "output_tokens": 3},
}


class _Service:
    """Answers each request from a script, then normally, and keeps them all."""

    def __init__(self, *script: httpx.Response, tokens: int = 10) -> None:
        self.script = list(script)
        self.tokens = tokens
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.script:
            return self.script.pop(0)
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": self.tokens})
        return httpx.Response(200, json=_ANSWER)


def _throttled(**headers: str) -> httpx.Response:
    body = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    return httpx.Response(429, json=body, headers=headers)


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits the provider asked for, none of them slept."""
    taken: list[float] = []

    async def pause(seconds: float) -> None:
        taken.append(seconds)

    monkeypatch.setattr(foundry, "_pause", pause)
    return taken


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FoundryAbstractionProvider]:
    def make(service: _Service, *, limit: int = 40_000) -> FoundryAbstractionProvider:
        real = anthropic.AsyncAnthropicFoundry

        def client(**kwargs: Any) -> anthropic.AsyncAnthropicFoundry:
            transport = httpx.MockTransport(service)
            return real(http_client=httpx.AsyncClient(transport=transport), **kwargs)

        monkeypatch.setattr(anthropic, "AsyncAnthropicFoundry", client)
        issued = iter(f"token-{n}" for n in range(1, 100))

        async def token() -> str:
            return next(issued)

        return FoundryAbstractionProvider(
            MODEL, resource="tenant-ai", max_input_tokens=limit, token_provider=token
        )

    return make


@pytest.mark.asyncio
async def test_request_goes_to_the_resource_with_a_fresh_identity_token(
    build, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keys in the environment are never sent, and each request asks for its
    own token, so one that expires mid-run is replaced."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-first-party")
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "sk-foundry")
    service = _Service()
    provider = build(service)

    assert await provider.generate_abstract("Some text.", 200, "adr") == "An abstract."
    await provider.generate_abstract("Some text.", 200, "adr")

    first, second = service.requests
    assert first.url == "https://tenant-ai.services.ai.azure.com/anthropic/v1/messages"
    assert first.headers["authorization"] == "Bearer token-1"
    assert second.headers["authorization"] == "Bearer token-2"
    assert "x-api-key" not in first.headers and "api-key" not in first.headers


@pytest.mark.asyncio
async def test_request_body_matches_the_other_hosted_provider(build) -> None:
    service = _Service()

    await build(service).generate_abstract("Some text.", 200, "adr")

    body = json.loads(service.requests[0].content)
    assert set(body) == {"model", "max_tokens", "thinking", "system", "messages"}
    assert body["model"] == MODEL
    assert body["max_tokens"] == 200
    assert body["thinking"] == {"type": "disabled"}
    assert body["messages"] == [{"role": "user", "content": wrap_source_document("Some text.")}]


@pytest.mark.asyncio
async def test_configured_ceiling_is_enforced_without_a_registry_lookup(build) -> None:
    """Text over the ceiling is counted and shortened; evidence that may not be
    shortened is refused before anything is generated."""
    service = _Service(tokens=1_000_000)
    provider = build(service, limit=20_000)

    with pytest.raises(AbstractionInputTooLargeError):
        await provider.generate_abstract(BoundedEvidenceText("x" * 60_000), 200, "adr")
    assert service.requests
    assert all(r.url.path.endswith("/count_tokens") for r in service.requests)

    service.requests.clear()
    await provider.generate_abstract("x" * 60_000, 200, "adr")
    sent = json.loads(service.requests[-1].content)["messages"][0]["content"]
    assert len(sent) < 20_000
    assert not any("/models" in r.url.path for r in service.requests)


@pytest.mark.asyncio
async def test_throttling_waits_as_long_as_the_service_asks(build, pauses: list[float]) -> None:
    service = _Service(_throttled(**{"retry-after": "17"}), _throttled(**{"retry-after": "0"}))

    assert await build(service).generate_abstract("Some text.", 200, None) == "An abstract."

    assert pauses == [17.0, 1.0]
    assert len(service.requests) == 3


@pytest.mark.asyncio
async def test_throttling_without_a_stated_wait_backs_off(build, pauses: list[float]) -> None:
    service = _Service(_throttled(), _throttled(), _throttled())

    await build(service).generate_abstract("Some text.", 200, None)

    for pause, base in zip(pauses, (2, 4, 8), strict=True):
        assert base <= pause <= base * 1.25


@pytest.mark.asyncio
async def test_counting_requests_wait_out_throttling_too(build, pauses: list[float]) -> None:
    service = _Service(_throttled(**{"retry-after": "3"}), tokens=100)

    await build(service, limit=20_000).generate_abstract("x" * 60_000, 200, None)

    assert service.requests[0].url.path.endswith("/count_tokens")
    assert pauses == [3.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"retry-after": "50"}, {"retry-after": "3600"}])
async def test_exhausted_throttling_is_a_named_retryable_failure(
    build, pauses: list[float], headers: dict[str, str]
) -> None:
    service = _Service(*(_throttled(**headers) for _ in range(500)))

    with pytest.raises(AbstractionThrottledError, match="throttling") as caught:
        await build(service).generate_abstract("Some text.", 200, None)

    assert not isinstance(caught.value, NonRetryableAbstractionError)
    assert sum(pauses) <= foundry._MAX_THROTTLE_WAIT_SECONDS
    assert len(service.requests) == len(pauses) + 1


@pytest.mark.asyncio
async def test_other_failures_are_not_waited_out(build, pauses: list[float]) -> None:
    """A refused sign-in is the caller's at once, not after two minutes."""
    denied = httpx.Response(403, json={"error": {"message": "no role"}})
    service = _Service(denied)

    with pytest.raises(anthropic.PermissionDeniedError):
        await build(service).generate_abstract("Some text.", 200, None)

    assert pauses == []
    assert len(service.requests) == 1


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------

_COMPLETE = {
    "provider": "foundry",
    "model": MODEL,
    "foundry_resource": "tenant-ai",
    "max_input_tokens": 40_000,
}


def _cloud(**fields: Any) -> SageCoreConfig:
    return SageCoreConfig(profile="cloud", abstraction=StackAbstractionConfig(**fields))


@pytest.fixture
def no_key_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAGE_TEST_STUB_PROVIDERS", raising=False)

    def refuse(*args: object, **kwargs: object) -> str:
        raise AssertionError("the Foundry binding must not read Key Vault")

    monkeypatch.setattr("sage.secrets.key_vault.fetch_secret", refuse)
    monkeypatch.setattr("sage.secrets.key_vault.resolve_vault_uri", refuse)


@pytest.mark.asyncio
async def test_cloud_binding_uses_the_managed_identity(
    no_key_vault: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    scopes: list[str] = []

    class _Credential:
        async def get_token(self, scope: str) -> Any:
            scopes.append(scope)
            return type("Token", (), {"token": "identity-token"})()

    monkeypatch.setattr(
        "sage.storage.postgres.managed_identity.get_postgres_credential", _Credential
    )

    provider = _cloud_abstraction_binding(_cloud(**_COMPLETE))

    assert isinstance(provider, FoundryAbstractionProvider)
    assert await provider._token_provider() == "identity-token"
    assert scopes == ["https://ai.azure.com/.default"]
    assert await provider._resolve_input_limit() == 40_000


@pytest.mark.parametrize("field", ["model", "foundry_resource", "max_input_tokens"])
def test_cloud_binding_refuses_an_incomplete_configuration(no_key_vault: None, field: str) -> None:
    with pytest.raises(ValueError, match=field):
        _cloud_abstraction_binding(_cloud(**{**_COMPLETE, field: None}))


@pytest.mark.parametrize("field", ["foundry_resource", "max_input_tokens"])
@pytest.mark.parametrize("provider", ["anthropic", "stub"])
def test_foundry_fields_are_refused_for_other_providers(
    no_key_vault: None, field: str, provider: str
) -> None:
    cfg = _cloud(provider=provider, model=MODEL, **{field: _COMPLETE[field]})

    with pytest.raises(ValueError, match=field):
        _cloud_abstraction_binding(cfg)
    with pytest.raises(ValueError, match=field):
        build_stack_abstraction_provider(cfg)


def test_local_profile_refuses_foundry(no_key_vault: None) -> None:
    with pytest.raises(ValueError, match="cloud profile only"):
        build_stack_abstraction_provider(_cloud(**_COMPLETE))


def test_stub_override_stays_topmost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAGE_TEST_STUB_PROVIDERS", "1")

    assert isinstance(_cloud_abstraction_binding(_cloud(**_COMPLETE)), StubAbstractionProvider)


@pytest.mark.parametrize("name", ["", "a", "evil.example/x", "a.b", "-lead", "trail-"])
def test_resource_must_be_a_bare_name(name: str) -> None:
    """The name becomes a host label, so nothing that could redirect it passes."""
    with pytest.raises(ValueError, match="foundry_resource"):
        StackAbstractionConfig(foundry_resource=name)
