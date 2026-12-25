"""Optimistic-concurrency tests for `expected_head_version` on supersede.

Implements CAS-ADR-038 Primitive C. Covers the success path, stale
rejection, back-compat omission, parallel ingesters racing the same
predecessor, retry workflow, predecessor-active ordering, the
predecessor-required validator, error-envelope shape, and transport
round-trips on both FastMCP and FastAPI.

Mirrors the structure of `tests/sage/test_expected_version.py`
(Primitive B for scalar metadata writes). The defining test is T4:
two parallel ingests targeting the same predecessor with the same
`expected_head_version` — exactly one supersede lands and the chain
remains linear.
"""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar, copy_context
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from sage import mcp_server as _mcp
from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
)
from sage.api.errors import StaleChainHeadError
from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.mcp_init import SAGEServices
from sage.mcp_server import (
    get_document,
    ingest_document,
    traverse,
)
from sage.mcp_server import (
    update_metadata as _update_metadata_bulk,
)
from sage.models.schemas import Document, Edge
from tests.helpers.pipeline_wait import await_tool_idle, drain_vaults
from tests.sage.conftest import initialize_services_for_test


async def update_metadata(vault_id, document_id, **kwargs):
    """Singleton-shaped shim around the post-CAS-ADR-029 consolidated tool.

    Wraps the call as a length-1 ``items`` collection and unwraps the
    per-item result envelope back to a singleton-shape response so
    existing test assertions continue to apply.
    """
    dry_run = kwargs.pop("dry_run", False)
    item = {"document_id": document_id, **kwargs}
    result = await _update_metadata_bulk(vault_id=vault_id, items=[item], dry_run=dry_run)
    if isinstance(result, dict) and "error" in result and "results" not in result:
        return result
    if isinstance(result, dict) and result.get("results"):
        per = result["results"][0]
        if per.get("status") == "error":
            err = per.get("error") or {}
            return {
                "error": err.get("error"),
                "message": err.get("message"),
                "detail": err.get("detail"),
            }
        out = {"document": per.get("document"), "dry_run": dry_run}
        if "warnings" in per and per["warnings"]:
            out["warnings"] = per["warnings"]
        if "changes" in per:
            out["changes"] = per["changes"]
        return out
    return result


@pytest.fixture
async def vault_services(minimal_vault_config_dict, tmp_vault_dir):
    """Initialize SAGE services and register them in the MCP vault registry.

    Mirrors the fixture in `test_expected_version.py` so the new tests
    reuse the same MCP wire-path harness. Seeds a `test/` source
    directory; per-test source files are written under it by the
    individual tests as needed.
    """
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    async with initialize_services_for_test(
        config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    ) as services:
        _mcp._vaults["test_vault"] = services

        sources = tmp_vault_dir / "sources"
        test_dir = sources / "test"
        test_dir.mkdir(parents=True, exist_ok=True)

        try:
            yield services, test_dir
        finally:
            _mcp._vaults.pop("test_vault", None)


def _parse(result):
    """Parse a tool's result (dict or JSON string)."""
    if isinstance(result, dict):
        return result
    return json.loads(result)


async def _wait_terminal(services, doc_id: str) -> dict:
    """Wait until the document is settled and unclaimed, then return it.

    The version token does not move with pipeline work, so this gate is
    not what keeps a token valid; it keeps the background pipeline from
    interleaving with the chain writes a test makes and inspects.
    """

    async def fetch():
        return _parse(await get_document("test_vault", doc_id))

    return await await_tool_idle(
        fetch, doc_id, service=services.ingestion_service, attempts=150, delay=0.02
    )


async def _seed_chain_head(services, test_dir, name: str = "seed") -> dict:
    """Write a source file, ingest it, and return the terminal-state doc dict.

    Returns the parsed `get_document` payload, including a stable
    `version_token`, the chain-head version token.
    """
    src = test_dir / f"{name}.md"
    src.write_text(f"# {name}\n\nSeed content for {name}.")
    initial = _parse(await ingest_document("test_vault", f"test/{name}.md", "markdown"))
    assert "error" not in initial, f"seed ingest failed: {initial!r}"
    return await _wait_terminal(services, initial["id"])


async def _write_source(test_dir, name: str, body: str) -> str:
    """Write a unique source file under `test_dir/` and return its
    vault-relative path. Each call must use unique content so the
    duplicate-content guard does not pre-empt the supersede check.
    """
    src = test_dir / f"{name}.md"
    src.write_text(body)
    return f"test/{name}.md"


# ---------------------------------------------------------------------------
# T8: Error-envelope structural test
# ---------------------------------------------------------------------------


def test_t8_stale_chain_head_error_envelope_shape():
    """The public SAGEError surfaces with code `stale_chain_head`, status
    409, and a four-field detail payload (predecessor_id,
    expected_head_version, current_head_id, current_head_version).
    Mirror of `test_expected_version.py::test_t8_stale_read_error_envelope_shape`.
    """
    exc = StaleChainHeadError(
        predecessor_id="d1",
        expected_head_version="v_old",
        current_head_id="d1",
        current_head_version="v_new",
    )
    assert exc.code == "stale_chain_head"
    assert exc.status_code == 409
    assert exc.detail == {
        "predecessor_id": "d1",
        "expected_head_version": "v_old",
        "current_head_id": "d1",
        "current_head_version": "v_new",
    }


# ---------------------------------------------------------------------------
# T1, T3: Matching-version happy path and back-compat omission
# ---------------------------------------------------------------------------


async def test_t1_matching_expected_head_version_succeeds(vault_services):
    """Caller passes the current head's `version_token`; supersede succeeds.

    Linear chain: D1 → D2 (one supersedes edge inbound to D1, D1 archived).
    """
    services, test_dir = vault_services
    d1 = await _seed_chain_head(services, test_dir, "d1")
    v0 = d1["version_token"]

    new_source = await _write_source(test_dir, "d2", "# D2\n\nRevision of d1.")
    result = _parse(
        await ingest_document(
            "test_vault",
            new_source,
            "markdown",
            predecessor_id=d1["id"],
            expected_head_version=v0,
        )
    )
    assert "error" not in result, f"unexpected error: {result!r}"
    d2_id = result["id"]
    assert d2_id != d1["id"]

    # Predecessor must be archived.
    d1_after = _parse(await get_document("test_vault", d1["id"]))
    assert d1_after["lifecycle_status"] == "archived"

    # Exactly one inbound supersedes edge into D1, from D2.
    inbound = _parse(
        await traverse(
            "test_vault",
            start_id=d1["id"],
            edge_type="supersedes",
            direction="inbound",
            depth=1,
        )
    )
    edges = [n for n in inbound["nodes"] if n.get("edge")]
    assert len(edges) == 1, f"expected exactly one inbound supersedes edge; got {edges!r}"
    assert edges[0]["edge"]["source_id"] == d2_id
    assert edges[0]["edge"]["target_id"] == d1["id"]


async def test_t3_omitted_expected_head_version_preserves_back_compat(vault_services):
    """Omitting `expected_head_version` keeps the pre-Primitive-C contract.

    A supersede with `predecessor_id` and no `expected_head_version`
    must succeed without any version check. Regression guard for
    callers that have not adopted the contract.
    """
    services, test_dir = vault_services
    d1 = await _seed_chain_head(services, test_dir, "d1")

    new_source = await _write_source(test_dir, "d2", "# D2\n\nBack-compat path.")
    result = _parse(
        await ingest_document(
            "test_vault",
            new_source,
            "markdown",
            predecessor_id=d1["id"],
        )
    )
    assert "error" not in result, (
        f"omitted expected_head_version must succeed without check: {result!r}"
    )


# ---------------------------------------------------------------------------
# T2: Stale rejection (also surfaces the structured 409 envelope)
# ---------------------------------------------------------------------------


async def test_t2_stale_expected_head_version_returns_structured_409(vault_services):
    """A mismatched `expected_head_version` rejects with the structured
    `stale_chain_head` 409 envelope. No new document inserted, no
    supersedes edge created, predecessor remains active.
    """
    services, test_dir = vault_services
    d1 = await _seed_chain_head(services, test_dir, "d1")
    v0 = d1["version_token"]

    # Out-of-band advance: update_metadata bumps the predecessor's
    # version_token without superseding it. v0 is now stale.
    bumped = _parse(
        await update_metadata("test_vault", d1["id"], title="renamed", expected_version=v0)
    )
    assert "error" not in bumped
    v_current = bumped["document"]["version_token"]
    assert v_current != v0

    new_source = await _write_source(test_dir, "d2", "# D2\n\nShould not land.")
    result = _parse(
        await ingest_document(
            "test_vault",
            new_source,
            "markdown",
            predecessor_id=d1["id"],
            expected_head_version=v0,
        )
    )
    assert result["error"] == "stale_chain_head"
    assert result["detail"]["predecessor_id"] == d1["id"]
    assert result["detail"]["expected_head_version"] == v0
    assert result["detail"]["current_head_id"] == d1["id"]
    assert result["detail"]["current_head_version"] == v_current

    # State unchanged: D1 still active, no inbound supersedes edge.
    d1_after = _parse(await get_document("test_vault", d1["id"]))
    assert d1_after["lifecycle_status"] == "active"
    inbound = _parse(
        await traverse(
            "test_vault",
            start_id=d1["id"],
            edge_type="supersedes",
            direction="inbound",
            depth=1,
        )
    )
    edges = [n for n in inbound["nodes"] if n.get("edge")]
    assert edges == [], f"stale rejection must not create a supersedes edge; got {edges!r}"


# ---------------------------------------------------------------------------
# T4: Parallel-ingest race — exactly one writer lands; chain stays linear
# ---------------------------------------------------------------------------


# Which contender a store call belongs to, in whatever task the call runs.
_SIDE: ContextVar[str | None] = ContextVar("side", default=None)


async def _run_supersede_pair(
    head: dict,
    sources: dict[str, str],
    contenders: dict[asyncio.Task, str],
    first_at_insert: asyncio.Event | None = None,
) -> list[dict]:
    """Run both tool calls with bounded, structured cancellation on failure."""
    async with asyncio.timeout(15):
        async with asyncio.TaskGroup() as group:
            for side, source in sources.items():
                if side == "b" and first_at_insert is not None:
                    assert first_at_insert.is_set(), (
                        "second contender started before the first reached insertion"
                    )
                context = copy_context()
                context.run(_SIDE.set, side)
                task = group.create_task(
                    ingest_document(
                        "test_vault",
                        source,
                        "markdown",
                        predecessor_id=head["id"],
                        expected_head_version=head["version_token"],
                    ),
                    context=context,
                )
                contenders[task] = side
                if side == "a" and first_at_insert is not None:
                    await first_at_insert.wait()
    return [_parse(task.result()) for task in contenders]


async def _assert_single_successor(services: SAGEServices, head_id: str, winner_id: str) -> dict:
    """Check rows as well as edges, so an unlinked losing insert cannot hide."""
    await _wait_terminal(services, winner_id)
    documents, total = await services.graph_store.query_documents(default_exclude_failed=False)
    assert total == 2
    assert {doc.id for doc in documents} == {head_id, winner_id}
    by_id = {doc.id: doc for doc in documents}
    assert by_id[head_id].lifecycle_status == "archived"
    assert by_id[winner_id].lifecycle_status == "active"
    edges = await services.graph_store.get_edges_by_target(head_id, "supersedes")
    assert len(edges) == 1
    assert edges[0].source_id == winner_id
    assert edges[0].target_id == head_id
    return _parse(await get_document("test_vault", head_id))


async def _race_two_supersedes(
    services: SAGEServices,
    test_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict, str, dict]:
    """Race two supersedes of one head, both holding the same token.

    Both initial reads see the active predecessor before either writer
    commits, so the loser passes pre-validation and reaches the locked
    version check after the winner has superseded the predecessor.
    Returns the seeded head, the winner's id and the loser's parsed
    refusal.
    """
    head = await _seed_chain_head(services, test_dir)
    # Advance the head once, so its token differs from the one a fresh
    # successor starts at and a report of either is distinguishable.
    await services.graph_store.update_document(head["id"], {"title": "Advanced head"})
    head = _parse(await get_document("test_vault", head["id"]))
    sources = {
        "a": await _write_source(test_dir, "a", "# A\n\nFirst contender."),
        "b": await _write_source(test_dir, "b", "# B\n\nSecond contender."),
    }
    contenders = {}
    initial_reads = {}
    both_read = asyncio.Barrier(2)
    store = services.graph_store
    original_read = store.get_document
    original_insert = store.insert_with_supersede_atomic
    commits = []

    async def read(doc_id: str) -> Document | None:
        side = _SIDE.get()
        document = await original_read(doc_id)
        if doc_id == head["id"] and side is not None and side not in initial_reads:
            initial_reads[side] = (document.lifecycle_status, document.version_token)
            await both_read.wait()
            assert len(initial_reads) == 2, "initial read released before both contenders arrived"
        return document

    async def insert(
        new_doc: Document,
        predecessor_id: str,
        predecessor_updates: dict,
        edge: Edge,
        *,
        processing_stage: str | None = None,
        **options: bool,
    ) -> tuple[Document, Document]:
        # This observation is before the real transaction, not after its result.
        assert set(initial_reads) == set(contenders.values())
        result = await original_insert(
            new_doc,
            predecessor_id,
            predecessor_updates,
            edge,
            processing_stage=processing_stage,
            **options,
        )
        commits.append(result[0].id)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "get_document", read)
        patch.setattr(store, "insert_with_supersede_atomic", insert)
        parsed = await _run_supersede_pair(head, sources, contenders)

    assert len(initial_reads) == 2
    assert all(state == "active" for state, _ in initial_reads.values())
    assert len({version for _, version in initial_reads.values()}) == 1
    successes = [p for p in parsed if "error" not in p]
    stale = [p for p in parsed if p.get("error") == "stale_chain_head"]
    assert len(successes) == 1, parsed
    assert len(stale) == 1, parsed
    winner_id = successes[0]["id"]
    assert commits == [winner_id]
    head_post = await _assert_single_successor(services, head["id"], winner_id)
    assert head_post["version_token"] != head["version_token"]
    return head, winner_id, stale[0]


async def test_t4_parallel_same_version_one_wins_one_stale(
    vault_services: tuple[SAGEServices, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loser of a supersede race is told the chain's actual head.

    The predecessor it named has been superseded by the winner, so the
    refusal reports the winning successor's id and version rather than
    the archived predecessor's: the head a retry can supersede.
    """
    services, test_dir = vault_services
    head, winner_id, stale = await _race_two_supersedes(services, test_dir, monkeypatch)
    winner = _parse(await get_document("test_vault", winner_id))
    assert stale["detail"] == {
        "predecessor_id": head["id"],
        "expected_head_version": head["version_token"],
        "current_head_id": winner_id,
        "current_head_version": winner["version_token"],
    }


async def test_race_loser_retry_on_reported_head_succeeds(
    vault_services: tuple[SAGEServices, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rebasing onto the reported head and version lands the loser's revision."""
    services, test_dir = vault_services
    _head, winner_id, stale = await _race_two_supersedes(services, test_dir, monkeypatch)
    retry_src = await _write_source(test_dir, "b_retry", "# B retry\n\nRebased contender.")
    retry = _parse(
        await ingest_document(
            "test_vault",
            retry_src,
            "markdown",
            predecessor_id=stale["detail"]["current_head_id"],
            expected_head_version=stale["detail"]["current_head_version"],
        )
    )
    assert "error" not in retry, f"retry on the reported head must succeed: {retry!r}"
    await _wait_terminal(services, retry["id"])
    edges = await services.graph_store.get_edges_by_target(winner_id, "supersedes")
    assert [(e.source_id, e.target_id) for e in edges] == [(retry["id"], winner_id)]


async def test_parallel_late_predecessor_read_rejects_not_active(
    vault_services: tuple[SAGEServices, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contender whose initial read follows the commit fails lifecycle validation."""
    services, test_dir = vault_services
    head = await _seed_chain_head(services, test_dir)
    source = await _write_source(test_dir, "a", "# A\n\nWinning revision.")
    # The late request fails before source processing; a separate file is inert.
    sources = {"a": source, "b": source}
    contenders = {}
    first_at_insert = asyncio.Event()
    late_waiting = asyncio.Event()
    committed = asyncio.Event()
    late_reads = []
    ordering = []
    commits = []
    store = services.graph_store
    original_read = store.get_document
    original_insert = store.insert_with_supersede_atomic

    async def read(doc_id: str) -> Document | None:
        is_late = doc_id == head["id"] and _SIDE.get() == "b"
        if is_late and not late_reads:
            ordering.append("late_waiting")
            late_waiting.set()
            await committed.wait()
        document = await original_read(doc_id)
        if is_late:
            ordering.append("late_read")
            late_reads.append(document.lifecycle_status)
        return document

    async def insert(
        new_doc: Document,
        predecessor_id: str,
        predecessor_updates: dict,
        edge: Edge,
        *,
        processing_stage: str | None = None,
        **options: bool,
    ) -> tuple[Document, Document]:
        first_at_insert.set()
        await late_waiting.wait()
        assert late_waiting.is_set(), "commit started before the late contender arrived"
        result = await original_insert(
            new_doc,
            predecessor_id,
            predecessor_updates,
            edge,
            processing_stage=processing_stage,
            **options,
        )
        commits.append(result[0].id)
        ordering.append("committed")
        committed.set()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "get_document", read)
        patch.setattr(store, "insert_with_supersede_atomic", insert)
        winner, late = await _run_supersede_pair(head, sources, contenders, first_at_insert)

    assert "error" not in winner, winner
    assert late["error"] == "supersede_target_not_active", late
    assert late["detail"]["predecessor_id"] == head["id"]
    assert late["detail"]["current_state"] == "archived"
    # A second read would mean the late caller reached the locked version check.
    assert late_reads == ["archived"]
    assert ordering == ["late_waiting", "committed", "late_read"]
    assert commits == [winner["id"]]
    await _assert_single_successor(services, head["id"], winner["id"])


# ---------------------------------------------------------------------------
# T5: Retry-after-stale end-to-end
# ---------------------------------------------------------------------------


async def test_t5_retry_after_stale_succeeds_with_current_head(vault_services):
    """End-to-end recovery: stale supersede returns the current head's
    id and version in its detail; caller uses `current_head_version`
    directly (no refetch) to construct the retry call. The retry
    succeeds and the chain advances.

    Uses an out-of-band `update_metadata` bump for the version
    advance so the predecessor stays the chain head (still
    `lifecycle_status=active`) and the refusal names it. A racer that
    supersedes the predecessor instead is covered by the race tests
    above, where the refusal names the successor; T6 covers a caller
    whose first read already sees the archived predecessor.
    """
    services, test_dir = vault_services
    d1 = await _seed_chain_head(services, test_dir, "d1")
    v0 = d1["version_token"]

    # A racer bumps d1's version_token without superseding it.
    bumped = _parse(
        await update_metadata("test_vault", d1["id"], title="racer", expected_version=v0)
    )
    assert "error" not in bumped
    v_after_racer = bumped["document"]["version_token"]
    assert v_after_racer != v0

    # The original caller holds v0; their supersede is now stale.
    caller_src = await _write_source(test_dir, "caller", "# Caller\n\nFirst attempt.")
    stale = _parse(
        await ingest_document(
            "test_vault",
            caller_src,
            "markdown",
            predecessor_id=d1["id"],
            expected_head_version=v0,
        )
    )
    assert stale["error"] == "stale_chain_head"
    assert stale["detail"]["current_head_id"] == d1["id"]
    retry_token = stale["detail"]["current_head_version"]
    assert retry_token == v_after_racer

    # Use the envelope's retry token directly — no separate refetch.
    retry_src = await _write_source(test_dir, "caller_retry", "# Caller retry\n\nSecond attempt.")
    retry_result = _parse(
        await ingest_document(
            "test_vault",
            retry_src,
            "markdown",
            predecessor_id=d1["id"],
            expected_head_version=retry_token,
        )
    )
    assert "error" not in retry_result, f"retry must succeed: {retry_result!r}"

    # Chain advanced: D1 archived, exactly one inbound supersedes edge.
    d1_after = _parse(await get_document("test_vault", d1["id"]))
    assert d1_after["lifecycle_status"] == "archived"
    inbound = _parse(
        await traverse(
            "test_vault",
            start_id=d1["id"],
            edge_type="supersedes",
            direction="inbound",
            depth=1,
        )
    )
    edges = [n for n in inbound["nodes"] if n.get("edge")]
    assert len(edges) == 1
    assert edges[0]["edge"]["source_id"] == retry_result["id"]


# ---------------------------------------------------------------------------
# T6: Pre-validation ordering — archived predecessor surfaces the existing error
# ---------------------------------------------------------------------------


async def test_t6_archived_predecessor_surfaces_existing_supersede_target_not_active(
    vault_services,
):
    """When the predecessor is already archived at call time, the
    existing `supersede_target_not_active` 409 still fires (it is the
    first check, ordered before the version check). `expected_head_version`
    is *additive*: it does not replace the existing "predecessor must be
    active" guard. Regression guard for validation ordering.
    """
    services, test_dir = vault_services
    d1 = await _seed_chain_head(services, test_dir, "d1")
    v0 = d1["version_token"]

    # Out-of-band supersede: D1 → D2. D1 is now archived.
    advance_src = await _write_source(test_dir, "d2_advance", "# D2\n\nAdvance to archive d1.")
    advance = _parse(
        await ingest_document(
            "test_vault",
            advance_src,
            "markdown",
            predecessor_id=d1["id"],
            expected_head_version=v0,
        )
    )
    assert "error" not in advance

    # Caller still holds D1 as predecessor + the pre-archive version.
    late_src = await _write_source(test_dir, "late", "# Late\n\nLate-comer.")
    result = _parse(
        await ingest_document(
            "test_vault",
            late_src,
            "markdown",
            predecessor_id=d1["id"],
            expected_head_version=v0,
        )
    )
    assert result["error"] == "supersede_target_not_active", (
        f"expected supersede_target_not_active to fire before the version check; got {result!r}"
    )


# ---------------------------------------------------------------------------
# T7: `expected_head_version` without `predecessor_id` is a caller error
# ---------------------------------------------------------------------------


async def test_t7_expected_head_version_without_predecessor_id_is_400(vault_services):
    """A caller bug: supplying `expected_head_version` without a
    `predecessor_id` to anchor it has no defined meaning. Fail loud with
    a 400 rather than silently ignoring the parameter.
    """
    services, test_dir = vault_services
    bare_src = await _write_source(test_dir, "bare", "# Bare\n\nNo predecessor.")
    result = _parse(
        await ingest_document(
            "test_vault",
            bare_src,
            "markdown",
            expected_head_version="any-string",
        )
    )
    assert result.get("error") == "expected_head_version_requires_predecessor", (
        f"expected structured 400; got {result!r}"
    )


# ---------------------------------------------------------------------------
# T9: FastMCP wire-path round-trip for the stale_chain_head envelope
# ---------------------------------------------------------------------------


async def test_t9_fastmcp_wire_path_surfaces_stale_chain_head_envelope(vault_services):
    """Through the JSON-RPC dispatch (call_tool), a stale
    `expected_head_version` produces `{"error": "stale_chain_head",
    "message": ..., "detail": {...}}` on real MCP transport. Pins
    MCP/HTTP transport symmetry.
    """
    from mcp.types import TextContent

    services, test_dir = vault_services
    d1 = await _seed_chain_head(services, test_dir, "d1")
    v0 = d1["version_token"]

    bumped = _parse(
        await update_metadata("test_vault", d1["id"], title="advance", expected_version=v0)
    )
    v_current = bumped["document"]["version_token"]

    rpc_src = await _write_source(test_dir, "rpc", "# RPC\n\nMCP wire-path body.")
    response = await _mcp.mcp.call_tool(
        "ingest_document",
        {
            "vault_id": "test_vault",
            "source": rpc_src,
            "source_type": "markdown",
            "predecessor_id": d1["id"],
            "expected_head_version": v0,
        },
    )
    assert isinstance(response, list)
    assert len(response) == 1
    assert isinstance(response[0], TextContent)
    envelope = json.loads(response[0].text)
    assert envelope["error"] == "stale_chain_head"
    assert envelope["detail"]["predecessor_id"] == d1["id"]
    assert envelope["detail"]["expected_head_version"] == v0
    assert envelope["detail"]["current_head_id"] == d1["id"]
    assert envelope["detail"]["current_head_version"] == v_current


# ---------------------------------------------------------------------------
# T10: FastAPI / HTTP transport round-trip
# ---------------------------------------------------------------------------


@pytest.fixture
async def http_app(minimal_vault_config_dict, monkeypatch, tmp_vault_dir):
    """Boot the ASGI app and expose `(app, vault_id, test_dir)`.

    Mirrors the `seeded_http_app` fixture in `test_expected_version.py`
    but without a pre-seeded document — the ingest tests need to do
    their own seeding so the source file ends up on disk where the
    real ingestion service can read it.
    """
    monkeypatch.setenv("SAGE_TEST_STUB_PROVIDERS", "1")
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    await _initialize_services(
        app,
        config,
        content_store_factory=lambda _brain: StubContentStore(),
    )
    vault_id = config.vault.id

    sources = tmp_vault_dir / "sources"
    test_dir = sources / "test"
    test_dir.mkdir(parents=True, exist_ok=True)

    yield app, vault_id, test_dir

    try:
        await drain_vaults(app.state.vault_registry, [vault_id])
    finally:
        if vault_id in app.state.vault_registry:
            app.state.vault_registry[vault_id].close_timing()
            await app.state.vault_registry[vault_id].close_storage()
        _mcp._vaults.clear()


async def test_t10_http_post_stale_expected_head_version_returns_409_envelope(http_app):
    """POST /sage_vaults/{vault_id}/documents with stale
    `expected_head_version` returns 409 with the structured
    `ErrorResponse(code="stale_chain_head", message=..., detail={...})`
    body. Confirms the FastAPI `sage_error_handler` routes the new
    exception correctly.
    """
    app, vault_id, test_dir = http_app

    seed_src = test_dir / "seed.md"
    seed_src.write_text("# Seed\n\nHTTP-path seed body.")
    new_src = test_dir / "new.md"
    new_src.write_text("# New\n\nHTTP-path supersede body.")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        seeded = await client.post(
            f"/sage_vaults/{vault_id}/documents",
            json={"source": "test/seed.md", "source_type": "markdown"},
        )
        assert seeded.status_code == 201, seeded.text
        seeded_doc = seeded.json()["document"]
        d1_id = seeded_doc["id"]

        # Wait for the document to settle and release its claim, so the token
        # is stable and a later reabstract would not be rejected.
        async def _fetch_over_http():
            return (await client.get(f"/sage_vaults/{vault_id}/documents/{d1_id}")).json()

        current = await await_tool_idle(
            _fetch_over_http,
            d1_id,
            service=app.state.vault_registry[vault_id].ingestion_service,
            attempts=150,
            delay=0.02,
        )
        v0 = current["version_token"]

        # Out-of-band bump so v0 is stale. Post-CAS-ADR-029, the metadata
        # endpoint is POST /metadata with an items[] body.
        bump = await client.post(
            f"/sage_vaults/{vault_id}/metadata",
            json={"items": [{"document_id": d1_id, "title": "advance"}]},
        )
        assert bump.status_code == 200, bump.text
        bump_body = bump.json()
        assert bump_body["success_count"] == 1, bump_body
        v_current = bump_body["results"][0]["document"]["version_token"]
        assert v_current != v0

        response = await client.post(
            f"/sage_vaults/{vault_id}/documents",
            json={
                "source": "test/new.md",
                "source_type": "markdown",
                "predecessor_id": d1_id,
                "expected_head_version": v0,
            },
        )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "stale_chain_head"
    assert body["detail"]["predecessor_id"] == d1_id
    assert body["detail"]["expected_head_version"] == v0
    assert body["detail"]["current_head_id"] == d1_id
    assert body["detail"]["current_head_version"] == v_current


@pytest.mark.parametrize("surface", ["mcp", "rest"])
@pytest.mark.parametrize(
    "code", ["stale_chain_head", "supersedes_edge_exists", "supersession_cycle"]
)
async def test_forced_refusals_on_both_surfaces(http_app, surface, code):
    from tests.sage.test_retracts import _seed_supersedes_chain

    app, vault_id, test_dir = http_app
    services = app.state.vault_registry[vault_id]
    store = services.graph_store
    old = await _seed_chain_head(services, test_dir, "old")
    new = await _seed_chain_head(services, test_dir, "new")
    body = {
        "source": "test/new.md",
        "source_type": "markdown",
        "force": True,
        "predecessor_id": old["id"],
    }
    if code == "stale_chain_head":
        body["expected_head_version"] = "999"
    elif code == "supersedes_edge_exists":
        await _seed_supersedes_chain(store, [old["id"], new["id"]])
    else:
        await _seed_supersedes_chain(store, [new["id"], old["id"]])
    before = (await store.get_document(new["id"])).model_dump()
    if surface == "mcp":
        response = await _mcp.mcp.call_tool("ingest_document", {"vault_id": vault_id, **body})
        payload = json.loads(response[0].text)
        assert payload.get("error") == code
    else:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sage_vaults/{vault_id}/documents", json=body)
        assert response.status_code == 409
        payload = response.json()
        assert payload["code"] == code
    assert payload["detail"]["predecessor_id"] == old["id"]
    assert (await store.get_document(new["id"])).model_dump() == before
