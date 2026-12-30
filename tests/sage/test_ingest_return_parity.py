"""A single-document ingest returns once the document is stored, on every surface.

When the call returns is a property of the ingest operation, so the service
decides it beneath the Core API's JSON ingest and the MCP tool alike
(CAS-ADR-052): the document is stored, a requested supersession is complete, and
indexing and abstraction are still to come. What each surface reports, refuses,
and later records must therefore match.

The abstraction provider is held on an event throughout, so a call that waited
for processing could not return at all. ``_RETURNS_WITHIN`` turns that hang into
a failure; no result here depends on how fast processing runs.
"""

import asyncio
import contextlib
import inspect
import json
from collections.abc import Awaitable
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import sage.mcp_init as _mcp_init
import sage.mcp_server as _mcp
from sage.adapters.interfaces import AbstractionProvider
from sage.adapters.stubs import StubContentStore, StubEmbeddingProvider
from sage.app import _initialize_services, create_app
from sage.config import SageCoreConfig, VaultConfig
from sage.mcp_server import create_edges, get_document, ingest_document, search, update_metadata
from sage.services.ingestion import IngestionService
from sage.services.transfer import reset_transfer_store
from tests.helpers.pipeline_wait import (
    TERMINAL_PIPELINE_STATES,
    drain_abstraction_queue,
    drain_vaults,
)

_VAULT_ID = "test_vault"
_DOCUMENTS = f"/sage_vaults/{_VAULT_ID}/documents"
_SURFACES = ("rest", "mcp")
# Far beyond what storing a small Markdown file needs, and still a bound.
_RETURNS_WITHIN = 5.0
# Long enough for a second generation to start, were anything to start one.
_NOTHING_OVERLAPS_WITHIN = 1.0


class _HeldAbstraction(AbstractionProvider):
    """Holds every generation until released, then succeeds or fails."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.released = asyncio.Event()
        self.failure: str | None = None
        self.calls = 0
        self.active = 0
        self.overlapped = asyncio.Event()

    async def generate_abstract(self, text: str, max_tokens: int, doc_type: str | None) -> str:
        self.calls += 1
        self.active += 1
        self.entered.set()
        if self.active > 1:
            self.overlapped.set()
        try:
            await self.released.wait()
            if self.failure is not None:
                raise RuntimeError(self.failure)
            return "An abstract."
        finally:
            self.active -= 1


class _Vault:
    """One vault behind both surfaces, with its processing held."""

    def __init__(self, application, client: AsyncClient, root: Path, held: _HeldAbstraction):
        self.client = client
        self.root = root
        self.held = held
        self.service: IngestionService = application.state.vault_registry[
            _VAULT_ID
        ].ingestion_service

    def write(self, name: str, body: str | None = None) -> str:
        path = self.root / "test" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body if body is not None else f"# {name}\n\nThe body of {name}.\n")
        return f"test/{name}"

    async def ingest(self, surface: str, **fields) -> dict:
        """Ingest through one surface, answering the document or the refusal."""
        if surface == "mcp":
            return _parse(await _returned(ingest_document(_VAULT_ID, **fields)))
        response = await _returned(self.client.post(_DOCUMENTS, json=fields))
        body = response.json()
        if response.status_code != 201:
            return {"error": body}
        assert body["pipeline_status"] == body["document"]["pipeline_status"]
        return body["document"]

    async def read(self, surface: str, document_id: str) -> dict:
        if surface == "mcp":
            return _parse(await get_document(_VAULT_ID, document_id, include_content=True))
        response = await self.client.get(
            f"{_DOCUMENTS}/{document_id}", params={"include_content": "true"}
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def patch(self, surface: str, document_id: str, title: str) -> dict:
        items = [{"document_id": document_id, "title": title}]
        if surface == "mcp":
            return _parse(await update_metadata(_VAULT_ID, items=items))
        response = await self.client.post(
            f"/sage_vaults/{_VAULT_ID}/metadata", json={"items": items}
        )
        return response.json()

    async def link(self, surface: str, source_id: str, target_id: str) -> dict:
        items = [
            {
                "source_id": source_id,
                "target_id": target_id,
                "edge_type": "references",
                "source_valid_from_version": source_id,
                "target_valid_from_version": target_id,
            }
        ]
        if surface == "mcp":
            return _parse(await create_edges(_VAULT_ID, items=items))
        response = await self.client.post(f"/sage_vaults/{_VAULT_ID}/edges", json={"items": items})
        return response.json()

    async def staged_token(self, source: Path) -> str:
        """Deliver ``source`` over the transfer's byte leg and return its token."""
        minted = await self.client.post(_DOCUMENTS, json={"source": str(source)})
        assert minted.status_code == 200, minted.text
        (leg,) = minted.json()["uploads"]
        delivered = await self.client.put(
            "/upload", content=source.read_bytes(), headers={"X-Upload-Token": leg["token"]}
        )
        assert delivered.status_code == 201, delivered.text
        return leg["token"]

    async def finish(self) -> None:
        self.held.released.set()
        await drain_abstraction_queue(self.service)


async def _returned[T](call: Awaitable[T]) -> T:
    """The call's answer, failing if it waits for the processing held open."""
    try:
        return await asyncio.wait_for(call, _RETURNS_WITHIN)
    except TimeoutError:
        pytest.fail("the ingest did not return while the document's processing was held")


def _parse(result: str | dict) -> dict:
    return result if isinstance(result, dict) else json.loads(result)


def _refusal(answer: dict) -> str:
    error = answer["error"]
    return error["code"] if isinstance(error, dict) else error


async def _document_count() -> int:
    return _parse(await search(_VAULT_ID, mode="catalog", limit=0))["total_available"]


@contextlib.contextmanager
def _hosted():
    """Serve as a deployment that cannot read its callers' filesystem."""
    saved = _mcp_init._stack_config
    _mcp_init.set_stack_config(
        SageCoreConfig(profile="cloud", transfer={"public_base_url": "https://sage.test.example"})
    )
    try:
        yield
    finally:
        _mcp_init.set_stack_config(saved)


@pytest.fixture(autouse=True)
def _fresh_transfer_store():
    reset_transfer_store()
    yield
    reset_transfer_store()


@pytest.fixture
async def vault(minimal_vault_config_dict):
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    application = create_app(config=config)
    held = _HeldAbstraction()
    await _initialize_services(
        application,
        config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=held,
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=application), base_url="http://test"
        ) as client:
            yield _Vault(application, client, Path(config.vault.storage_root), held)
    finally:
        held.released.set()
        try:
            await drain_vaults(application.state.vault_registry)
        finally:
            for services in application.state.vault_registry.values():
                services.close_timing()
                await services.close_storage()
            _mcp._vaults.pop(_VAULT_ID, None)


@pytest.mark.parametrize("delivery", ["source", "transfer_token"])
async def test_both_surfaces_return_at_storage_with_the_same_status(vault, tmp_path, delivery):
    """Each surface answers a stored, unfinished document; both finish later."""
    stored = {}
    for surface in _SURFACES:
        name = f"{surface}.md"
        if delivery == "source":
            stored[surface] = await vault.ingest(surface, source=vault.write(name))
        else:
            source = tmp_path / name
            source.write_text(f"# {name}\n\nDelivered bytes.\n")
            with _hosted():
                token = await vault.staged_token(source)
                stored[surface] = await vault.ingest(surface, transfer_token=token)
        assert "error" not in stored[surface], stored[surface]

    statuses = {surface: document["pipeline_status"] for surface, document in stored.items()}
    assert statuses["rest"] == statuses["mcp"]
    assert statuses["rest"] not in TERMINAL_PIPELINE_STATES

    await vault.finish()
    for surface, document in stored.items():
        settled = await vault.read(surface, document["id"])
        assert settled["pipeline_status"] == "abstraction_complete", (surface, settled)


@pytest.mark.parametrize("surface", _SURFACES)
async def test_a_stored_document_is_usable_before_it_is_processed(vault, surface):
    """Reading, patching, linking and superseding need nothing processing adds."""
    first = await vault.ingest(surface, source=vault.write("first.md"))
    other = await vault.ingest(surface, source=vault.write("other.md"))
    await asyncio.wait_for(vault.held.entered.wait(), _RETURNS_WITHIN)

    read = await vault.read(surface, first["id"])
    assert read["content"]
    assert read["pipeline_status"] not in TERMINAL_PIPELINE_STATES
    patched = await vault.patch(surface, first["id"], "Patched while held")
    assert patched["success_count"] == 1, patched
    linked = await vault.link(surface, first["id"], other["id"])
    assert linked["success_count"] == 1, linked

    successor = await vault.ingest(
        surface, source=vault.write("second.md"), predecessor_id=first["id"]
    )
    assert "error" not in successor, successor
    assert successor["pipeline_status"] not in TERMINAL_PIPELINE_STATES
    predecessor = await vault.read(surface, first["id"])
    assert predecessor["title"] == "Patched while held"
    assert predecessor["lifecycle_status"] == "archived"
    assert vault.held.calls == 1, "the first document's processing should still be held"


@pytest.mark.parametrize("surface", _SURFACES)
async def test_a_duplicate_is_refused_before_anything_is_stored(vault, surface):
    """Bytes the vault holds are refused in the answer, not recorded as a failure."""
    body = "# Same\n\nThe same bytes.\n"
    stored = await vault.ingest(surface, source=vault.write("one.md", body))
    assert "error" not in stored, stored

    refused = await vault.ingest(surface, source=vault.write("two.md", body))

    assert _refusal(refused) == "duplicate_content", refused
    assert await _document_count() == 1


async def test_a_processing_failure_is_recorded_alike(vault):
    """A failure after storage reaches the record, whichever surface stored it."""
    vault.held.failure = "the provider refused"
    stored = {
        surface: await vault.ingest(surface, source=vault.write(f"{surface}.md"))
        for surface in _SURFACES
    }
    await vault.finish()

    settled = {surface: await vault.read(surface, stored[surface]["id"]) for surface in _SURFACES}
    assert {document["pipeline_status"] for document in settled.values()} == {"failed"}
    assert "the provider refused" in settled["rest"]["pipeline_error"]
    assert settled["rest"]["pipeline_error"] == settled["mcp"]["pipeline_error"]


@pytest.mark.parametrize("settled", [True, False], ids=["stopped", "abandoned"])
async def test_recovery_finishes_what_either_surface_stored(vault, settled):
    """Work a stopped process left behind completes at the next start.

    A clean stop marks each document interrupted; an abrupt one leaves it at the
    status processing had reached. Recovery takes up both.
    """
    stored = {
        surface: await vault.ingest(surface, source=vault.write(f"{surface}.md"))
        for surface in _SURFACES
    }
    await asyncio.wait_for(vault.held.entered.wait(), _RETURNS_WITHIN)
    await vault.service.stop_worker(restamp=settled)
    for surface in _SURFACES:
        left = (await vault.read(surface, stored[surface]["id"]))["pipeline_status"]
        assert (left == "abstraction_interrupted") is settled, (surface, left)
        assert left != "abstraction_complete"

    vault.held.released.set()
    assert await vault.service.recover_incomplete_documents() == len(_SURFACES)
    await vault.finish()

    for surface in _SURFACES:
        document = await vault.read(surface, stored[surface]["id"])
        assert document["pipeline_status"] == "abstraction_complete", (surface, document)


async def test_concurrent_ingests_are_processed_one_at_a_time(vault):
    """Returning early leaves the vault's one-document processing limit in place."""
    names = [f"burst_{index}.md" for index in range(5)]
    stored = await asyncio.gather(
        *(vault.ingest("rest", source=vault.write(name)) for name in names)
    )
    assert all("error" not in document for document in stored), stored

    # Held open, the first generation leaves any other time to start beside it.
    await asyncio.wait_for(vault.held.entered.wait(), _RETURNS_WITHIN)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(vault.held.overlapped.wait(), _NOTHING_OVERLAPS_WITHIN)
    assert vault.held.calls == 1

    await vault.finish()
    assert vault.held.calls == len(names)
    assert not vault.held.overlapped.is_set()


async def test_recomputing_is_refused_until_processing_finishes(vault):
    """A document still being processed says so, and one not yet indexed says that."""
    first = await vault.ingest("rest", source=vault.write("first.md"))
    queued = await vault.ingest("rest", source=vault.write("queued.md"))
    await asyncio.wait_for(vault.held.entered.wait(), _RETURNS_WITHIN)

    refused = {}
    for name, document in (("indexed", first), ("queued", queued)):
        for action in ("recompute-pipeline", "reabstract"):
            response = await vault.client.post(f"{_DOCUMENTS}/{document['id']}/{action}")
            refused[name, action] = (response.status_code, response.json()["code"])

    assert refused == {
        ("indexed", "recompute-pipeline"): (409, "recompute_pipeline_already_in_flight"),
        ("indexed", "reabstract"): (409, "reabstract_document_already_in_flight"),
        ("queued", "recompute-pipeline"): (409, "recompute_pipeline_already_in_flight"),
        ("queued", "reabstract"): (404, "no_projection"),
    }


@pytest.mark.parametrize("entry", ["ingest_from_request", "ingest_from_caller"])
def test_no_surface_can_choose_when_the_call_returns(entry):
    """The entry points surfaces share offer no say in it."""
    assert "wait_for_pipeline" not in inspect.signature(getattr(IngestionService, entry)).parameters
