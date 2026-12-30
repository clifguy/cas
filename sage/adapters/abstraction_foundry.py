"""Hosted AbstractionProvider for Claude served through Microsoft Foundry.

The request, the evidence framing and the input reduction are the ones the
Anthropic-API provider uses; what differs is everything about reaching the
model. Requests go to a Foundry resource in the deployment's own Azure
subscription and are authorized by a Microsoft Entra token, so the stack holds
no provider key and usage is billed with the rest of the deployment
(CAS-ADR-042).

Two consequences of that route are handled here. Foundry serves no model
registry, so the input ceiling is configured instead of discovered. And a
Foundry deployment admits a fixed number of requests and tokens per minute,
which a bulk ingest can exceed, so a throttled request waits for the allowance
to refill, within a bound, before it is reported as a failure.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, override

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic, RateLimitError

from sage.adapters.abstraction_anthropic import AnthropicAbstractionProvider
from sage.adapters.interfaces import AbstractionThrottledError

logger = logging.getLogger(__name__)

# OAuth scope of a Foundry inference token.
FOUNDRY_SCOPE = "https://ai.azure.com/.default"

# Total time one request may spend waiting out throttling. Allowances refill by
# the minute, so this spans two refills; past that the queue is better served
# by recording a recoverable failure than by holding its place.
_MAX_THROTTLE_WAIT_SECONDS = 120.0

# Waits used when the service names none: doubling from the first, up to the
# longest, each stretched by up to a quarter so that callers throttled together
# do not return together.
_FIRST_THROTTLE_DELAY_SECONDS = 2.0
_LONGEST_THROTTLE_DELAY_SECONDS = 30.0

# Floor under a wait the service asks for, so that a zero or a date already
# past cannot turn the loop into a burst.
_SHORTEST_THROTTLE_DELAY_SECONDS = 1.0


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _requested_delay(client: AsyncAnthropic, exc: RateLimitError) -> float | None:
    """The wait the service asked for, in seconds, or None when it named none."""
    delay = client._parse_retry_after_header(exc.response.headers)
    return None if delay is None else max(delay, _SHORTEST_THROTTLE_DELAY_SECONDS)


class FoundryAbstractionProvider(AnthropicAbstractionProvider):
    """Abstraction provider backed by a Claude deployment in Microsoft Foundry.

    Args:
        model_id: Name of the Foundry deployment, which this stack keeps equal
            to the Claude model identifier it serves.
        resource: Name of the Foundry resource. The endpoint is derived from
            it, so a token is only ever sent to the Foundry service.
        max_input_tokens: Largest input one request may carry.
        token_provider: Returns a current Entra access token for
            ``FOUNDRY_SCOPE``; called for every request.
    """

    def __init__(
        self,
        model_id: str,
        *,
        resource: str,
        max_input_tokens: int,
        token_provider: Callable[[], Awaitable[str]],
    ) -> None:
        super().__init__(model_id)
        self._resource = resource
        self._token_provider = token_provider
        self._input_limit = max_input_tokens
        self._input_limit_resolved = True

    @override
    def _ensure_client(self) -> AsyncAnthropic:
        if self._client is None:
            from anthropic import AsyncAnthropicFoundry

            # The token takes precedence over any key the environment holds, so
            # a request is never authorized by one.
            self._client = AsyncAnthropicFoundry(
                resource=self._resource,
                azure_ad_token_provider=self._token_provider,
                max_retries=0,
            )
        return self._client

    @override
    async def _send[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """Send one request, waiting out throttling within a fixed bound.

        Raises:
            AbstractionThrottledError: If the service was still throttling when
                the next wait would have passed the bound.
        """
        from anthropic import RateLimitError

        waited = 0.0
        fallback = _FIRST_THROTTLE_DELAY_SECONDS
        while True:
            try:
                return await call()
            except RateLimitError as exc:
                delay = _requested_delay(self._ensure_client(), exc)
                if delay is None:
                    delay = fallback * random.uniform(1.0, 1.25)  # noqa: S311 - spreading load
                    fallback = min(fallback * 2, _LONGEST_THROTTLE_DELAY_SECONDS)
                if waited + delay > _MAX_THROTTLE_WAIT_SECONDS:
                    raise AbstractionThrottledError(self._model_id, waited) from exc
                logger.info(
                    "Foundry deployment %s is throttling; retrying in %.1f s", self._model_id, delay
                )
                await _pause(delay)
                waited += delay
