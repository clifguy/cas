"""Light pages retain processing status and passage counts within the inline budget."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from sage.app import create_app
from sage.mcp_server import build_partitioned_server
from sage.models.coverage import DIMENSIONS
from sage.models.schemas import DiscoverRequest
from sage.services import deprecations
from sage.services.retrieval import _serialized_response_bytes
from tests.sage.test_processing_coverage import _chunks, _doc, _evidence
from tests.sage.test_validation_envelope_parity import vault_services as _shared_services

vault_services = _shared_services

VAULT = "test_vault"


def _sample(field, operation="search"):
    return deprecations.Deprecation(
        operation=operation,
        form=deprecations.DeprecatedForm.RESPONSE_FIELD,
        field=field,
        replacement="another field",
        earliest_adaptation=dt.date(2027, 1, 15),
    )


LIGHT = _sample("DocumentSummaryLight.title")
IDENTITY = _sample("ProcessingIdentity.tokenization")
WARNING = LIGHT.warning()


@pytest.fixture
def sample_fields(monkeypatch):
    deprecations.validate_registry((LIGHT, IDENTITY))
    monkeypatch.setattr(deprecations, "DEPRECATIONS", (LIGHT, IDENTITY))


def _decode(result) -> dict:
    return json.loads(result[0].text)


def _deprecations(body: dict, *, field: str = "hints") -> list[str]:
    carrier = body.get(field) or {}
    warnings = carrier.get("warnings") if isinstance(carrier, dict) else carrier
    # Only the light-row deprecation: rows whose coverage holds a configured
    # identity also carry that field's own deprecation warning.
    return [
        w
        for w in warnings or []
        if w.startswith("Deprecated: the DocumentSummaryLight.processing_coverage")
    ]


def _assert_light(rows, warnings):
    assert rows
    assert not any(w.startswith("Deprecated:") for w in warnings or [])
    for row in rows:
        assert "processing_coverage" not in row
        summary = row["coverage_summary"]
        assert summary["complete"] is False
        assert "projection" in summary["limited"]


async def _seed(services, count: int) -> None:
    for index in range(1, count + 1):
        # The evidence's processing identity names the first document's source.
        doc = _doc(index).model_copy(update={"source_content_hash": _doc(1).source_content_hash})
        await services.graph_store.insert_document(doc)
        attempt = await services.content_store.begin_processing_attempt(doc.id)
        chunks = _chunks("old")
        for chunk in chunks:
            chunk.document_id = doc.id
        assert await services.content_store.publish_processing(
            doc.id, attempt, _evidence(), chunks=chunks
        )


async def _both(services, tool: str, rest_call, args: dict) -> tuple[dict, dict]:
    """The same call on REST and MCP."""
    server = build_partitioned_server("sage")
    mcp = _decode(await server.call_tool(tool, {"vault_id": VAULT, **args}))
    app = create_app(config=services.config)
    app.state.vault_registry = {VAULT: services}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await rest_call(client, args)
    assert response.status_code == 200, response.text
    return response.json(), mcp


async def _search(services, args: dict) -> tuple[dict, dict]:
    return await _both(
        services,
        "search",
        lambda client, body: client.post(f"/sage_vaults/{VAULT}/discover", json=body),
        args,
    )


async def _pending(services, args: dict) -> tuple[dict, dict]:
    return await _both(
        services,
        "list_pending_metadata",
        lambda client, params: client.get(f"/sage_vaults/{VAULT}/pending-metadata", params=params),
        args,
    )


async def test_explicit_light_catalog_summary(vault_services):
    await _seed(vault_services, 2)

    for body in await _search(vault_services, {"mode": "catalog", "response_mode": "light"}):
        _assert_light(
            [h["document"] for h in body["results"]], (body.get("hints") or {}).get("warnings")
        )


async def test_a_full_or_undegraded_catalog_page_does_not_warn(vault_services):
    await _seed(vault_services, 2)

    for args in ({"mode": "catalog", "response_mode": "full"}, {"mode": "catalog"}):
        for body in await _search(vault_services, args):
            assert _deprecations(body) == [], args
            assert "source_path" in body["results"][0]["document"], args


async def test_a_scored_light_page_carries_no_light_rows_and_no_warning(vault_services):
    await _seed(vault_services, 2)

    args = {"mode": "keyword", "query": "old", "response_mode": "light"}
    for body in await _search(vault_services, args):
        assert body["results"], "the keyword query must match the seeded passages"
        assert _deprecations(body) == []


async def test_unset_mode_degrades_to_summary(vault_services, monkeypatch):

    await _seed(vault_services, 6)
    service = vault_services.retrieval_service
    full = await service.discover(DiscoverRequest(mode="catalog", response_mode="full"))
    light = await service.discover(DiscoverRequest(mode="catalog", response_mode="light"))
    budget = (_serialized_response_bytes(full) + _serialized_response_bytes(light)) // 2
    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str(budget))

    for response in await _search(vault_services, {"mode": "catalog"}):
        assert response["hints"]["reason"] == "catalog_response_degraded_to_light"
        _assert_light(
            [h["document"] for h in response["results"]], response["hints"].get("warnings")
        )
        assert all("source_path" not in hit["document"] for hit in response["results"])


async def test_an_explicit_light_page_is_fitted_to_the_budget_with_its_warning(
    vault_services, monkeypatch, sample_fields
):
    """The budget hint judges the explicit light page as delivered, warning included.

    The pair: at the delivered size no hint applies; one byte under it, the page
    must carry the budget hint, which a measurement taken before the warning was
    attached would withhold.
    """

    await _seed(vault_services, 6)
    service = vault_services.retrieval_service
    request = DiscoverRequest(mode="catalog", response_mode="light")
    page = await service.discover(request)
    assert all("projection" in hit.document.coverage_summary.limited for hit in page.results)
    delivered = _serialized_response_bytes(page)

    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str(delivered))
    at_size = await service.discover(request)
    assert at_size.hints.get("reason") is None
    assert WARNING in at_size.hints["warnings"]

    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str(delivered - 1))
    under = await service.discover(request)
    assert under.hints["reason"] == "response_exceeds_inline_budget"
    assert WARNING in under.hints["warnings"]


def test_summary_replaces_full_coverage_in_both_schemas():
    """The served schema and the published specification both describe the summary."""
    from pathlib import Path

    import yaml

    from sage.models.schemas import DocumentSummaryLight

    served = DocumentSummaryLight.model_json_schema()["properties"]
    spec = yaml.safe_load(
        (Path(__file__).parents[2] / "docs/fs/sage/sage_core_api.openapi.yaml").read_text()
    )
    published = spec["components"]["schemas"]["DocumentSummaryLight"]["properties"]
    for fields in (served, published):
        assert "processing_coverage" not in fields
        assert fields["coverage_summary"]["$ref"].endswith("/CoverageSummary")

    for summary in (
        DocumentSummaryLight.model_json_schema()["$defs"]["CoverageSummary"],
        spec["components"]["schemas"]["CoverageSummary"],
    ):
        for name in ("limited", "pending", "unknown"):
            assert summary["properties"][name]["items"]["enum"] == list(DIMENSIONS), name


async def test_the_degrade_decision_counts_the_warning_it_will_deliver(
    vault_services, monkeypatch, sample_fields
):
    """A degraded response fits the budget with its warning, not only without it.

    The pair: at the delivered size the degrade happens; one byte under it,
    the degrade must not happen, because a candidate measured without the
    warning it will carry would fit there and then overrun once the warning is
    added.
    """

    await _seed(vault_services, 6)
    service = vault_services.retrieval_service
    full = await service.discover(DiscoverRequest(mode="catalog", response_mode="full"))
    light = await service.discover(DiscoverRequest(mode="catalog", response_mode="light"))
    # The hint includes the budget itself. Keep its digit count stable
    # between the initial measurement and the one-byte boundary probes.
    assert _serialized_response_bytes(light) < 9999 < _serialized_response_bytes(full)
    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", "9999")
    degraded = await service.discover(DiscoverRequest(mode="catalog"))
    assert degraded.hints["reason"] == "catalog_response_degraded_to_light"
    assert WARNING in degraded.hints["warnings"]
    assert all("projection" in hit.document.coverage_summary.limited for hit in degraded.results)
    delivered = _serialized_response_bytes(degraded)

    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str(delivered))
    at_size = await service.discover(DiscoverRequest(mode="catalog"))
    assert at_size.hints["reason"] == "catalog_response_degraded_to_light"
    assert _serialized_response_bytes(at_size) == delivered

    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str(delivered - 1))
    under = await service.discover(DiscoverRequest(mode="catalog"))
    assert under.hints["reason"] != "catalog_response_degraded_to_light"
    assert WARNING not in under.hints.get("warnings", [])


async def test_pending_page_explicit_shape(vault_services):
    await _seed(vault_services, 2)

    for body in await _pending(vault_services, {"response_mode": "light"}):
        _assert_light(body["items"], body.get("warnings"))
        assert "source_path" not in body["items"][0]
    for args in ({"response_mode": "full"}, {}):
        for body in await _pending(vault_services, args):
            assert _deprecations(body, field="warnings") == [], args
            assert not body.get("warnings"), args


async def test_a_pending_page_warns_for_a_deprecated_light_field(vault_services, monkeypatch):
    """Only the light page carries the component, so only the light page warns."""
    sample = _sample("DocumentSummaryLight.title", "list_pending_metadata")
    deprecations.validate_registry((sample,))
    monkeypatch.setattr(deprecations, "DEPRECATIONS", (sample,))
    await _seed(vault_services, 2)

    for mode, owed in (("light", [sample.warning()]), ("full", [])):
        for body in await _pending(vault_services, {"response_mode": mode}):
            assert body["items"], mode
            assert (body.get("warnings") or []) == owed, mode


async def test_automatic_light_pending_summary(vault_services):
    """More than five rows and no response_mode: the queue answers light by itself."""
    await _seed(vault_services, 6)

    for body in await _pending(vault_services, {}):
        assert body["response_mode"] == "light"
        _assert_light(body["items"], body.get("warnings"))
        assert all("source_path" not in item for item in body["items"])


async def test_degraded_warnings_follow_the_delivered_fields(
    vault_services, monkeypatch, sample_fields
):
    await _seed(vault_services, 6)
    service = vault_services.retrieval_service
    advisory = "Filter outside configured vocabulary"
    monkeypatch.setattr(service, "_vocabulary_warnings", lambda request: [advisory])
    full = await service.discover(DiscoverRequest(mode="catalog", response_mode="full"))
    assert IDENTITY.warning() in full.hints["warnings"]
    assert advisory in full.hints["warnings"]
    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str(_serialized_response_bytes(full) - 1))
    page = await service.discover(DiscoverRequest(mode="catalog"))
    assert page.hints["reason"] == "catalog_response_degraded_to_light"
    assert sorted(page.hints["warnings"]) == sorted([advisory, WARNING])


async def test_light_passage_counts(vault_services, monkeypatch):
    doc = _doc(1, tags=["a" * 100 for _ in range(25)])
    await vault_services.graph_store.insert_document(doc)
    store = vault_services.content_store
    attempt = await store.begin_processing_attempt(doc.id)
    evidence = _evidence()
    from sage.models.coverage import CoverageCount

    for key, n in zip(evidence, (2, 1, 0), strict=True):
        evidence[key] = evidence[key].model_copy(
            update={"counts": [CoverageCount(unit="passages", observed=n, represented=n, total=n)]}
        )
    chunks = _chunks("old") + _chunks("next")
    chunks[1].chunk_index = 1
    chunks[1].keyword_indexed = False
    assert await store.publish_processing(doc.id, attempt, evidence, chunks=chunks)
    service = vault_services.retrieval_service
    full = await service.discover(DiscoverRequest(mode="catalog", response_mode="full"))
    light = await service.discover(DiscoverRequest(mode="catalog", response_mode="light"))
    monkeypatch.setenv(
        "SAGE_MCP_INLINE_BUDGET_BYTES",
        str((_serialized_response_bytes(full) + _serialized_response_bytes(light)) // 2),
    )
    fallback = await service.discover(DiscoverRequest(mode="catalog"))
    assert fallback.hints["reason"] == "catalog_response_degraded_to_light"
    for page in (full, light, fallback):
        hit = page.results[0]
        assert (
            hit.available_passage_count,
            hit.keyword_indexed_passage_count,
            hit.embedded_passage_count,
        ) == (2, 1, 0)


@pytest.mark.parametrize(("count", "limit"), [(5, 6500), (40, 45000)])
async def test_realistic_light_page_size(vault_services, count, limit):
    """90 title characters and roughly 200 bytes of ticket metadata per row."""
    from psycopg.types.json import Jsonb

    for i in range(1, count + 1):
        doc = _doc(
            i,
            title="A" * 90,
            tier3={
                "ticket_id": str(i),
                "priority": "medium",
                "category": "feature",
                "component": "retrieval",
                "description": "x" * 100,
            },
        )
        await vault_services.graph_store.insert_document(doc)
    stored = json.loads(
        (Path(__file__).parents[1] / "fixtures/coverage/coverage_3_8_markdown.json").read_text()
    )
    async with vault_services.graph_store._pool.connection() as conn:
        await conn.execute("UPDATE documents SET processing_coverage = %s", (Jsonb(stored),))
    page = await vault_services.retrieval_service.discover(
        DiscoverRequest(mode="catalog", response_mode="light", limit=count)
    )
    assert len(page.results) == count
    assert _serialized_response_bytes(page) < limit
    assert not (page.hints or {}).get("reason")
