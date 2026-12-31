"""Document summaries carry the stored ``version_token`` (CAS-ADR-038).

A caller mirroring documents compares two listings to find what changed, then
passes the token it already holds as a write precondition. Both uses fail
quietly if a summary reports anything but the stored version, so every response
built on a summary is checked against ``get_document``.

Anti-coincidental-pass: a document starts at version ``"1"``, which is also
``Document``'s default. Every document whose token is compared is patched first,
to a different count per document, so neither a defaulted token nor another
document's token can match.
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from sage.app import create_app
from sage.mcp_server import (
    get_document,
    ingest_document,
    list_pending_metadata,
    search,
    traverse,
    update_lifecycles,
)
from sage.models.schemas import DocumentSummary, DocumentSummaryLight
from tests.sage.test_version_token import (
    VAULT,
    _abstract_write,
    _parse,
    _patch,
    _read,
    _recompute,
    _reproject,
    _seed,
    _settled,
    _stamp,
)
from tests.sage.test_version_token import vault_services as _shared_services

vault_services = _shared_services


async def _seed_at(services, test_dir, name: str, patches: int) -> dict:
    """A settled document whose token has advanced ``patches`` times."""
    doc = await _seed(services, test_dir, name)
    for count in range(patches):
        result = await _patch(doc["id"], version_label=f"r{count}")
        assert result["status"] == "success", result
    current = await _read(doc["id"])
    assert current["version_token"] == str(patches + 1)
    return current


async def _search(**kwargs) -> dict:
    body = _parse(await search(vault_id=VAULT, **kwargs))
    assert "error" not in body, body
    return body


def _tokens(rows: list[dict]) -> dict[str, str]:
    """Document id to token, for hits, traversal nodes and bare light rows."""
    documents = [row.get("document", row) for row in rows]
    return {doc["id"]: doc["version_token"] for doc in documents}


async def _listing(response_mode: str = "light") -> dict[str, str]:
    body = await _search(mode="catalog", response_mode=response_mode, limit=100)
    return _tokens(body["results"])


async def _supersede(services, test_dir, head_id: str, name: str, token: str | None) -> dict:
    (test_dir / f"{name}.md").write_text(f"# {name}\n\nRevised content for {name}.")
    precondition = {} if token is None else {"expected_head_version": token}
    return _parse(
        await ingest_document(
            VAULT, f"test/{name}.md", "markdown", predecessor_id=head_id, **precondition
        )
    )


# ---------------------------------------------------------------------------
# Catalog rows equal get_document
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("response_mode", ["light", "full"])
async def test_catalog_rows_carry_the_token_get_document_returns(vault_services, response_mode):
    """Both row shapes, over MCP and REST."""
    services, test_dir = vault_services
    one = await _seed_at(services, test_dir, "one", 1)
    two = await _seed_at(services, test_dir, "two", 3)
    expected = {
        doc["id"]: _parse(await get_document(VAULT, doc["id"]))["version_token"]
        for doc in (one, two)
    }
    assert set(expected.values()) == {"2", "4"}

    request = {"mode": "catalog", "response_mode": response_mode}
    over_mcp = await _search(**request)

    app = create_app(config=services.config)
    app.state.vault_registry = {VAULT: services}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/sage_vaults/{VAULT}/discover", json=request)
    assert response.status_code == 200, response.text

    for body in (over_mcp, response.json()):
        # ``source_path`` is a full-row field, so this pins which shape was served.
        carries_full_shape = "source_path" in body["results"][0]["document"]
        assert carries_full_shape is (response_mode == "full")
        assert _tokens(body["results"]) == expected


# ---------------------------------------------------------------------------
# Comparing two listings
# ---------------------------------------------------------------------------


async def _by_patch(services, test_dir, doc_id):
    assert (await _patch(doc_id, title="Retitled"))["status"] == "success"


async def _by_lifecycle(services, test_dir, doc_id):
    result = _parse(
        await update_lifecycles(VAULT, items=[{"document_id": doc_id, "action": "complete"}])
    )
    assert result["results"][0]["status"] == "success", result


async def _by_content(services, test_dir, doc_id):
    """A forced re-ingest, which replaces the stored content under the same id."""
    result = _parse(await ingest_document(VAULT, "test/changed.md", "markdown", force=True))
    assert result.get("id") == doc_id, result
    await _settled(services, doc_id)


@pytest.mark.parametrize(
    "change",
    [_by_patch, _by_lifecycle, _by_content],
    ids=["metadata-patch", "lifecycle-transition", "content-replacement"],
)
async def test_two_listings_reveal_the_changed_document_and_no_other(vault_services, change):
    services, test_dir = vault_services
    changed = await _seed_at(services, test_dir, "changed", 1)
    untouched = await _seed_at(services, test_dir, "untouched", 2)

    before = await _listing()
    await change(services, test_dir, changed["id"])
    after = await _listing()

    assert {doc_id for doc_id in after if after[doc_id] != before[doc_id]} == {changed["id"]}
    assert after[untouched["id"]] == before[untouched["id"]] == "3"


async def test_two_listings_reveal_a_supersession(vault_services):
    """The predecessor's token moves and the new head appears as a new row."""
    services, test_dir = vault_services
    head = await _seed_at(services, test_dir, "superseded", 1)

    before = await _listing()
    successor = await _supersede(services, test_dir, head["id"], "superseded_v2", None)
    assert "error" not in successor, successor
    await _settled(services, successor["id"])
    after = await _listing()

    assert set(after) - set(before) == {successor["id"]}
    assert after[head["id"]] != before[head["id"]]


@pytest.mark.parametrize(
    "write",
    [_stamp, _abstract_write, _reproject, _recompute],
    ids=["status-stamp", "abstract-write", "reproject", "recompute"],
)
async def test_pipeline_work_alone_leaves_two_listings_equal(vault_services, write):
    services, test_dir = vault_services
    doc = await _seed_at(services, test_dir, "piped", 1)

    before = await _listing()
    await write(services, doc["id"])
    after = await _listing()

    assert (await _read(doc["id"]))["updated_at"] != doc["updated_at"], "the write must land"
    assert after == before == {doc["id"]: "2"}


# ---------------------------------------------------------------------------
# A row's token is a write precondition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("response_mode", ["light", "full"])
async def test_a_row_token_is_accepted_by_a_patch_then_refused_as_stale(
    vault_services, response_mode
):
    services, test_dir = vault_services
    doc = await _seed_at(services, test_dir, "patched", 1)
    token = (await _listing(response_mode))[doc["id"]]

    accepted = await _patch(doc["id"], title="First", expected_version=token)
    assert accepted["status"] == "success", accepted

    refused = await _patch(doc["id"], title="Second", expected_version=token)
    assert refused["status"] == "error"
    assert refused["error"]["error"] == "stale_read"
    assert refused["error"]["detail"]["current_version"] == (await _listing())[doc["id"]]


async def test_a_row_token_is_accepted_by_a_supersede(vault_services):
    services, test_dir = vault_services
    head = await _seed_at(services, test_dir, "head", 1)
    token = (await _listing())[head["id"]]

    result = await _supersede(services, test_dir, head["id"], "head_v2", token)

    assert "error" not in result, result
    assert (await _read(head["id"]))["lifecycle_status"] == "archived"


async def test_a_row_token_is_refused_by_a_supersede_after_a_change(vault_services):
    services, test_dir = vault_services
    head = await _seed_at(services, test_dir, "contended", 1)
    token = (await _listing())[head["id"]]
    assert (await _patch(head["id"], title="Retitled"))["status"] == "success"

    result = await _supersede(services, test_dir, head["id"], "contended_v2", token)

    assert result["error"] == "stale_chain_head", result
    assert result["detail"]["current_head_version"] == (await _listing())[head["id"]]
    assert (await _read(head["id"]))["lifecycle_status"] == "active"


# ---------------------------------------------------------------------------
# Every other response built on a summary
# ---------------------------------------------------------------------------


async def test_traversal_nodes_carry_the_stored_token(vault_services):
    """The walk selects its document columns by name, apart from the row loader."""
    services, test_dir = vault_services
    target = await _seed_at(services, test_dir, "target", 3)
    (test_dir / "source.md").write_text("# source\n\nBody.")
    created = _parse(
        await ingest_document(VAULT, "test/source.md", "markdown", predecessor_id=target["id"])
    )
    assert "error" not in created, created
    await _settled(services, created["id"])
    assert (await _patch(created["id"], title="Renamed"))["status"] == "success"

    outbound = _parse(await traverse(VAULT, start_id=created["id"], direction="outbound"))
    inbound = _parse(await traverse(VAULT, start_id=target["id"], direction="inbound"))

    # Three patches and the supersession itself.
    assert _tokens(outbound["nodes"]) == {target["id"]: "5"}
    assert _tokens(inbound["nodes"]) == {created["id"]: "2"}


@pytest.mark.parametrize("mode", ["semantic", "keyword", "deterministic"])
async def test_scored_and_section_hits_carry_the_stored_token(vault_services, mode):
    services, test_dir = vault_services
    doc = await _seed_at(services, test_dir, "found", 2)
    arguments = (
        {"document_id": doc["id"], "heading_path": "found"}
        if mode == "deterministic"
        else {"query": "found"}
    )

    body = await _search(mode=mode, **arguments)

    assert _tokens(body["results"]) == {doc["id"]: "3"}


async def test_a_filter_only_keyword_listing_carries_the_stored_token(vault_services):
    """``query="*"`` lists documents without a term search, on its own path."""
    services, test_dir = vault_services
    doc = await _seed_at(services, test_dir, "listed", 2)

    body = await _search(mode="keyword", query="*")

    assert _tokens(body["results"]) == {doc["id"]: "3"}


async def test_a_hit_admitted_by_its_metadata_carries_the_stored_token(vault_services):
    """Part of a title word matches the metadata search and no search term."""
    services, test_dir = vault_services
    doc = await _seed_at(services, test_dir, "admitted", 1)
    assert (await _patch(doc["id"], title="Zanzibar"))["status"] == "success"

    body = await _search(mode="keyword", query="anziba")

    assert _tokens(body["results"]) == {doc["id"]: "3"}


@pytest.mark.parametrize("response_mode", ["light", "full"])
async def test_pending_metadata_rows_carry_the_stored_token(vault_services, response_mode):
    """Confirming clears the queue, so the token is advanced by a lifecycle move."""
    services, test_dir = vault_services
    (test_dir / "pending.md").write_text("# pending\n\nBody.")
    created = _parse(await ingest_document(VAULT, "test/pending.md", "markdown", needs_review=True))
    await _settled(services, created["id"])
    await _by_lifecycle(services, test_dir, created["id"])
    expected = (await _read(created["id"]))["version_token"]
    assert expected != "1"

    page = _parse(await list_pending_metadata(VAULT, response_mode=response_mode))

    assert page["response_mode"] == response_mode
    assert _tokens(page["items"]) == {created["id"]: expected}


async def test_a_page_degraded_to_light_keeps_the_stored_token(vault_services, monkeypatch):
    """The degrade re-projects finished rows, a path of its own into the light shape."""
    services, test_dir = vault_services
    doc = await _seed_at(services, test_dir, "wide", 2)
    await services.ingestion_service.update_semantic_abstract(doc["id"], "word " * 2000)
    request = {"mode": "catalog", "include_abstracts": True}
    # Indented, as the runtime delivers a response and the budget measures it.
    full, light = [
        len(json.dumps(await _search(response_mode=depth, **request), indent=2))
        for depth in ("full", "light")
    ]
    assert full - light > 5000, "the abstract must separate the two sizes"
    monkeypatch.setenv("SAGE_MCP_INLINE_BUDGET_BYTES", str((full + light) // 2))

    body = await _search(**request)

    assert body["hints"]["reason"] == "catalog_response_degraded_to_light"
    assert _tokens(body["results"]) == {doc["id"]: "3"}


# ---------------------------------------------------------------------------
# No silent default, no per-row read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", [DocumentSummary, DocumentSummaryLight])
def test_a_summary_built_without_a_token_is_refused(model):
    """A default would let a projection that dropped the token report version one."""
    fields = {
        "id": "0a1b2c3d_summary",
        "title": "Summary",
        "lifecycle_status": "active",
        "source_type": "markdown",
    }
    if model is DocumentSummaryLight:
        fields["coverage_summary"] = {"attempt": 1, "complete": True}
    assert model(**fields, version_token="7").version_token == "7"
    with pytest.raises(ValidationError) as refused:
        model(**fields)
    assert [error["loc"] for error in refused.value.errors()] == [("version_token",)]


async def test_listing_reads_no_document_individually(vault_services, monkeypatch):
    """A page of three costs the store what a page of one does."""
    services, test_dir = vault_services
    for patches, name in enumerate(("first", "second", "third"), start=1):
        await _seed_at(services, test_dir, name, patches)

    store = services.graph_store
    calls: list[str] = []

    def counted(name):
        original = getattr(store, name)

        async def wrapper(*args, **kwargs):
            calls.append(name)
            return await original(*args, **kwargs)

        return wrapper

    for name in ("_fetch_rows", "_fetch_one", "_fetch_scalar"):
        monkeypatch.setattr(store, name, counted(name))

    costs = []
    for limit in (1, 3):
        calls.clear()
        body = await _search(mode="catalog", response_mode="light", limit=limit)
        assert len(_tokens(body["results"])) == limit
        costs.append(list(calls))

    assert "_fetch_rows" in costs[0], "the counter must see the listing query"
    assert costs[0] == costs[1]
