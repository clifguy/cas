"""A run with a quiet document reaches the browser through the real relay.

Both hops are real sockets: the limits under test are the HTTP client's, which
an in-process transport does not apply.
"""

import asyncio
import json

import httpx
import pytest

from app.backend import proxy
from app.backend.asgi import create_bff_app
from app.backend.auth import sage_client
from app.backend.auth.config import BffAuthContext
from app.backend.auth.session_store import InMemorySessionStore
from app.backend.transport import HttpSageTransport
from sage.config import SageCoreConfig
from sage.services import streamed_run
from tests.deploy._stub_server import serve_uvicorn_on_this_loop
from tests.helpers.bff_session import StubOidc, bff_settings, live_session, sessioned_client
from tests.sage.test_batch_ingest_endpoint import _md_part, _parse_sse_events, batch_app  # noqa: F401

GENERAL = 0.4
QUIET = 1.2


@pytest.fixture
async def relay(batch_app, monkeypatch):  # noqa: F811
    app, vault_id, _ = batch_app
    services = app.state.vault_registry[vault_id]
    monkeypatch.setattr(sage_client, "_DEFAULT_TIMEOUT", httpx.Timeout(5.0, read=GENERAL))
    oidc, store = StubOidc(), InMemorySessionStore()
    await store.create_session(live_session())
    async with serve_uvicorn_on_this_loop(app) as url:
        bff = create_bff_app(stack_config=SageCoreConfig(profile="cloud"))
        bff.state.bff_auth = BffAuthContext(settings=bff_settings(), oidc=oidc, store=store)
        transport = HttpSageTransport(sage_client.DelegatedSageClient(url, oidc))
        bff.state.sage_transport = transport
        yield bff, vault_id, services
        await transport.aclose()


def _quiet(monkeypatch, services):
    index = services.ingestion_service._stage2_indexing

    async def slow(*args, **kwargs):
        await asyncio.sleep(QUIET)
        return await index(*args, **kwargs)

    monkeypatch.setattr(services.ingestion_service, "_stage2_indexing", slow)


@pytest.mark.parametrize("held_back", [False, True], ids=["passed-on", "held-back"])
async def test_a_quiet_file_completes(relay, monkeypatch, held_back):
    """Whether or not something between the two holds the periodic line back."""
    bff, vault_id, services = relay
    monkeypatch.setattr(streamed_run, "KEEPALIVE_SECONDS", 60 if held_back else 0.1)
    if not held_back:
        routes = [(method, path, None) for method, path, _ in proxy._STREAMED_ROUTES]
        monkeypatch.setattr(proxy, "_STREAMED_ROUTES", routes)
    _quiet(monkeypatch, services)
    async with sessioned_client(bff) as client:
        answer = await client.post(
            f"/sage_vaults/{vault_id}/documents:batch",
            files=[_md_part("quiet.md", b"# quiet\n\ntext")],
            data={"metadata": json.dumps({"files": [{"source_type": "markdown"}]})},
        )
    events = _parse_sse_events(answer.text)
    assert [e["event_type"] for e in events] == ["progress", "progress", "summary"]
    assert (": keepalive" in answer.text) is not held_back


async def test_a_quiet_deferred_run_completes(relay, monkeypatch):
    bff, vault_id, services = relay
    source = services.maintenance_service

    async def events():
        from sage.models.schemas import ReabstractSummaryEvent

        await asyncio.sleep(QUIET)
        yield ReabstractSummaryEvent(
            event_type="summary",
            vault_id=vault_id,
            reabstracted_count=1,
            skipped_pdf_count=0,
            no_readable_text_count=0,
            failed_count=0,
            entries=[],
        )

    monkeypatch.setattr(source, "reabstract_deferred_events", lambda include_pdf: events())
    async with sessioned_client(bff) as client:
        answer = await client.post(
            f"/sage_vaults/{vault_id}/maintenance/reabstract-deferred", json={}
        )
    assert [e["event_type"] for e in _parse_sse_events(answer.text)] == ["summary"]


async def test_another_route_keeps_the_general_limit(relay, monkeypatch):
    bff, vault_id, services = relay
    stats = services.graph_store.get_total_document_count

    async def slow(*args, **kwargs):
        await asyncio.sleep(QUIET)
        return await stats(*args, **kwargs)

    monkeypatch.setattr(services.graph_store, "get_total_document_count", slow)
    async with sessioned_client(bff) as client:
        answer = await client.get(f"/sage_vaults/{vault_id}/stats")
    assert (answer.status_code, answer.json()["code"]) == (504, "sage_upstream_timeout")


async def test_raw_content_keeps_the_general_limit(relay, monkeypatch):
    """The other route relayed as a stream, whose bytes wait on no document."""
    bff, vault_id, services = relay

    async def slow(*args, **kwargs):
        await asyncio.sleep(QUIET)

    monkeypatch.setattr(services.graph_store, "get_document", slow)
    async with sessioned_client(bff) as client:
        answer = await client.get(f"/sage_vaults/{vault_id}/documents/aaaaaaaa_x/content")
    assert (answer.status_code, answer.json()["code"]) == (504, "sage_upstream_timeout")


async def test_a_browser_that_leaves_stops_the_batch_after_its_file(relay, monkeypatch):
    bff, vault_id, services = relay
    _quiet(monkeypatch, services)
    async with serve_uvicorn_on_this_loop(bff) as url:
        async with sessioned_client(bff) as signed_in:
            cookies = dict(signed_in.cookies)
        async with httpx.AsyncClient(
            base_url=url, cookies=cookies, headers={"origin": url}
        ) as browser:
            async with browser.stream(
                "POST",
                f"/sage_vaults/{vault_id}/documents:batch",
                files=[_md_part(f"{n}.md", f"# {n}\n\ntext {n}".encode()) for n in "ab"],
                data={"metadata": json.dumps({"files": [{"source_type": "markdown"}] * 2})},
            ) as answer:
                assert answer.status_code == 200, await answer.aread()
                await anext(answer.aiter_text())
        async with asyncio.timeout(10):
            while services.streamed_runs:
                await asyncio.sleep(0.05)
    [document], _ = await services.graph_store.query_documents(limit=5)
    assert document.pipeline_status == "abstraction_complete"
