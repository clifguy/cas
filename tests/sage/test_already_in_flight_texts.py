"""The two already-in-flight refusals say the work in progress may be an ingest."""

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

import sage.mcp_server as mcp_server
from sage.api.errors import (
    ReabstractDocumentAlreadyInFlightError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.api.routers.documents import router
from sage.models.schemas import IngestRequest
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.helpers.writer_schedules import LIMIT, Seam, outcome
from tests.sage.test_source_unreadable_refusal import _VAULT_ID, client, vault  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
SPEC = REPO / "docs/fs/sage/sage_core_api.openapi.yaml"
CATALOG = REPO / "docs/fs/sage/sage_mcp_tools.catalog.json"

PROCESSED = "already being processed"
INGEST = "an ingest"
REFUSED = "Refused while the document is being ingested or recomputed."
RETIRED = "One recompute runs per document at a time"

ERRORS = {
    "recompute_abstract": (
        ReabstractDocumentAlreadyInFlightError,
        "reabstract_document_already_in_flight",
    ),
    "recompute_pipeline": (
        RecomputePipelineAlreadyInFlightError,
        "recompute_pipeline_already_in_flight",
    ),
}


def _flat(text):
    return re.sub(r"\s+", " ", text)


def _operation(name):
    paths = yaml.safe_load(SPEC.read_text())["paths"]
    [operation] = [
        operation
        for path in paths.values()
        for operation in path.values()
        if isinstance(operation, dict) and operation.get("operationId") == name
    ]
    return operation


def _entry(description, code):
    [entry] = [p for p in re.split(r"\n\s*\n|\n", description) if p.startswith(f"`{code}`")]
    return _flat(entry)


async def _tool(name):
    [tool] = [t for t in await mcp_server.mcp.list_tools() if t.name == name]
    return _flat(tool.description)


@pytest.mark.parametrize("operation", ERRORS)
def test_the_already_in_flight_messages_say_an_ingest_may_hold_the_document(operation):
    error, code = ERRORS[operation]
    started = datetime(2026, 1, 2, tzinfo=timezone.utc)
    refusal = error("abc_doc", started)
    assert all(text in refusal.message for text in (PROCESSED, INGEST, "abc_doc"))
    assert (refusal.code, refusal.status_code) == (code, 409)
    assert refusal.detail == {"document_id": "abc_doc", "start_time": started.isoformat()}


@pytest.mark.parametrize("operation", ERRORS)
async def test_the_published_refusals_say_an_ingest_may_hold_the_document(operation):
    _error, code = ERRORS[operation]
    [route] = [r for r in router.routes if r.operation_id == operation]
    published = _operation(operation)
    for description in (
        route.responses[409]["description"],
        published["responses"]["409"]["description"],
    ):
        entry = _entry(description, code)
        assert PROCESSED in entry and INGEST in entry, entry
    assert REFUSED in _flat(published["description"])
    assert REFUSED in await _tool(operation)


async def test_no_published_text_says_one_recompute_runs_at_a_time():
    catalog = json.dumps(json.loads(CATALOG.read_text()))
    assert "recompute_pipeline_already_in_flight" in catalog, "control: the catalog is read"
    published = {
        "specification": _flat(SPEC.read_text()),
        "tool": await _tool("recompute_pipeline"),
        "catalog": _flat(catalog.replace("\\n", " ")),
    }
    assert [name for name, text in published.items() if RETIRED in text] == []


async def test_a_refused_call_during_an_ingest_reads_the_new_message(
    vault,  # noqa: F811
    client,  # noqa: F811
    monkeypatch,
):
    app, root = vault
    services = app.state.vault_registry[_VAULT_ID]
    (root / "held.md").write_text("# Held\n\nA body still being embedded.")
    seam = Seam(monkeypatch, services.ingestion_service._embedding, "embed")
    ingest = asyncio.create_task(
        services.ingestion_service.ingest(IngestRequest(source="held.md"), wait_for_pipeline=True)
    )
    try:
        async with asyncio.timeout(LIMIT):
            await seam.reached.wait()
        [document] = await services.graph_store.list_all_documents()
        response = await client.post(
            f"/sage_vaults/{_VAULT_ID}/documents/{document.id}/recompute-pipeline"
        )
    finally:
        seam.release.set()
        await outcome(ingest)
    await await_pipeline_idle(services.graph_store, document.id, service=services.ingestion_service)
    body = response.json()
    assert (response.status_code, body["code"]) == (409, "recompute_pipeline_already_in_flight")
    assert PROCESSED in body["message"] and INGEST in body["message"]
    assert datetime.fromisoformat(body["detail"]["start_time"])
