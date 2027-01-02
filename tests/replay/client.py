"""Send one recorded request and read one answer. Anything not understood raises."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import httpx

from tests.replay.comparison import RULES, Answer, UnreadableAnswer
from tests.replay.server import Server

_TOOL_KEYS: Final = frozenset({"mount", "tool", "arguments"})
_HTTP_KEYS: Final = frozenset(
    {"method", "path", "query", "json", "headers", "files", "form", "content"}
)
#: Sent after a silence, so whether it comes depends only on how long the work took.
_KEEPALIVE: Final = ": keepalive"
_MOUNTS: Final = ("/mcp", "/mcp_maint")


def request_faults(request: Mapping[str, Any]) -> list[str]:
    """What is wrong with a recorded request, so that no part of it is ignored."""
    keys = set(request)
    if "tool" in keys:
        faults = [f"missing {k}" for k in sorted(_TOOL_KEYS - keys)]
        if request.get("mount") not in _MOUNTS:
            faults.append(f"mount is not one of {', '.join(_MOUNTS)}")
        return faults + [f"unknown key {k}" for k in sorted(keys - _TOOL_KEYS)]
    faults = [f"missing {k}" for k in ("method", "path") if k not in keys]
    faults += [f"unknown key {k}" for k in sorted(keys - _HTTP_KEYS)]
    if len(keys & {"json", "files", "content"}) > 1:
        faults.append("more than one of json, files and content")
    if "form" in keys and "files" not in keys:
        faults.append("form without files")
    return faults


def send(server: Server, request: Mapping[str, Any]) -> Answer:
    """Send ``request`` to ``server``. Every request of the check goes through here.

    A REST or web-app request has ``method`` and ``path``, and may have ``query``,
    ``headers``, and one of ``json``, ``files`` (paths sent as multipart, with
    ``form``) or ``content`` (the path of a file sent as it is). A tool call has
    ``mount``, ``tool`` and ``arguments``.
    """
    if faults := request_faults(request):
        raise ValueError(f"cannot send this request: {'; '.join(faults)}")
    if "tool" in request:
        call = {"name": request["tool"], "arguments": request["arguments"]}
        response = server.http.post(
            request["mount"],
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Accept": "application/json, text/event-stream"},
        )
        return read_tool_result(response)
    body: dict[str, Any] = {}
    if "json" in request:
        body["json"] = request["json"]
    if "content" in request:
        body["content"] = Path(request["content"]).read_bytes()
    if "files" in request:
        paths = [Path(p) for p in request["files"]]
        body["files"] = [("files", (p.name, p.read_bytes(), "text/markdown")) for p in paths]
        body["data"] = request.get("form", {})
    response = server.http.request(
        request["method"],
        request["path"],
        params=request.get("query"),
        headers=request.get("headers"),
        **body,
    )
    return read_response(response)


def read_headers(response: httpx.Response) -> dict[str, str]:
    """The headers that are compared. The content type is part of the body instead."""
    unread = RULES.ignored_headers | {"content-type"}
    return {name: value for name, value in response.headers.items() if name not in unread}


def read_tool_result(response: httpx.Response) -> Answer:
    """Read a tool's answer. A part this check does not compare raises."""
    kind = response.headers.get("content-type")
    if response.status_code != 200 or kind != "application/json":
        raise UnreadableAnswer(f"the tool call gave HTTP {response.status_code}, {kind}")
    envelope = response.json()
    if set(envelope) != {"jsonrpc", "id", "result"}:
        raise UnreadableAnswer(f"the tool call gave no result: {sorted(envelope)}")
    result = envelope["result"]
    if set(result) != {"content", "isError"}:
        raise UnreadableAnswer(f"a part of the tool result is not compared: {sorted(result)}")
    items = result["content"]
    if len(items) != 1 or set(items[0]) != {"type", "text"} or items[0]["type"] != "text":
        raise UnreadableAnswer("the tool result is not one text")
    try:
        body = json.loads(items[0]["text"])
    except ValueError:
        body = {"text": items[0]["text"]}
    return Answer("error" if result["isError"] else "ok", body, read_headers(response))


def read_response(response: httpx.Response) -> Answer:
    """Read a REST or web-app answer, with its content type unless it is plain JSON."""
    headers = read_headers(response)
    kind = response.headers.get("content-type", "")
    if kind == "application/json":
        return Answer(response.status_code, response.json(), headers)
    if kind.startswith("text/event-stream"):
        events: list[Any] = []
        ended = True
        *lines, rest = response.text.replace("\r\n", "\n").split("\n")
        for line in lines:
            if not line:
                ended = True
                continue
            if line != _KEEPALIVE and not line.startswith("data: "):
                raise UnreadableAnswer(f"an event-stream line is not compared: {line[:80]!r}")
            if not ended:
                raise UnreadableAnswer("no blank line between two events of the stream")
            if line != _KEEPALIVE:
                events.append(json.loads(line.removeprefix("data: ")))
            ended = False
        if rest or not ended:
            raise UnreadableAnswer("the event stream stops in the middle of an event")
        return Answer(response.status_code, {"content_type": kind, "events": events}, headers)
    if kind.startswith("text/"):
        return Answer(response.status_code, {"content_type": kind, "text": response.text}, headers)
    content = response.content
    return Answer(
        response.status_code,
        {
            "content_type": kind,
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        },
        headers,
    )
