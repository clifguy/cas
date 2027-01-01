"""The record of who called each operation.

Every authenticated operation call writes one JSON line to standard output
when it ends, in the same shape on the REST routes and the MCP tools. It names
the published operation, the caller, client and asserted agent as
:mod:`sage.request_identity` derives them, and whether the call succeeded, so
an operator can find everyone who depends on an operation before changing it.

A record carries nothing the call was about: no argument, body, path, document
or vault id, token, display name or email address. A call without an
authenticated caller is not recorded, so a local server writes none.

Encoding each record as JSON keeps it to one line whatever its values hold, and
keeps a caller-controlled value from adding or replacing a field.
"""

from __future__ import annotations

import json
import logging
from typing import Literal

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sage.api.errors import route_operation_name
from sage.request_identity import (
    RecordedCall,
    current_actor,
    current_client,
    recorded_agent,
    recorded_call,
)

#: The logger the records are written to. The server's logging configuration
#: gives it a handler of its own, so each line is the record alone.
OPERATION_LOGGER = "sage.calls"

#: Recorded in place of a tool name that no surface registers: the name is the
#: caller's own text and could carry anything.
UNKNOWN_TOOL = "unknown_tool"

_logger = logging.getLogger(OPERATION_LOGGER)


def record_operation(
    call: RecordedCall, operation: str, surface: Literal["rest", "mcp"], *, ok: bool
) -> None:
    """Write the record of one finished call, if its caller authenticated."""
    caller = current_actor()
    if caller is None:
        return
    record = {
        "event": "operation_call",
        "operation": operation,
        "surface": surface,
        "caller": caller,
    }
    client = current_client()
    if client is not None:
        record["client"] = client
    agent = recorded_agent(call)
    if agent is not None:
        record["agent"] = agent.name
        record["agent_source"] = agent.source
        record["agent_trust"] = agent.trust
    record["outcome"] = "ok" if ok else "error"
    _logger.info(json.dumps(record, separators=(",", ":")))


class OperationLogMiddleware:
    """Record each REST operation when its response ends.

    A pure-ASGI middleware that runs inside authentication, where the caller's
    identity is bound. Waiting for the end of the response covers a streamed
    one, whose explicit agent is named only once the stream is running. A
    request that matched no operation is not recorded; neither is one to an MCP
    mount, whose calls the MCP server records itself. A status of 400 or above
    is an error, and so is a response that stops before its last byte, whether
    the operation raised or the client went away.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        status = 0
        complete = False

        async def observed_send(message: Message) -> None:
            nonlocal status, complete
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                complete = not message.get("more_body", False)

        with recorded_call() as call:
            try:
                await self.app(scope, receive, observed_send)
            finally:
                operation = route_operation_name(scope)
                if operation is not None:
                    record_operation(call, operation, "rest", ok=complete and status < 400)
