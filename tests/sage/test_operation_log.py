"""Every authenticated operation call leaves one record of who made it.

An operator preparing a breaking change has to find the callers it affects, so
the server writes one JSON line per operation call to standard output, in one
shape on the REST routes and the MCP tools. The line names the published
operation, the principal's stable key, the client, the asserted agent and the
outcome, and carries nothing the call was about.

Anti-coincidental-pass discipline:

* Records are read from the standard output of the logging configuration the
  server runs with, not from a log-capture handler, so a record that is built
  but never reaches the console fails.
* The operation under comparison is one whose route handler has another name
  than its published id, so a record of the handler name fails.
* Principal, token subject, display name, client name and raw client id never
  share a string, so a field wired to the wrong source fails.
* The header agent and the ``agent`` argument name different agents.
* Every outcome test asserts the exact list of records, so a missing line, a
  second line and a line from the transport route all fail.
* One principal's client id is itself a forged record, so a line assembled
  without encoding fails.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import logging.config
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute

from sage._tool_naming import SERVER_ASSIGNMENT
from sage.api.errors import route_operation_name
from sage.app import create_app
from sage.auth import AuthenticatedPrincipal
from sage.config import SageCoreConfig, StackAuthConfig, StackTransferConfig, VaultConfig
from sage.mcp_server import _LoggingFastMCP
from sage.models.enums import EdgeType
from sage.models.schemas import StagingEdge
from sage.operation_log import UNKNOWN_TOOL, OperationLogMiddleware
from sage.request_identity import (
    IDENTITY_VARS,
    asserted_agent,
    recorded_call,
    request_principal,
)
from sage.services.documents import DocumentsService
from tests.helpers.write_attribution import (
    VAULT,
    client,
    install_stub,
    mcp_call,
    mcp_running,
    running_app,
    seed,
)

_TID = "tid-1"
_ALICE = f"{_TID}:oid-a"
_ALICE_NAME = "alice@example.org"
_BOB = f"{_TID}:oid-b"
_CLAUDE_UA = "claude-code/2.1.271 (claude-desktop)"
_CODEX_UA = "codex/1.0"
_BROWSER_UA = "Mozilla/5.0 (Macintosh)"
_NO_DOCUMENT = "deadbeef_nonexistent"

_FORGED = (
    'x","outcome":"forged"}\n{"event":"operation_call","operation":"search","caller":"app:forged"}'
)


def _delegated(oid: str, azp: str, **claims: str) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        subject=f"sub-{oid}",
        scopes=frozenset({"Sage.Access"}),
        claims={
            "scp": "Sage.Access",
            "tid": _TID,
            "oid": oid,
            "sub": f"sub-{oid}",
            "azp": azp,
            **claims,
        },
    )


def _application(client_id: str) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        subject="sub-s",
        roles=frozenset({"Sage.Access"}),
        claims={"roles": ["Sage.Access"], "azp": client_id, "oid": "oid-s", "sub": "sub-s"},
    )


_PRINCIPALS = {
    "alice-tok": _delegated("oid-a", "mcp-cid", preferred_username=_ALICE_NAME, name="Alice A"),
    "bob-tok": _delegated("oid-b", "bff-cid"),
    "svc-tok": _application("ci-cid"),
    "forger-tok": _application(_FORGED),
}
_ENABLED = SageCoreConfig(
    auth=StackAuthConfig(
        enabled=True,
        tenant_id="tid",
        audience="api://sage",
        client_names={"mcp-cid": "mcp-connector", "bff-cid": "cas-app", "ci-cid": "ci"},
    )
)


def _record(
    operation: str,
    surface: str,
    *,
    caller: str = _ALICE,
    client_: str = "mcp-connector",
    agent: tuple[str, str] | None = ("claude-code", "header"),
    outcome: str = "ok",
) -> dict[str, str]:
    named = (
        {}
        if agent is None
        else {"agent": agent[0], "agent_source": agent[1], "agent_trust": "asserted"}
    )
    return {
        "event": "operation_call",
        "operation": operation,
        "surface": surface,
        "caller": caller,
        "client": client_,
        **named,
        "outcome": outcome,
    }


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def stdout_records() -> Iterator[Callable[[], list[dict]]]:
    """Run under the server's own logging configuration and read its standard output.

    The reader returns the records written since the last read. Every line must
    parse, so a split or decorated line fails the test that reads it, and no
    record may reach standard error as well.
    """
    from sage.__main__ import UVICORN_LOG_CONFIG

    loggers = [logging.getLogger(name) for name in UVICORN_LOG_CONFIG["loggers"]]
    saved = [(lg, lg.handlers[:], lg.level, lg.propagate, lg.filters[:]) for lg in loggers]
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        logging.config.dictConfig(UVICORN_LOG_CONFIG)

    def read() -> list[dict]:
        written = out.getvalue()
        out.seek(0)
        out.truncate()
        assert '"event":"operation_call","operation":"' not in err.getvalue()
        return [json.loads(line) for line in written.splitlines()]

    try:
        yield read
    finally:
        for lg, handlers, level, propagate, filters in saved:
            lg.handlers[:], lg.propagate, lg.filters[:] = handlers, propagate, filters
            lg.setLevel(level)


@asynccontextmanager
async def _mcp_serving(app) -> AsyncIterator[None]:
    """Run the MCP session managers in a task that both enters and exits them."""
    ready, stop = asyncio.Event(), asyncio.Event()

    async def serve() -> None:
        async with mcp_running(app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(serve())
    try:
        async with asyncio.timeout(10):
            await ready.wait()
        yield
    finally:
        stop.set()
        await task


@pytest.fixture
async def auth_app(minimal_vault_config_dict, monkeypatch) -> AsyncIterator[object]:
    install_stub(monkeypatch, _PRINCIPALS)
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    async with running_app(config, _ENABLED) as app, _mcp_serving(app):
        yield app


@pytest.fixture
async def noauth_app(minimal_vault_config_dict) -> AsyncIterator[object]:
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    async with running_app(config, None) as app, _mcp_serving(app):
        yield app


async def _rest(app, token, method: str, path: str, *, ua: str | None = _CLAUDE_UA, **kwargs):
    async with client(app, token, ua) as c:
        return await c.request(method, path, **kwargs)


async def _search_rest(app, token, query: str = "anything", ua: str | None = _CLAUDE_UA):
    return await _rest(
        app, token, "POST", f"/sage_vaults/{VAULT}/discover", ua=ua, json={"query": query}
    )


async def _search_mcp(app, token, query: str = "anything", ua: str | None = _CLAUDE_UA) -> dict:
    return await mcp_call(app, token, "search", {"vault_id": VAULT, "query": query}, user_agent=ua)


async def _ingest_rest(app, token, source: str, **extra) -> dict:
    resp = await _rest(
        app,
        token,
        "POST",
        f"/sage_vaults/{VAULT}/documents",
        json={"source": source, "source_type": "markdown", **extra},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["document"]


# --------------------------------------------------------------------------
# One shape on both surfaces
# --------------------------------------------------------------------------


async def test_one_operation_is_recorded_alike_on_both_surfaces(auth_app, stdout_records) -> None:
    assert (await _search_rest(auth_app, "alice-tok")).status_code == 200
    assert stdout_records() == [_record("search", "rest")]
    assert "error" not in await _search_mcp(auth_app, "alice-tok")
    assert stdout_records() == [_record("search", "mcp")]


def test_every_route_is_recorded_under_its_published_id() -> None:
    app = create_app()
    named = {
        (route.path_format, method.lower()): route_operation_name(
            {"app": app, "route": route, "method": method}
        )
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert app.openapi_schema is None, "naming an operation must not build the document"
    published = {
        (path, method): operation["operationId"]
        for path, item in app.openapi()["paths"].items()
        for method, operation in item.items()
    }
    assert {key: named[key] for key in published} == published
    assert set(SERVER_ASSIGNMENT) <= set(named.values())


async def test_an_application_is_recorded_by_its_client_id(auth_app, stdout_records) -> None:
    await _search_rest(auth_app, "svc-tok", ua=None)
    await _search_mcp(auth_app, "svc-tok", ua=_BROWSER_UA)
    assert stdout_records() == [
        _record("search", surface, caller="app:ci-cid", client_="ci", agent=None)
        for surface in ("rest", "mcp")
    ]


# --------------------------------------------------------------------------
# Outcomes
# --------------------------------------------------------------------------


async def test_a_refused_call_is_recorded_once_as_an_error(auth_app, stdout_records) -> None:
    path = f"/sage_vaults/{VAULT}/documents/{_NO_DOCUMENT}"
    assert (await _rest(auth_app, "alice-tok", "GET", path)).status_code == 404
    assert stdout_records() == [_record("get_document", "rest", outcome="error")]
    result = await mcp_call(
        auth_app,
        "alice-tok",
        "get_document",
        {"vault_id": VAULT, "document_id": _NO_DOCUMENT},
        user_agent=_CLAUDE_UA,
    )
    assert "error" in result
    assert stdout_records() == [_record("get_document", "mcp", outcome="error")]


async def test_a_rejected_argument_is_recorded_once_as_an_error(auth_app, stdout_records) -> None:
    resp = await _rest(
        auth_app,
        "alice-tok",
        "POST",
        f"/sage_vaults/{VAULT}/discover",
        json={"query": "q", "no_such_argument": 1},
    )
    assert resp.status_code in (400, 422), resp.text
    assert stdout_records() == [_record("search", "rest", outcome="error")]
    result = await mcp_call(
        auth_app,
        "alice-tok",
        "search",
        {"vault_id": VAULT, "query": "q", "no_such_argument": 1},
        user_agent=_CLAUDE_UA,
    )
    assert result["error"] == "unknown_parameter"
    assert stdout_records() == [_record("search", "mcp", outcome="error")]


async def test_an_unexpected_exception_is_recorded_once_as_an_error(
    auth_app, stdout_records, monkeypatch
) -> None:
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(DocumentsService, "get_document_with_content", boom)
    path = f"/sage_vaults/{VAULT}/documents/{_NO_DOCUMENT}"
    # The server answers 500 and re-raises; the in-process client surfaces the latter.
    with pytest.raises(RuntimeError, match="boom"):
        await _rest(auth_app, "alice-tok", "GET", path)
    assert stdout_records() == [_record("get_document", "rest", outcome="error")]
    result = await mcp_call(
        auth_app,
        "alice-tok",
        "get_document",
        {"vault_id": VAULT, "document_id": _NO_DOCUMENT},
        user_agent=_CLAUDE_UA,
    )
    assert result["error"] == "internal_error"
    assert stdout_records() == [_record("get_document", "mcp", outcome="error")]


async def _mcp_raw(app, tool: str) -> str:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": {}},
    }
    async with client(app, "alice-tok", _CLAUDE_UA) as c:
        return (await c.post("/mcp", json=request)).text


async def test_a_tool_called_on_the_wrong_surface_is_recorded_by_its_name(
    auth_app, stdout_records
) -> None:
    # A retired spelling, so the record must carry the canonical name.
    assert "Unknown tool" in await _mcp_raw(auth_app, "maint_get_vault_stats")
    assert stdout_records() == [_record("get_vault_stats", "mcp", outcome="error")]


async def test_an_unknown_tool_name_is_never_echoed(auth_app, stdout_records) -> None:
    await _mcp_raw(auth_app, 'nope"}\n{"event":"operation_call","caller":"forged"}')
    assert stdout_records() == [_record(UNKNOWN_TOOL, "mcp", outcome="error")]


async def test_a_cancelled_tool_call_is_recorded_once_as_an_error(
    stdout_records, monkeypatch
) -> None:
    async def cancelled(self, name: str, arguments: dict) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr("mcp.server.fastmcp.FastMCP.call_tool", cancelled)
    binding = request_principal.set(_PRINCIPALS["alice-tok"])
    try:
        with pytest.raises(asyncio.CancelledError):
            await _LoggingFastMCP("test").call_tool("search", {})
    finally:
        request_principal.reset(binding)
    (record,) = stdout_records()
    assert (record["operation"], record["outcome"]) == ("search", "error")


# --------------------------------------------------------------------------
# Calls that leave no record
# --------------------------------------------------------------------------


async def test_a_rejected_token_leaves_no_record(auth_app, stdout_records) -> None:
    assert (await _search_rest(auth_app, "wrong-tok")).status_code == 401
    assert stdout_records() == []
    assert (await _search_rest(auth_app, "alice-tok")).status_code == 200
    assert len(stdout_records()) == 1


async def test_without_authentication_calls_succeed_and_leave_no_record(
    noauth_app, stdout_records
) -> None:
    assert (await _search_rest(noauth_app, None)).status_code == 200
    assert "error" not in await _search_mcp(noauth_app, None)
    assert stdout_records() == []


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/health", 200),
        ("GET", "/openapi.json", 200),
        ("GET", "/no-such-path", 404),
        ("DELETE", f"/sage_vaults/{VAULT}/discover", 405),
    ],
)
async def test_a_request_that_reaches_no_operation_leaves_no_record(
    auth_app, stdout_records, method: str, path: str, status: int
) -> None:
    assert (await _rest(auth_app, "alice-tok", method, path)).status_code == status
    assert stdout_records() == []


# --------------------------------------------------------------------------
# The asserted agent
# --------------------------------------------------------------------------


async def test_an_explicit_agent_wins_over_the_header_on_both_surfaces(
    auth_app, stdout_records, tmp_vault_dir
) -> None:
    await _ingest_rest(auth_app, "alice-tok", seed(tmp_vault_dir, "r.md"), agent="nightly-sync")
    explicit = ("nightly-sync", "parameter")
    assert stdout_records() == [_record("ingest_document", "rest", agent=explicit)]
    result = await mcp_call(
        auth_app,
        "alice-tok",
        "ingest_document",
        {
            "vault_id": VAULT,
            "source": seed(tmp_vault_dir, "m.md"),
            "source_type": "markdown",
            "agent": "nightly-sync",
        },
        user_agent=_CLAUDE_UA,
    )
    assert "error" not in result
    assert stdout_records() == [_record("ingest_document", "mcp", agent=explicit)]


_NAMED = {"agent": "nightly-sync"}
_EXPLICIT = ("nightly-sync", "parameter")


async def _staged_edge(app, tmp_vault_dir) -> str:
    """Two documents and a staging edge between them; returns the staging id."""
    source = await _ingest_rest(app, "alice-tok", seed(tmp_vault_dir, "s.md"))
    target = await _ingest_rest(app, "alice-tok", seed(tmp_vault_dir, "t.md"))
    staged, _ = await app.state.vault_registry[VAULT].graph_store.insert_staging_edge(
        StagingEdge(
            id=str(uuid4()),
            source_id=source["id"],
            target_id=target["id"],
            edge_type=EdgeType.REFERENCES,
            inference_evidence="test",
            confidence_tier=2,
            created_at=datetime.now(UTC),
        )
    )
    return staged.id


@pytest.fixture
def remote_callers(monkeypatch) -> None:
    """Serve callers whose files this process cannot read, as a hosted server does."""
    monkeypatch.setattr("sage.mcp_init.caller_local_filesystem_reachable", lambda: False)
    monkeypatch.setattr(
        "sage.mcp_init.get_stack_config",
        lambda: SageCoreConfig(
            transfer=StackTransferConfig(public_base_url="https://sage.example")
        ),
    )


async def test_a_dismissal_is_recorded_under_the_agent_it_names(
    auth_app, stdout_records, tmp_vault_dir
) -> None:
    dismissal = {"action": "dismiss", **_NAMED}
    staged = await _staged_edge(auth_app, tmp_vault_dir)
    stdout_records()
    resp = await _rest(
        auth_app,
        "alice-tok",
        "POST",
        f"/sage_vaults/{VAULT}/staging-edges/{staged}",
        json=dismissal,
    )
    assert resp.json()["dismissed"] is True, resp.text
    assert stdout_records() == [_record("update_staging_edge", "rest", agent=_EXPLICIT)]
    result = await mcp_call(
        auth_app,
        "alice-tok",
        "update_staging_edge",
        {"vault_id": VAULT, "edge_id": staged, **dismissal},
        user_agent=_CLAUDE_UA,
    )
    assert result["error"] == "staging_edge_not_found"
    assert stdout_records() == [
        _record("update_staging_edge", "mcp", agent=_EXPLICIT, outcome="error")
    ]


async def test_an_upload_recipe_is_recorded_under_the_agent_it_was_asked_for_by(
    auth_app, stdout_records, remote_callers
) -> None:
    source = {"source": "/caller/only/here.md", "source_type": "markdown", **_NAMED}
    resp = await _rest(
        auth_app, "alice-tok", "POST", f"/sage_vaults/{VAULT}/documents", json=source
    )
    assert resp.status_code < 400 and "upload" in resp.text, resp.text
    assert stdout_records() == [_record("ingest_document", "rest", agent=_EXPLICIT)]
    for tool, arguments in (
        ("ingest_document", source),
        (
            "bulk_ingest_document",
            {
                "files": [{"file_path": "/caller/only/here.md", "source_type": "markdown"}],
                **_NAMED,
            },
        ),
    ):
        result = await mcp_call(
            auth_app, "alice-tok", tool, {"vault_id": VAULT, **arguments}, user_agent=_CLAUDE_UA
        )
        assert "error" not in result and "upload" in json.dumps(result), result
        assert stdout_records() == [_record(tool, "mcp", agent=_EXPLICIT)]


_PATCH = {"items": [{"document_id": _NO_DOCUMENT, "title": "T"}], **_NAMED}
_BAD_ITEM = {"items": [{"document_id": "not an id", "title": "T"}], **_NAMED}


@pytest.mark.parametrize(
    ("vault", "query", "body"),
    [
        pytest.param("no_such_vault", "", _PATCH, id="unknown-vault"),
        pytest.param("Not A Vault", "", _PATCH, id="malformed-vault"),
        pytest.param(VAULT, "", _BAD_ITEM, id="malformed-item"),
        pytest.param(VAULT, "?mistyped=1", _PATCH, id="undeclared-parameter"),
    ],
)
async def test_a_refused_call_is_recorded_under_the_agent_it_names(
    auth_app, stdout_records, vault: str, query: str, body: dict
) -> None:
    resp = await _rest(
        auth_app, "alice-tok", "POST", f"/sage_vaults/{vault}/metadata{query}", json=body
    )
    assert resp.status_code in (400, 404, 422), resp.text
    arguments = {"vault_id": vault, **body, **({"mistyped": 1} if query else {})}
    result = await mcp_call(
        auth_app, "alice-tok", "update_metadata", arguments, user_agent=_CLAUDE_UA
    )
    assert "error" in result
    assert stdout_records() == [
        _record("update_metadata", surface, agent=_EXPLICIT, outcome="error")
        for surface in ("rest", "mcp")
    ]


@pytest.mark.parametrize(
    ("path", "request_body"),
    [
        pytest.param(
            f"/sage_vaults/{VAULT}/documents:batch",
            {
                "data": {"metadata": json.dumps({"files": [], **_NAMED})},
                "files": {"files": ("a.md", b"# A\n")},
            },
            id="upload",
        ),
        pytest.param(
            "/app/ingest",
            {"json": {"vault_id": "no_such_vault", "files": [], **_NAMED}},
            id="co-located",
        ),
    ],
)
async def test_a_refused_batch_is_recorded_under_the_agent_it_names(
    auth_app, stdout_records, path: str, request_body: dict
) -> None:
    resp = await _rest(auth_app, "alice-tok", "POST", path, **request_body)
    assert resp.status_code in (400, 404, 422), resp.text
    (record,) = stdout_records()
    assert (record["agent"], record["agent_source"]) == _EXPLICIT


@pytest.mark.parametrize("metadata", ["{", "[1]", "[" * 200_000], ids=["cut", "list", "deep"])
async def test_an_unreadable_upload_envelope_is_still_refused_as_one(
    auth_app, stdout_records, metadata: str
) -> None:
    resp = await _rest(
        auth_app,
        "alice-tok",
        "POST",
        f"/sage_vaults/{VAULT}/documents:batch",
        data={"metadata": metadata},
        files={"files": ("a.md", b"# A\n")},
    )
    assert (resp.status_code, resp.json()["code"]) == (400, "invalid_batch_metadata")
    (record,) = stdout_records()
    assert (record["agent"], record["outcome"]) == ("claude-code", "error")


@pytest.mark.parametrize(
    ("content_type", "content"),
    [
        pytest.param("text/x+json", b"{", id="malformed"),
        pytest.param("text/x+json", b"[" * 200_000, id="deep"),
        pytest.param("application/json", b"", id="empty"),
        pytest.param("text/plain", b"not json", id="not-json"),
        pytest.param("application/octet-stream", b"\xff\xfe\x00", id="not-text"),
    ],
)
async def test_an_unreadable_body_is_still_refused_as_one(
    auth_app, stdout_records, content_type: str, content: bytes
) -> None:
    resp = await _rest(
        auth_app,
        "alice-tok",
        "POST",
        f"/sage_vaults/{VAULT}/discover",
        content=content,
        headers={"Content-Type": content_type},
    )
    assert (resp.status_code, resp.json()["code"]) == (422, "invalid_parameter")
    assert stdout_records() == [_record("search", "rest", outcome="error")]


async def test_a_refused_agent_name_is_not_recorded(auth_app, stdout_records) -> None:
    hostile = 'evil"}\n{"event":"operation_call"}'
    arguments = {"source": "x.md", "source_type": "markdown", "agent": hostile}
    resp = await _rest(
        auth_app, "alice-tok", "POST", f"/sage_vaults/{VAULT}/documents", json=arguments
    )
    assert resp.status_code in (400, 422), resp.text
    result = await mcp_call(
        auth_app,
        "alice-tok",
        "ingest_document",
        {"vault_id": VAULT, **arguments},
        user_agent=_CLAUDE_UA,
    )
    assert "error" in result
    assert stdout_records() == [
        _record("ingest_document", surface, outcome="error") for surface in ("rest", "mcp")
    ]


async def test_background_workers_do_not_inherit_the_call(noauth_app) -> None:
    service = noauth_app.state.vault_registry[VAULT].ingestion_service
    with recorded_call() as call, asserted_agent("nightly-sync"):
        bound = [var for var in IDENTITY_VARS if var.get() is call]
        service._ensure_worker_running()
    try:
        assert len(bound) == 1, "the call's own binding must be one the worker clears"
        context = service._worker_task.get_context()
        assert [var.name for var in context if context[var] is call] == []
    finally:
        await service.stop_worker()


# --------------------------------------------------------------------------
# What a record may contain
# --------------------------------------------------------------------------


async def test_no_identity_value_can_forge_a_record(auth_app, stdout_records) -> None:
    await _search_rest(auth_app, "forger-tok")
    await _search_mcp(auth_app, "forger-tok")
    assert stdout_records() == [
        _record("search", surface, caller=f"app:{_FORGED}", client_=_FORGED)
        for surface in ("rest", "mcp")
    ]


async def test_records_carry_nothing_the_call_was_about(
    auth_app, stdout_records, tmp_vault_dir
) -> None:
    source = seed(tmp_vault_dir, "zebra-file.md", "# Zebra Title\n\nzebra body\n")
    document = await _ingest_rest(auth_app, "alice-tok", source)
    path = f"/sage_vaults/{VAULT}/documents/{document['id']}"
    assert (await _rest(auth_app, "alice-tok", "GET", path)).status_code == 200
    await _search_rest(auth_app, "alice-tok", "zebra query")
    await _search_mcp(auth_app, "alice-tok", "zebra query")
    records = stdout_records()
    assert [r["operation"] for r in records] == [
        "ingest_document",
        "get_document",
        "search",
        "search",
    ]
    written = json.dumps(records).lower()
    private = ("zebra", document["id"], VAULT, _ALICE_NAME, "alice", "sub-oid-a", "-tok", "mcp-cid")
    assert [value for value in private if value in written] == []


# --------------------------------------------------------------------------
# Concurrency and streams
# --------------------------------------------------------------------------


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_overlapping_callers_are_each_recorded(
    auth_app, stdout_records, monkeypatch, tmp_vault_dir, surface: str
) -> None:
    document = await _ingest_rest(auth_app, "svc-tok", seed(tmp_vault_dir, "c.md"))
    stdout_records()
    both_inside = asyncio.Barrier(2)
    overlapped: list[bool] = []
    read = DocumentsService.get_document_with_content

    async def held(self, *args: object, **kwargs: object) -> object:
        await both_inside.wait()
        overlapped.append(True)
        return await read(self, *args, **kwargs)

    monkeypatch.setattr(DocumentsService, "get_document_with_content", held)

    async def call(token: str, ua: str) -> None:
        if surface == "rest":
            path = f"/sage_vaults/{VAULT}/documents/{document['id']}"
            assert (await _rest(auth_app, token, "GET", path, ua=ua)).status_code == 200
        else:
            arguments = {"vault_id": VAULT, "document_id": document["id"]}
            result = await mcp_call(auth_app, token, "get_document", arguments, user_agent=ua)
            assert "error" not in result

    async with asyncio.timeout(20):
        await asyncio.gather(call("alice-tok", _CLAUDE_UA), call("bob-tok", _CODEX_UA))
    assert len(overlapped) == 2, "the two calls must have met inside the service"
    records = sorted(stdout_records(), key=lambda r: r["caller"])
    assert records == [
        _record("get_document", surface),
        _record("get_document", surface, caller=_BOB, client_="cas-app", agent=("codex", "header")),
    ]


async def test_a_streamed_batch_is_recorded_once_with_the_agent_it_names(
    auth_app, stdout_records, tmp_vault_dir
) -> None:
    source = tmp_vault_dir / "sources" / seed(tmp_vault_dir, "batch.md")
    resp = await _rest(
        auth_app,
        "alice-tok",
        "POST",
        "/app/ingest",
        json={
            "vault_id": VAULT,
            "files": [{"file_path": str(source), "source_type": "markdown"}],
            "agent": "nightly-sync",
        },
    )
    assert resp.status_code == 200, resp.text
    assert stdout_records() == [
        _record("bulk_ingest_document", "rest", agent=("nightly-sync", "parameter"))
    ]


@pytest.mark.parametrize(("completes", "outcome"), [(True, "ok"), (False, "error")])
async def test_a_stream_is_recorded_when_it_ends(
    stdout_records, completes: bool, outcome: str
) -> None:
    app = FastAPI()
    started, finish = asyncio.Event(), asyncio.Event()

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"first"
            await finish.wait()
            yield b"last"

        return StreamingResponse(chunks())

    async def receive() -> dict:
        # The client stays connected for a completed stream, and otherwise
        # goes away once the first chunk has arrived.
        await started.wait()
        if completes:
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message.get("body"):
            started.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "path": "/stream",
        "raw_path": b"/stream",
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    binding = request_principal.set(_PRINCIPALS["svc-tok"])
    try:
        async with asyncio.timeout(10):
            call = asyncio.create_task(OperationLogMiddleware(app)(scope, receive, send))
            await started.wait()
            if completes:
                assert stdout_records() == [], "recorded before the response ended"
                finish.set()
            await call
    finally:
        request_principal.reset(binding)
    (record,) = stdout_records()
    assert record["outcome"] == outcome
