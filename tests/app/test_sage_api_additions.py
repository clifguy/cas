"""Tests for SAGE API additions required by the CAS Application.

Covers TEST-APP-BE-001 through TEST-APP-BE-016:
  - Vault listing (BE-001, BE-002)
  - Vault statistics (BE-003 through BE-006)
  - Hash check (BE-007 through BE-009)
  - Staging edges (BE-010 through BE-013)
  - Pending metadata (BE-014, BE-015)
  - Pipeline status filter on discover (BE-016)
"""

import contextlib
import hashlib
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import sage.mcp_server as mcp
from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
)
from sage.api.errors import InvalidParameterError
from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType, PipelineStatus, RationaleKind, ResolutionPolicy, SourceType
from sage.models.schemas import Document, LinkRequest, StagingEdge
from sage.services.edge_inference_rules import InferenceVocabulary
from sage.storage.edge_provenance import RATIONALE_PREFIX_TO_KIND
from tests.helpers.pipeline_wait import drain_vaults
from tests.sage.conftest import initialize_services_for_test

_DOC_ID_RE = re.compile(r"^[0-9a-f]{8}_[a-z0-9_]+$")


def _id(name: str) -> str:
    """Translate a short test name to a shape-conformant document ID.

    The ID validator in sage/models/schemas.py requires the pattern
    ^[0-9a-f]{8}_[a-z0-9_]+$. Test fixtures use short readable names
    like "doc-1"; this helper wraps them so the values still construct
    valid Document instances. Idempotent: an already-canonical id
    passes through unchanged.
    """
    if _DOC_ID_RE.fullmatch(name):
        return name
    slug = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "n"
    return f"{hashlib.sha256(name.encode()).hexdigest()[:8]}_{slug}"


_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _sha(name: str) -> str:
    """Deterministic canonical Sha256 from a short test name.

    The Sha256Str validator requires `^sha256:[0-9a-f]{64}$`. Test
    fixtures historically used short readable strings like
    f"hash_{doc_id}" or "sha256:abc"; this helper maps any such
    name to a stable canonical Sha256. Idempotent.
    """
    if _SHA256_RE.fullmatch(name):
        return name
    return "sha256:" + hashlib.sha256(f"sage-test-hash:{name}".encode()).hexdigest()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_vault_config_dict(tmp_path, vault_id: str, vault_name: str):
    """Create a minimal vault config dict for a given vault_id."""
    brain_dir = tmp_path / vault_id / "brain"
    brain_dir.mkdir(parents=True, exist_ok=True)
    sources_dir = tmp_path / vault_id / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    return {
        "vault": {
            "id": vault_id,
            "name": vault_name,
            "description": f"Test vault: {vault_name}",
            "owner": "testuser",
            "storage_root": str(sources_dir),
            "brain_root": str(brain_dir),
            "visibility": "personal",
        },
        "document_types": {
            "doc_types": [
                {"value": "note", "label": "Note"},
                {"value": "spec", "label": "Specification"},
            ],
        },
        "lifecycle": {
            "base_states_required": True,
            "states": [
                {"value": "active", "label": "Active"},
                {"value": "completed", "label": "Completed"},
                {"value": "archived", "label": "Archived", "is_terminal": True},
                {"value": "relocated", "label": "Relocated", "is_terminal": True},
            ],
            "transitions": [
                {"from_state": "(new)", "action": "ingest", "to_state": "active"},
                {
                    "from_state": "active",
                    "action": "supersede",
                    "to_state": "archived",
                    "creates_edge": "supersedes",
                },
                {"from_state": "active", "action": "complete", "to_state": "completed"},
                {"from_state": "active", "action": "archive", "to_state": "archived"},
                {"from_state": "completed", "action": "archive", "to_state": "archived"},
                {"from_state": "archived", "action": "reactivate", "to_state": "active"},
                {"from_state": "active", "action": "relocate", "to_state": "relocated"},
            ],
        },
        "metadata_extraction": {},
        "edge_inference": {
            "tier_assignments": [
                {
                    "edge_type": "supersedes",
                    "tier": 1,
                    "inference_rules": [{"method": "version_chain"}],
                },
            ],
        },
    }


def _make_document(
    doc_id: str,
    title: str = "Test Doc",
    source_hash: str | None = None,
    pipeline_status: PipelineStatus = PipelineStatus.PROJECTION_COMPLETE,
    doc_type: str | None = None,
    lifecycle_status: str = "active",
    metadata_confirmed: bool = False,
    pipeline_error: str | None = None,
) -> Document:
    """Create a Document model for testing.

    `doc_id` is wrapped with `_id()` so callers can pass short readable
    names like "doc-1"; the helper returns a shape-conformant
    DocumentIdStr.
    """
    now = datetime.now(timezone.utc)
    canonical_id = _id(doc_id)
    return Document(
        id=canonical_id,
        title=title,
        source_type=SourceType.MARKDOWN,
        source_path=f"test/{doc_id}.md",
        lifecycle_status=lifecycle_status,
        source_content_hash=_sha(source_hash) if source_hash else _sha(doc_id),
        adapter_version="1.0.0",
        created_by="testuser",
        created_at=now,
        last_modified_by="testuser",
        updated_at=now,
        pipeline_status=pipeline_status,
        pipeline_error=pipeline_error,
        doc_type=doc_type,
        metadata_confirmed=metadata_confirmed,
    )


def _eid(name: str) -> str:
    """Deterministic canonical-UUID edge id derived from a short test name."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"sage-test-edge:{name}"))


_STG_1 = _eid("stg-1")
_STG_H1 = _eid("stg-h1")
_STG_H2 = _eid("stg-h2")
_STG_010 = _eid("staging-010")
_STG_001 = _eid("staging-001")
_STG_002 = _eid("staging-002")
_GONE_001 = _eid("gone-001")


def _make_staging_edge(
    edge_id: str,
    source_id: str,
    target_id: str,
    edge_type: EdgeType = EdgeType.COVERS,
    evidence: str = "Test inference evidence",
) -> StagingEdge:
    """Create a StagingEdge model for testing.

    `source_id` and `target_id` are wrapped with `_id()` so callers can
    pass the same short readable names they hand to `_make_document`.
    """
    return StagingEdge(
        id=edge_id,
        source_id=_id(source_id),
        target_id=_id(target_id),
        edge_type=edge_type,
        inference_evidence=evidence,
        confidence_tier=2,
        created_at=datetime.now(timezone.utc),
    )


@pytest.fixture
async def multi_vault_app(tmp_path):
    """App with two vaults registered in the canonical registry."""
    config1 = VaultConfig.model_validate(
        _make_vault_config_dict(tmp_path, "example_vault", "Example Portfolio")
    )
    config2 = VaultConfig.model_validate(
        _make_vault_config_dict(tmp_path, "personal_notes", "Personal Notes")
    )
    app = create_app(configs=[config1, config2])

    from sage.app import _ensure_registry_service

    registry_service = _ensure_registry_service(app)
    async with contextlib.AsyncExitStack() as stack:
        for cfg in [config1, config2]:
            services = await stack.enter_async_context(
                initialize_services_for_test(
                    cfg,
                    content_store=StubContentStore(),
                    embedding_provider=StubEmbeddingProvider(),
                    abstraction_provider=StubAbstractionProvider(),
                    registry_service=registry_service,
                )
            )
            app.state.vault_registry[cfg.vault.id] = services
        yield app


@pytest.fixture
async def empty_vault_app(tmp_path):
    """App with no vaults configured."""
    app = create_app()
    from sage.app import _ensure_registry_service

    _ensure_registry_service(app)
    yield app


@pytest.fixture
async def single_vault_app(tmp_path):
    """App with one vault containing test data."""
    config = VaultConfig.model_validate(
        _make_vault_config_dict(tmp_path, "example_vault", "Example Portfolio")
    )
    app = create_app(config=config)
    await _initialize_services(
        app,
        config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    )

    # Create a source file for ingestion tests
    sources = Path(config.vault.storage_root)
    test_dir = sources / "test"
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "sample.md").write_text("# Sample\n\nSample content.")

    yield app

    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


@pytest.fixture
async def multi_client(multi_vault_app):
    transport = ASGITransport(app=multi_vault_app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def custom_terminal_state_app(tmp_path):
    """App whose one vault declares a terminal state other than `archived`.

    Mirrors the shape a domain vault reaches for when a document is
    frozen by something that is not supersession -- a filing, say -- and
    is the only fixture here whose terminal set is not the base
    lifecycle's. It stands alone rather than joining ``multi_vault_app``
    because that fixture's vault listing is under assertion (exactly two
    entries), so a third vault there would fail a test that has nothing
    to do with lifecycle.

    The vault declares **two** custom states, and the pair is what makes
    the fixture discriminating. Both names are per-run nonces and only
    one is terminal.

    The nonce closes the exclusion-side rival: a service that skipped
    the config and carried a literal tuple of the state names this suite
    happens to use would satisfy a fixed name, and no literal can match
    a name generated at run time.

    The non-terminal twin closes the other side, which a nonce alone
    leaves open. Every state in the base lifecycle is either terminal or
    one of `active`/`completed`, so a service excluding "every declared
    state that is not active or completed" -- reading the state list but
    never `is_terminal` -- agrees with the correct implementation on all
    of them. A declared, non-terminal, non-base state is the only shape
    the two disagree on.
    """
    terminal_state = f"frozen_{uuid.uuid4().hex[:8]}"
    open_state = f"pending_{uuid.uuid4().hex[:8]}"
    config_dict = _make_vault_config_dict(tmp_path, "filing_vault", "Filing Vault")
    config_dict["lifecycle"]["states"].extend(
        [
            {"value": terminal_state, "label": "Frozen", "is_terminal": True},
            {"value": open_state, "label": "Pending", "is_terminal": False},
        ]
    )
    config_dict["lifecycle"]["transitions"].extend(
        [
            {"from_state": "active", "action": "freeze", "to_state": terminal_state},
            {"from_state": "active", "action": "hold", "to_state": open_state},
            {"from_state": open_state, "action": "activate", "to_state": "active"},
        ]
    )
    config = VaultConfig.model_validate(config_dict)
    app = create_app(configs=[config])

    from sage.app import _ensure_registry_service

    registry_service = _ensure_registry_service(app)
    async with contextlib.AsyncExitStack() as stack:
        services = await stack.enter_async_context(
            initialize_services_for_test(
                config,
                content_store=StubContentStore(),
                embedding_provider=StubEmbeddingProvider(),
                abstraction_provider=StubAbstractionProvider(),
                registry_service=registry_service,
            )
        )
        app.state.vault_registry[config.vault.id] = services
        # The tests read the nonces back rather than restating them, so
        # each name exists in exactly one place.
        app.state.terminal_state_under_test = terminal_state
        app.state.open_state_under_test = open_state
        yield app


@pytest.fixture
async def custom_terminal_state_client(custom_terminal_state_app):
    transport = ASGITransport(app=custom_terminal_state_app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def empty_client(empty_vault_app):
    transport = ASGITransport(app=empty_vault_app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def client(single_vault_app):
    transport = ASGITransport(app=single_vault_app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------------------
# 1. Vault Listing (BE-001, BE-002)
# ---------------------------------------------------------------------------


class TestVaultListing:
    async def test_be_001_list_configured_vaults(self, multi_client):
        """GET /sage_vaults returns list of configured vaults."""
        resp = await multi_client.get("/sage_vaults")
        assert resp.status_code == 200
        body = resp.json()
        vaults = body["vaults"]
        assert isinstance(vaults, list)
        assert len(vaults) == 2
        assert body["count"] == 2
        ids = {v["id"] for v in vaults}
        assert ids == {"example_vault", "personal_notes"}
        for v in vaults:
            assert "id" in v
            assert "name" in v
            assert "description" in v
            assert isinstance(v["document_count"], int)
            assert "storage_root" not in v

    async def test_be_002_empty_vaults_returns_empty_array(self, empty_client):
        """GET /sage_vaults returns an empty vault list when no vaults configured."""
        resp = await empty_client.get("/sage_vaults")
        assert resp.status_code == 200
        body = resp.json()
        assert body["vaults"] == []
        assert body["count"] == 0


# ---------------------------------------------------------------------------
# 2. Vault Statistics (BE-003 through BE-006)
# ---------------------------------------------------------------------------


class TestVaultStatistics:
    async def test_be_003_stats_returns_all_fields(self, multi_vault_app, multi_client):
        """GET /sage_vaults/{vault_id}/stats returns all ten statistics."""
        # Insert test data
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        doc1 = _make_document("doc-1", doc_type="note")
        doc2 = _make_document(
            "doc-2",
            doc_type="spec",
            pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
        )
        await gs.insert_document(doc1)
        await gs.insert_document(doc2)

        from sage.models.schemas import Edge

        edge = Edge(
            id=str(uuid.uuid4()),
            source_id=_id("doc-1"),
            target_id=_id("doc-2"),
            edge_type=EdgeType.REFERENCES,
            created_at=datetime.now(timezone.utc),
        )
        await gs.insert_edge(edge)

        staging = _make_staging_edge(_STG_1, "doc-1", "doc-2")
        await gs.insert_staging_edge(staging)

        resp = await multi_client.get("/sage_vaults/example_vault/stats")
        assert resp.status_code == 200
        body = resp.json()

        assert body["total_documents"] == 2
        assert isinstance(body["by_lifecycle_status"], dict)
        assert isinstance(body["by_doc_type"], dict)
        assert isinstance(body["by_source_type"], dict)
        assert body["total_edges"] == 1
        assert isinstance(body["by_edge_type"], dict)
        assert body["staging_edge_count"] == 1
        assert isinstance(body["content_store_size_bytes"], int)
        assert isinstance(body["content_store_row_count"], int)
        assert body["content_store_row_count"] >= 0
        assert isinstance(body["content_store_version_count"], int)
        assert body["content_store_version_count"] >= 0
        assert isinstance(body["graph_store_size_bytes"], int)
        assert body["last_ingestion_at"] is not None

    async def test_be_004_stats_includes_health_indicators(self, multi_vault_app, multi_client):
        """Stats response includes health indicator counts."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        # Documents in various states
        doc_ok = _make_document(
            "doc-ok",
            pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
            metadata_confirmed=True,
        )
        doc_pending = _make_document(
            "doc-pending",
            pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
            metadata_confirmed=False,
        )
        doc_failed = _make_document(
            "doc-failed",
            pipeline_status=PipelineStatus.FAILED,
            pipeline_error="adapter crash",
        )
        doc_deferred = _make_document(
            "doc-deferred",
            pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
        )
        for d in [doc_ok, doc_pending, doc_failed, doc_deferred]:
            await gs.insert_document(d)

        staging = _make_staging_edge(_STG_H1, "doc-ok", "doc-pending")
        await gs.insert_staging_edge(staging)

        resp = await multi_client.get("/sage_vaults/example_vault/stats")
        assert resp.status_code == 200
        health = resp.json()["health"]

        assert health["pending_metadata_count"] >= 1
        assert health["pending_edge_count"] == 1
        assert health["deferred_abstract_count"] == 1
        assert health["failed_ingestion_count"] == 1

    async def test_be_005_stats_empty_vault(self, multi_client):
        """Stats for empty vault returns zero counts."""
        resp = await multi_client.get("/sage_vaults/personal_notes/stats")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_documents"] == 0
        assert body["total_edges"] == 0
        assert body["staging_edge_count"] == 0
        assert body["content_store_row_count"] == 0
        assert body["last_ingestion_at"] is None
        assert body["by_lifecycle_status"] == {}
        assert body["by_doc_type"] == {}

    async def test_be_006_stats_nonexistent_vault(self, multi_client):
        """Stats for non-existent vault returns 404."""
        resp = await multi_client.get("/sage_vaults/nonexistent/stats")
        assert resp.status_code == 404

    async def test_health_indicators_exclude_terminal_lifecycle_docs(
        self, multi_vault_app, multi_client
    ):
        """The doc-scoped health indicators are an operator worklist.

        Remediating a document in a terminal lifecycle state is not work
        an operator needs to take up, so counting it reports outstanding
        work that has in fact been resolved -- the surfacing case being
        a scanned PDF stranded at `abstraction_skipped` long after a
        text-bearing replacement superseded it into `archived` and got a
        real abstract. The exclusion says nothing about what the system
        will touch: the automatic re-abstraction paths are lifecycle-
        blind and reach such a document anyway.

        All four doc-scoped counters are covered, each with its own
        active/terminal pair, so a filter applied to some and not others
        fails rather than passing on the strength of its neighbours.

        `metadata_confirmed=True` on the six documents that are not the
        pending-metadata pair isolates each counter; unconfirmed is the
        default, so without it every document would also land in
        `pending_metadata_count` and the isolation would be lost.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        docs = [
            _make_document(
                "active-deferred",
                pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                metadata_confirmed=True,
            ),
            _make_document(
                "active-failed",
                pipeline_status=PipelineStatus.FAILED,
                pipeline_error="adapter crash",
                metadata_confirmed=True,
            ),
            _make_document(
                "active-interrupted",
                pipeline_status=PipelineStatus.ABSTRACTION_INTERRUPTED,
                metadata_confirmed=True,
            ),
            _make_document(
                "active-pending-meta",
                pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
                metadata_confirmed=False,
            ),
            _make_document(
                "archived-deferred",
                pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                lifecycle_status="archived",
                metadata_confirmed=True,
            ),
            _make_document(
                "archived-failed",
                pipeline_status=PipelineStatus.FAILED,
                pipeline_error="adapter crash",
                lifecycle_status="archived",
                metadata_confirmed=True,
            ),
            _make_document(
                "archived-interrupted",
                pipeline_status=PipelineStatus.ABSTRACTION_INTERRUPTED,
                lifecycle_status="archived",
                metadata_confirmed=True,
            ),
            _make_document(
                "archived-pending-meta",
                pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
                lifecycle_status="archived",
                metadata_confirmed=False,
            ),
        ]
        for d in docs:
            await gs.insert_document(d)

        resp = await multi_client.get("/sage_vaults/example_vault/stats")
        assert resp.status_code == 200
        body = resp.json()
        health = body["health"]

        assert health["deferred_abstract_count"] == 1
        assert health["failed_ingestion_count"] == 1
        assert health["interrupted_abstract_count"] == 1
        assert health["pending_metadata_count"] == 1

        # The archived half is present in the vault and merely excluded
        # from the actionable counts -- not absent, and not deleted.
        assert body["by_lifecycle_status"]["archived"] == 4
        assert body["by_lifecycle_status"]["active"] == 4

    async def test_terminal_lifecycle_exclusion_is_not_an_active_only_filter(
        self, multi_vault_app, multi_client
    ):
        """`completed` is not terminal in the base lifecycle, and counts.

        Separating two implementations that agree on every document in
        the sibling test above: excluding the terminal states, and
        counting only `active`. Both drop an `archived` document, so
        that test cannot tell them apart. A `completed` document can:
        work on it is done in the sense that no successor replaced it,
        but the lifecycle permits a transition out, and a deferred
        abstract on it is still an abstract someone may want.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        for doc_id, lifecycle in [
            ("active-skipped", "active"),
            ("completed-skipped", "completed"),
            ("archived-skipped", "archived"),
        ]:
            await gs.insert_document(
                _make_document(
                    doc_id,
                    pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                    lifecycle_status=lifecycle,
                    metadata_confirmed=True,
                )
            )

        resp = await multi_client.get("/sage_vaults/example_vault/stats")
        assert resp.status_code == 200
        assert resp.json()["health"]["deferred_abstract_count"] == 2

    async def test_pending_edge_count_is_not_lifecycle_filtered(
        self, multi_vault_app, multi_client
    ):
        """`pending_edge_count` is deliberately left unfiltered.

        The divergence is not an oversight: a staging edge is not
        doc-scoped and carries no lifecycle of its own, so there is no
        terminal state to exclude it by. An edge awaiting review is
        awaiting review whatever its endpoints have since become, and
        dismissing it is the only thing that clears it.

        The archived endpoint is under assertion twice over -- excluded
        from `deferred_abstract_count`, which proves the filter was
        active in this very response, and still counted in
        `pending_edge_count`, which is the divergence itself. Without
        the first assertion this test would pass against an
        implementation that filters nothing at all.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        await gs.insert_document(
            _make_document(
                "edge-source",
                pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                lifecycle_status="archived",
                metadata_confirmed=True,
            )
        )
        await gs.insert_document(
            _make_document(
                "edge-target",
                lifecycle_status="archived",
                metadata_confirmed=True,
            )
        )
        await gs.insert_staging_edge(_make_staging_edge(_STG_H2, "edge-source", "edge-target"))

        resp = await multi_client.get("/sage_vaults/example_vault/stats")
        assert resp.status_code == 200
        body = resp.json()

        assert body["health"]["deferred_abstract_count"] == 0
        assert body["health"]["pending_edge_count"] == 1
        assert body["health"]["pending_edge_count"] == body["staging_edge_count"]

    async def test_terminal_exclusion_is_derived_from_vault_config(
        self, custom_terminal_state_app, custom_terminal_state_client
    ):
        """The excluded set comes from the vault's own declared states.

        `filing_vault` declares a second terminal state alongside
        `archived`, so a document frozen into it is excluded on the same
        footing as one retired by a supersession -- without SAGE having
        been told that state exists.

        Anti-coincidental-pass, in three parts, because the obvious two
        leave a rival standing.

        This is the only test in this file whose terminal document is
        not `archived`, so an implementation carrying a hardcoded
        `("archived",)` satisfies every sibling test and fails this one.
        The state's name is a per-run nonce, so a literal naming both
        states this suite uses fails too.

        Neither of those reaches a service that reads the declared state
        list but never consults `is_terminal` -- excluding, say, every
        state that is not `active` or `completed`. In the base lifecycle
        that rival is indistinguishable from the correct one, because
        every base state is either terminal or one of those two. The
        held document is what separates them: its state is declared,
        non-terminal, and not a base state, so it must be *counted*, and
        the rival drops it.
        """
        services = custom_terminal_state_app.state.vault_registry["filing_vault"]
        gs = services.graph_store
        terminal_state = custom_terminal_state_app.state.terminal_state_under_test
        open_state = custom_terminal_state_app.state.open_state_under_test

        for doc_id, lifecycle in [
            ("still-open", "active"),
            ("held", open_state),
            ("frozen", terminal_state),
        ]:
            await gs.insert_document(
                _make_document(
                    doc_id,
                    pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                    lifecycle_status=lifecycle,
                    metadata_confirmed=True,
                )
            )

        resp = await custom_terminal_state_client.get("/sage_vaults/filing_vault/stats")
        assert resp.status_code == 200
        body = resp.json()

        # The active and held documents count; only the frozen one is excluded.
        assert body["health"]["deferred_abstract_count"] == 2
        assert body["by_lifecycle_status"][terminal_state] == 1
        assert body["by_lifecycle_status"][open_state] == 1


# ---------------------------------------------------------------------------
# 3. Hash Check (BE-007 through BE-009)
# ---------------------------------------------------------------------------


class TestHashCheck:
    async def test_be_007_hash_check_returns_matches(self, multi_vault_app, multi_client):
        """POST hash-check returns matches with document IDs."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        DOC1_ID = "dddddddd_doc_001"
        DOC3_ID = "dddddddd_doc_003"
        HASH_DOC1 = "sha256:" + "a" * 64
        HASH_UNKNOWN = "sha256:" + "f" * 64
        HASH_DOC3 = "sha256:" + "b" * 64

        doc1 = _make_document(DOC1_ID, source_hash=HASH_DOC1)
        doc3 = _make_document(DOC3_ID, source_hash=HASH_DOC3)
        await gs.insert_document(doc1)
        await gs.insert_document(doc3)

        resp = await multi_client.post(
            "/sage_vaults/example_vault/hash-check",
            json={
                "hashes": [
                    HASH_DOC1,
                    HASH_UNKNOWN,
                    HASH_DOC3,
                ]
            },
        )
        assert resp.status_code == 200
        body = resp.json()["matches"]

        assert set(body) == {HASH_DOC1, HASH_UNKNOWN, HASH_DOC3}
        assert body[HASH_DOC1]["exists"] is True
        assert body[HASH_DOC1]["document_id"] == DOC1_ID
        assert body[HASH_UNKNOWN]["exists"] is False
        assert body[HASH_UNKNOWN].get("document_id") is None
        assert body[HASH_DOC3]["exists"] is True
        assert body[HASH_DOC3]["document_id"] == DOC3_ID

    async def test_be_008_hash_check_empty_array(self, multi_client):
        """Hash check with empty array returns empty result."""
        resp = await multi_client.post(
            "/sage_vaults/example_vault/hash-check",
            json={"hashes": []},
        )
        assert resp.status_code == 200
        assert resp.json()["matches"] == {}

    async def test_be_009_hash_check_nonexistent_vault(self, multi_client):
        """Hash check against non-existent vault returns 404."""
        resp = await multi_client.post(
            "/sage_vaults/nonexistent/hash-check",
            json={"hashes": ["sha256:x"]},
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 4. Staging Edges (BE-010 through BE-013)
# ---------------------------------------------------------------------------


class TestStagingEdges:
    @pytest.mark.parametrize(
        ("source", "target", "edge_type", "allowed"),
        [
            ("new", "middle", EdgeType.SUPERSEDES, True),
            ("middle", "old", EdgeType.SUPERSEDES, True),
            ("middle", "new", EdgeType.SUPERSEDES, False),
            ("new", "old", EdgeType.SUPERSEDES, False),
            ("old", "middle", EdgeType.SUPERSEDES, False),
            ("new", "middle", EdgeType.MERGED_FROM, False),
        ],
        ids=["extension", "replay", "second-parent", "second-child", "cycle", "merge"],
    )
    async def test_staged_lineage_preserves_curated_history(
        self, multi_vault_app, source, target, edge_type, allowed
    ):
        services = multi_vault_app.state.vault_registry["example_vault"]
        store = services.graph_store
        for name in ("old", "middle", "new"):
            await store.insert_document(_make_document(name))
        curated, _ = await services.graph_ops_service._create_edge(
            LinkRequest(
                source_id=_id("middle"),
                target_id=_id("old"),
                edge_type=EdgeType.SUPERSEDES,
                rationale="Curated",
            )
        )
        candidate = _make_staging_edge(
            _STG_001, source, target, edge_type, "[version_chain] review"
        )
        await store.insert_staging_edge(candidate)
        confirm = services.staging_edges_service.confirm_staging_edge
        if allowed:
            result = await confirm(candidate.id)
            stored = await store.get_edge(result.production_edge_id)
            assert (stored.source_id, stored.target_id) == (
                candidate.source_id,
                candidate.target_id,
            )
            assert await store.list_staging_edges() == []
        else:
            with pytest.raises(InvalidParameterError, match=edge_type.value):
                await confirm(candidate.id)
            assert await store.list_staging_edges() == [candidate]
            assert (
                await store.find_edge_by_natural_key(
                    candidate.source_id, candidate.target_id, edge_type.value
                )
                is None
            )
        assert await store.get_edge(curated.id) == curated

    async def test_confirmation_uses_each_initialized_vault_policy(self, tmp_path):
        candidate = _make_staging_edge(_STG_001, "source", "target")
        async with contextlib.AsyncExitStack() as stack:
            vaults = {}
            for name, policies in (
                ("declared", {EdgeType.COVERS: ResolutionPolicy.TRANSITIVE_SOURCE}),
                ("undeclared", {}),
            ):
                config = VaultConfig.model_validate(_make_vault_config_dict(tmp_path, name, name))
                services = await stack.enter_async_context(
                    initialize_services_for_test(
                        config,
                        inference_vocabulary=InferenceVocabulary(EdgeTypeRegistry(policies)),
                    )
                )
                for endpoint in ("source", "target"):
                    await services.graph_store.insert_document(_make_document(endpoint))
                await services.graph_store.insert_staging_edge(candidate)
                vaults[name] = services

            allowed = vaults["declared"]
            denied = vaults["undeclared"]
            with pytest.raises(InvalidParameterError, match="covers"):
                await denied.staging_edges_service.confirm_staging_edge(candidate.id)
            result = await allowed.staging_edges_service.confirm_staging_edge(candidate.id)
            edge = await allowed.graph_store.get_edge(result.production_edge_id)
            assert edge.resolution_policy == ResolutionPolicy.TRANSITIVE_SOURCE
            assert edge.source_valid_from_version == candidate.source_id
            assert edge.target_valid_from_version is None
            assert await allowed.graph_store.list_staging_edges() == []
            assert await denied.graph_store.list_staging_edges() == [candidate]
            assert await denied.graph_store.get_edges_by_source(candidate.source_id) == []

    async def test_unwritable_candidate_survives_rest_and_mcp_confirmation(
        self, multi_vault_app, multi_client
    ):
        services = multi_vault_app.state.vault_registry["example_vault"]
        store = services.graph_store
        for name in ("source", "target"):
            await store.insert_document(_make_document(name))
        candidate = _make_staging_edge(_STG_001, "source", "target", EdgeType.SYNC_TARGET)
        await store.insert_staging_edge(candidate)

        path = f"/sage_vaults/example_vault/staging-edges/{candidate.id}"
        current = await multi_client.post(path, json={"action": "confirm"})
        legacy = await multi_client.post(f"{path}/confirm")
        tool = await mcp.update_staging_edge("example_vault", candidate.id, "confirm")
        assert current.status_code == legacy.status_code == 422
        assert (
            current.json()["code"] == legacy.json()["code"] == tool["error"] == "invalid_parameter"
        )
        for refusal in (current.json(), legacy.json(), tool):
            assert refusal["detail"]["parameter"] == "edge_id"
            assert refusal["detail"]["value"] == candidate.id
            assert "sync_target" in refusal["detail"]["constraint"]
        assert await store.get_staging_edge(candidate.id) == candidate
        assert await store.get_edges_by_source(candidate.source_id) == []

    async def test_be_010_list_staging_edges(self, multi_vault_app, multi_client):
        """GET staging-edges lists Tier 2 staging edges."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        doc1 = _make_document("doc-s1")
        doc2 = _make_document("doc-s2")
        await gs.insert_document(doc1)
        await gs.insert_document(doc2)

        stg = _make_staging_edge(
            _STG_010,
            "doc-s1",
            "doc-s2",
            EdgeType.COVERS,
            "Status report mentions CD-04 report code",
        )
        await gs.insert_staging_edge(stg)

        resp = await multi_client.get("/sage_vaults/example_vault/staging-edges")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body["items"], list)
        assert len(body["items"]) >= 1
        assert body["count"] == len(body["items"])

        edge = body["items"][0]
        assert "id" in edge
        assert "source_id" in edge
        assert "target_id" in edge
        assert "edge_type" in edge
        assert "inference_evidence" in edge
        assert "confidence_tier" in edge
        assert "created_at" in edge

    async def test_be_011_confirm_staging_edge(self, multi_vault_app, multi_client):
        """POST confirm moves staging edge to production."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        doc1 = _make_document("doc-c1")
        doc2 = _make_document("doc-c2")
        await gs.insert_document(doc1)
        await gs.insert_document(doc2)

        stg = _make_staging_edge(_STG_001, "doc-c1", "doc-c2")
        await gs.insert_staging_edge(stg)

        resp = await multi_client.post(
            f"/sage_vaults/example_vault/staging-edges/{_STG_001}/confirm"
        )
        assert resp.status_code == 200

        # Staging edge should be gone
        remaining = await gs.list_staging_edges()
        staging_ids = [e.id for e in remaining]
        assert _STG_001 not in staging_ids

        # Production edge should exist
        prod_edges = await gs.get_edges_by_source(_id("doc-c1"))
        assert len(prod_edges) == 1
        assert prod_edges[0].source_id == _id("doc-c1")
        assert prod_edges[0].target_id == _id("doc-c2")

    @pytest.mark.parametrize(
        ("evidence", "expected_kind"),
        [
            *(
                pytest.param(f"{prefix} matched in the source text", kind, id=kind.value)
                for prefix, kind in RATIONALE_PREFIX_TO_KIND.items()
            ),
            pytest.param("Test inference evidence", RationaleKind.MANUAL, id="unprefixed"),
        ],
    )
    async def test_be_011b_confirm_derives_rationale_kind(
        self, multi_vault_app, multi_client, evidence, expected_kind
    ):
        """A confirmed edge's ``rationale_kind`` is recovered from its evidence prefix.

        Anti-coincidental-pass: every prefixed case stores ``manual`` when the
        kind is left to the model default; the unprefixed case is the control
        that a derivation which always returned an inferred kind would fail.
        The kind is read back from the store, not from the candidate edge.
        """
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        source, target = f"doc-k-{expected_kind.value}-s", f"doc-k-{expected_kind.value}-t"
        await gs.insert_document(_make_document(source))
        await gs.insert_document(_make_document(target))
        staging_id = _eid(f"stg-kind-{expected_kind.value}")
        await gs.insert_staging_edge(
            _make_staging_edge(staging_id, source, target, evidence=evidence)
        )

        resp = await multi_client.post(
            f"/sage_vaults/example_vault/staging-edges/{staging_id}/confirm"
        )
        assert resp.status_code == 200, resp.text

        (edge,) = await gs.get_edges_by_source(_id(source))
        assert edge.rationale == evidence
        assert edge.rationale_kind is expected_kind

    def test_be_011c_every_rationale_prefix_maps_to_an_inferred_kind(self):
        """Guards ``test_be_011b`` against passing vacuously: an empty prefix
        map would leave only the unprefixed case, and a prefix mapped to
        ``manual`` would pass without any derivation."""
        assert RATIONALE_PREFIX_TO_KIND
        assert RationaleKind.MANUAL not in RATIONALE_PREFIX_TO_KIND.values()

    async def test_be_012_dismiss_staging_edge(self, multi_vault_app, multi_client):
        """POST dismiss deletes staging edge without creating production edge."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        doc1 = _make_document("doc-d1")
        doc2 = _make_document("doc-d2")
        await gs.insert_document(doc1)
        await gs.insert_document(doc2)

        stg = _make_staging_edge(_STG_002, "doc-d1", "doc-d2")
        await gs.insert_staging_edge(stg)

        resp = await multi_client.post(
            f"/sage_vaults/example_vault/staging-edges/{_STG_002}/dismiss"
        )
        assert resp.status_code == 200

        # Staging edge should be gone
        remaining = await gs.list_staging_edges()
        staging_ids = [e.id for e in remaining]
        assert _STG_002 not in staging_ids

        # No production edge created
        prod_edges = await gs.get_edges_by_source(_id("doc-d1"))
        assert len(prod_edges) == 0

    async def test_be_013_confirm_nonexistent_staging_edge(self, multi_client):
        """Confirm non-existent staging edge returns 404."""
        resp = await multi_client.post(
            f"/sage_vaults/example_vault/staging-edges/{_GONE_001}/confirm"
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 5. Pending Metadata (BE-014, BE-015)
# ---------------------------------------------------------------------------


class TestPendingMetadata:
    async def test_be_014_pending_metadata_returns_documents(self, multi_vault_app, multi_client):
        """GET pending-metadata returns documents with extracted fields."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        # Unconfirmed document
        doc = _make_document(
            "doc-pm1",
            title="Research Notes",
            doc_type="note",
            metadata_confirmed=False,
        )
        await gs.insert_document(doc)

        # Confirmed document (should not appear)
        doc_confirmed = _make_document(
            "doc-pm2",
            title="Confirmed Doc",
            metadata_confirmed=True,
        )
        await gs.insert_document(doc_confirmed)

        resp = await multi_client.get("/sage_vaults/example_vault/pending-metadata")
        assert resp.status_code == 200
        body = resp.json()["items"]
        assert isinstance(body, list)

        # Only unconfirmed documents
        doc_ids = [item["document"]["id"] for item in body]
        assert _id("doc-pm1") in doc_ids
        assert _id("doc-pm2") not in doc_ids

        # Check extracted_fields structure
        item = next(i for i in body if i["document"]["id"] == _id("doc-pm1"))
        assert "extracted_fields" in item
        fields = item["extracted_fields"]
        assert "title" in fields
        assert fields["title"]["source"] in ("filename", "content", "default")

    async def test_pending_metadata_queue_still_surfaces_terminal_docs(
        self, multi_vault_app, multi_client
    ):
        """The review queue keeps every unconfirmed document, terminal or not.

        The queue and the dashboard's `pending_metadata_count` read the
        same store method, and only the dashboard passes an exclusion --
        so the two are one edit away from moving together. They should
        not. The count answers "how much work is outstanding", where a
        frozen document is noise; the queue answers "which documents
        have unconfirmed metadata", where an operator reviewing an
        archived predecessor's metadata is doing something legitimate
        and the queue is the only surface that reaches it.

        Asserts presence of both ids rather than a length, so a fixture
        that inserted nothing fails here instead of passing.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        await gs.insert_document(_make_document("queue-active", metadata_confirmed=False))
        await gs.insert_document(
            _make_document(
                "queue-archived",
                lifecycle_status="archived",
                metadata_confirmed=False,
            )
        )

        resp = await multi_client.get("/sage_vaults/example_vault/pending-metadata")
        assert resp.status_code == 200
        doc_ids = [item["document"]["id"] for item in resp.json()["items"]]
        assert _id("queue-active") in doc_ids
        assert _id("queue-archived") in doc_ids

        # The same archived document is excluded from the dashboard
        # count, which is what makes the divergence load-bearing rather
        # than an artefact of nothing being filtered anywhere.
        stats = await multi_client.get("/sage_vaults/example_vault/stats")
        assert stats.json()["health"]["pending_metadata_count"] == 1

    async def test_be_036_pending_metadata_includes_document_date(
        self, multi_vault_app, multi_client
    ):
        """Pending metadata extracted_fields includes document_date with
        correct source annotation (BE-036)."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        # Document with filename-derived date (source_path has date pattern)
        doc_filename = _make_document(
            "doc-date-fn",
            title="Checklist",
            metadata_confirmed=False,
        )
        doc_filename.source_path = "test/2026-04-10_EXAMPLE_PV07_checklist_v1.md"
        doc_filename.document_date = "2026-04-10"
        await gs.insert_document(doc_filename)

        # Document with fallback date (no date pattern in source_path)
        doc_fallback = _make_document(
            "doc-date-fb",
            title="Notes",
            metadata_confirmed=False,
        )
        doc_fallback.source_path = "test/EXAMPLE_PV07_notes.md"
        doc_fallback.document_date = "2025-06-15"
        await gs.insert_document(doc_fallback)

        resp = await multi_client.get("/sage_vaults/example_vault/pending-metadata")
        assert resp.status_code == 200
        body = resp.json()["items"]

        # Filename-derived date
        item_fn = next(i for i in body if i["document"]["id"] == _id("doc-date-fn"))
        assert "document_date" in item_fn["extracted_fields"]
        dd_fn = item_fn["extracted_fields"]["document_date"]
        assert dd_fn["value"] == "2026-04-10"
        assert dd_fn["source"] == "filename"

        # Fallback date (no date in filename)
        item_fb = next(i for i in body if i["document"]["id"] == _id("doc-date-fb"))
        assert "document_date" in item_fb["extracted_fields"]
        dd_fb = item_fb["extracted_fields"]["document_date"]
        assert dd_fb["value"] == "2025-06-15"
        assert dd_fb["source"] == "default"

    async def test_be_015_pending_metadata_empty_when_all_confirmed(
        self, multi_vault_app, multi_client
    ):
        """Pending metadata returns an empty page when none pending."""
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        doc = _make_document("doc-pm3", metadata_confirmed=True)
        await gs.insert_document(doc)

        resp = await multi_client.get("/sage_vaults/example_vault/pending-metadata")
        assert resp.status_code == 200
        assert resp.json()["items"] == []
        assert resp.json()["total_available"] == 0

    # -- Paging and payload depth ------------------------------------------

    @staticmethod
    async def _seed_pending(gs, count: int, prefix: str = "page") -> list[str]:
        """Insert ``count`` unconfirmed and two confirmed documents; return the
        unconfirmed ids in id order. The ids are hash-prefixed, so insertion
        order and id order differ and an unordered read cannot pass as an
        ordered one."""
        inserted = []
        for n in range(count):
            doc = _make_document(f"{prefix}-{n}", title=f"Pending {n}", metadata_confirmed=False)
            await gs.insert_document(doc)
            inserted.append(doc.id)
        for n in range(2):
            await gs.insert_document(
                _make_document(f"{prefix}-confirmed-{n}", metadata_confirmed=True)
            )
        assert inserted != sorted(inserted), "fixture ids must not arrive in id order"
        return sorted(inserted)

    async def test_store_pages_pending_documents_in_id_order(self, multi_vault_app):
        """The store pages the queue by id and counts it whole."""
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        ids = await self._seed_pending(gs, 7)

        first = await gs.list_pending_metadata_documents(limit=3, offset=0)
        second = await gs.list_pending_metadata_documents(limit=3, offset=3)

        assert [d.id for d in first] == ids[0:3]
        assert [d.id for d in second] == ids[3:6]
        # Nine documents stand in the vault; the two confirmed ones are what
        # the count must leave out.
        assert len(await gs.list_all_documents()) == 9
        assert await gs.count_pending_metadata_documents() == 7

    async def test_pending_metadata_defaults_to_light_over_threshold(
        self, multi_vault_app, multi_client
    ):
        """More than five rows on a page and no response_mode: light rows,
        each exactly the catalog DocumentSummaryLight."""
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        ids = await self._seed_pending(gs, 7)

        resp = await multi_client.get("/sage_vaults/example_vault/pending-metadata")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total_available"] == 7
        assert body["response_mode"] == "light"
        assert [i["id"] for i in body["items"]] == ids
        # The wire omits an optional field whose value is null, so a row is
        # the required identity columns plus whichever optional ones are set.
        light_keys = {
            "id",
            "title",
            "lifecycle_status",
            "doc_type",
            "tier3_metadata",
            "processing_coverage",
        }
        required = {"id", "title", "lifecycle_status"}
        assert all(required <= set(i) <= light_keys for i in body["items"]), body["items"][0]
        assert all(
            i["processing_coverage"]["projection"]["scope"] == "unknown" for i in body["items"]
        )

    async def test_pending_metadata_defaults_to_full_at_or_under_threshold(
        self, multi_vault_app, multi_client
    ):
        """Five rows or fewer and no response_mode: full rows with their
        extracted-field annotations."""
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        await self._seed_pending(gs, 3)

        body = (await multi_client.get("/sage_vaults/example_vault/pending-metadata")).json()
        assert body["response_mode"] == "full"
        assert body["total_available"] == 3
        assert all(set(i) == {"document", "extracted_fields"} for i in body["items"])
        assert all("title" in i["extracted_fields"] for i in body["items"])

    async def test_pending_metadata_five_rows_is_still_full(self, multi_vault_app, multi_client):
        """The rule is "more than five rows is light": five is the last full page."""
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        await self._seed_pending(gs, 5)

        body = (await multi_client.get("/sage_vaults/example_vault/pending-metadata")).json()
        assert len(body["items"]) == 5
        assert body["response_mode"] == "full"

    async def test_pending_metadata_explicit_mode_overrides_threshold(
        self, multi_vault_app, multi_client
    ):
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        await self._seed_pending(gs, 7)
        url = "/sage_vaults/example_vault/pending-metadata"

        full = (await multi_client.get(url, params={"response_mode": "full"})).json()
        assert full["response_mode"] == "full"
        assert len(full["items"]) == 7
        assert all("document" in i for i in full["items"])

        light = (await multi_client.get(url, params={"response_mode": "light", "limit": 2})).json()
        assert light["response_mode"] == "light"
        assert len(light["items"]) == 2
        assert all("document" not in i and "id" in i for i in light["items"])

    async def test_pending_metadata_pages_with_limit_and_offset(
        self, multi_vault_app, multi_client
    ):
        gs = multi_vault_app.state.vault_registry["example_vault"].graph_store
        ids = await self._seed_pending(gs, 7)
        url = "/sage_vaults/example_vault/pending-metadata"

        page = (await multi_client.get(url, params={"limit": 3, "offset": 3})).json()
        assert page["total_available"] == 7
        assert (page["limit"], page["offset"]) == (3, 3)
        assert [i["document"]["id"] for i in page["items"]] == ids[3:6]

        count_only = (await multi_client.get(url, params={"limit": 0})).json()
        assert count_only["items"] == []
        assert count_only["total_available"] == 7

    @pytest.mark.parametrize(
        "params,parameter",
        [
            ({"limit": 101}, "limit"),
            ({"offset": -1}, "offset"),
            ({"response_mode": "medium"}, "response_mode"),
        ],
    )
    async def test_pending_metadata_refuses_out_of_range_paging(
        self, multi_client, params, parameter
    ):
        resp = await multi_client.get("/sage_vaults/example_vault/pending-metadata", params=params)
        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "invalid_parameter"
        assert resp.json()["detail"]["parameter"] == parameter


# ---------------------------------------------------------------------------
# 6. Pipeline Status Filter on Discover (BE-016)
# ---------------------------------------------------------------------------


class TestPipelineStatusFilter:
    async def test_be_016_discover_pipeline_status_filter(self, single_vault_app, client):
        """Discover endpoint accepts pipeline_status filter."""
        services = single_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        # Insert documents with various pipeline states
        doc_ok = _make_document(
            "doc-f1",
            title="OK Doc",
            pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE,
        )
        doc_failed = _make_document(
            "doc-f2",
            title="Failed Doc",
            pipeline_status=PipelineStatus.FAILED,
            pipeline_error="adapter crash",
        )
        doc_skipped = _make_document(
            "doc-f3",
            title="Skipped Doc",
            pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
        )
        for d in [doc_ok, doc_failed, doc_skipped]:
            await gs.insert_document(d)

        # Index minimal content for retrieval (using stub content store)

        # For stub content store, we need to insert directly
        # Use deterministic mode with pipeline_status filter instead

        # Test: filter for "failed" documents only
        # Note: deterministic mode won't work for failed docs (pipeline gate).
        # Use a direct scope=filtered query. Since we're using StubContentStore
        # which returns empty results for semantic search, we verify the filter
        # is accepted without error and doesn't crash.
        resp = await client.post(
            "/sage_vaults/example_vault/discover",
            json={
                "mode": "semantic",
                "query": "test query",
                "scope": "filtered",
                "filters": {"pipeline_status": "abstraction_skipped"},
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        # Stub content store returns empty results, but the filter
        # is accepted without error. The important thing is no 400/500.
        assert body["mode"] == "semantic"
        assert isinstance(body["results"], list)


# ---------------------------------------------------------------------------
# 7. Health-card drill-down correspondence
# ---------------------------------------------------------------------------


_DRILLDOWN_PAIRS = [
    ("failed_ingestion_count", "failed", PipelineStatus.FAILED),
    ("deferred_abstract_count", "abstraction_skipped", PipelineStatus.ABSTRACTION_SKIPPED),
    (
        "interrupted_abstract_count",
        "abstraction_interrupted",
        PipelineStatus.ABSTRACTION_INTERRUPTED,
    ),
]


async def _catalog_ids(client, vault_id: str, filters: dict) -> set[str]:
    """Document ids a catalog drill-down returns for one filter set."""
    resp = await client.post(
        f"/sage_vaults/{vault_id}/discover",
        json={"mode": "catalog", "filters": filters, "limit": 100, "response_mode": "full"},
    )
    assert resp.status_code == 200, resp.text
    return {hit["document"]["id"] for hit in resp.json()["results"]}


class TestHealthCardDrilldownCorrespondence:
    """A health card's count and the list it opens must have one membership.

    The counters exclude documents in a terminal lifecycle state; the
    drill-down link did not, so a card reading 0 could open a list of 1.
    The list was a superset rather than wrong data, which is why the
    divergence survived: every assertion that looked at the list alone
    passed. Only a test holding the count and the list against each
    other can see it, so each test below reads both.
    """

    @pytest.mark.parametrize("counter,status_value,status", _DRILLDOWN_PAIRS)
    async def test_drilldown_membership_equals_the_count_it_opens(
        self, multi_vault_app, multi_client, counter, status_value, status
    ):
        """Each pipeline-status card opens exactly the documents it counted.

        The paired arm is what makes this discriminating. Asserting only
        that the filtered list holds one document would pass against a
        retrieval surface that lost the terminal document for any
        reason at all -- a narrowed scope, a broken join, a default
        exclusion that happens to catch it. Running the same request
        with the flag dropped and asserting *both* ids come back pins
        the exclusion to the flag rather than to the fixture.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        open_doc = _make_document(
            f"open-{status_value}",
            pipeline_status=status,
            pipeline_error="adapter crash" if status is PipelineStatus.FAILED else None,
            metadata_confirmed=True,
        )
        retired_doc = _make_document(
            f"retired-{status_value}",
            pipeline_status=status,
            pipeline_error="adapter crash" if status is PipelineStatus.FAILED else None,
            lifecycle_status="archived",
            metadata_confirmed=True,
        )
        for d in (open_doc, retired_doc):
            await gs.insert_document(d)

        stats = await multi_client.get("/sage_vaults/example_vault/stats")
        assert stats.status_code == 200
        assert stats.json()["health"][counter] == 1

        excluded = await _catalog_ids(
            multi_client,
            "example_vault",
            {"pipeline_status": status_value, "exclude_terminal_lifecycle": True},
        )
        assert excluded == {open_doc.id}

        unfiltered = await _catalog_ids(
            multi_client, "example_vault", {"pipeline_status": status_value}
        )
        assert unfiltered == {open_doc.id, retired_doc.id}

    async def test_exclusion_is_not_an_active_only_filter(self, multi_vault_app, multi_client):
        """`completed` is not terminal in the base lifecycle, and survives.

        The drill-down side of the rival the counter's own discriminator
        test excludes. A link narrowed to `lifecycle_status=active`
        agrees with the correct implementation on every `archived`
        document, so the sibling test above cannot tell the two apart. A
        `completed` document can: it is counted, so it must be listed.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        ids = {}
        for short_name, lifecycle in [
            ("live-skipped", "active"),
            ("done-skipped", "completed"),
            ("gone-skipped", "archived"),
        ]:
            doc = _make_document(
                short_name,
                pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                lifecycle_status=lifecycle,
                metadata_confirmed=True,
            )
            await gs.insert_document(doc)
            ids[short_name] = doc.id

        stats = await multi_client.get("/sage_vaults/example_vault/stats")
        assert stats.json()["health"]["deferred_abstract_count"] == 2

        listed = await _catalog_ids(
            multi_client,
            "example_vault",
            {"pipeline_status": "abstraction_skipped", "exclude_terminal_lifecycle": True},
        )
        assert listed == {ids["live-skipped"], ids["done-skipped"]}

    async def test_excluded_set_is_derived_from_vault_config(
        self, custom_terminal_state_app, custom_terminal_state_client
    ):
        """The drill-down reads the vault's declared states, not a literal.

        Anti-coincidental-pass in the same three parts the counter-side
        test uses, because the drill-down can go wrong in all three of
        the same ways. The terminal state is a per-run nonce, so an
        implementation carrying `("archived",)` fails here and passes
        every sibling. The held document -- declared, non-terminal, and
        not a base state -- separates a service reading `is_terminal`
        from one excluding every state that is not `active` or
        `completed`, which the base lifecycle cannot distinguish.
        """
        services = custom_terminal_state_app.state.vault_registry["filing_vault"]
        gs = services.graph_store
        terminal_state = custom_terminal_state_app.state.terminal_state_under_test
        open_state = custom_terminal_state_app.state.open_state_under_test

        ids = {}
        for short_name, lifecycle in [
            ("live-doc", "active"),
            ("held-doc", open_state),
            ("frozen-doc", terminal_state),
        ]:
            doc = _make_document(
                short_name,
                pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                lifecycle_status=lifecycle,
                metadata_confirmed=True,
            )
            await gs.insert_document(doc)
            ids[short_name] = doc.id

        stats = await custom_terminal_state_client.get("/sage_vaults/filing_vault/stats")
        assert stats.json()["health"]["deferred_abstract_count"] == 2

        listed = await _catalog_ids(
            custom_terminal_state_client,
            "filing_vault",
            {"pipeline_status": "abstraction_skipped", "exclude_terminal_lifecycle": True},
        )
        assert listed == {ids["live-doc"], ids["held-doc"]}

    async def test_exclusion_conjoins_with_an_explicit_lifecycle_filter(
        self, multi_vault_app, multi_client
    ):
        """The two lifecycle constraints narrow together rather than replacing.

        Naming a terminal state explicitly and excluding terminal states
        is a contradiction, and the honest answer is an empty list.

        Emptiness alone proves nothing -- a rejected request, a broken
        filter dict, and the conjunction all produce it. The two arms
        that follow are what separate them, each dropping one of the two
        constraints and asserting the document the other one would have
        kept. A service that discards `lifecycle_status` whenever the
        flag is set returns the open document from the conjoined call;
        one that discards the flag returns the retired one. Both arms
        also confirm the request shape is accepted on its merits, so the
        empty result above is a search that ran and matched nothing
        rather than one that never ran.
        """
        services = multi_vault_app.state.vault_registry["example_vault"]
        gs = services.graph_store

        ids = {}
        for short_name, lifecycle in [("both-live", "active"), ("both-gone", "archived")]:
            doc = _make_document(
                short_name,
                pipeline_status=PipelineStatus.ABSTRACTION_SKIPPED,
                lifecycle_status=lifecycle,
                metadata_confirmed=True,
            )
            await gs.insert_document(doc)
            ids[short_name] = doc.id

        conjoined = await _catalog_ids(
            multi_client,
            "example_vault",
            {
                "pipeline_status": "abstraction_skipped",
                "lifecycle_status": "archived",
                "exclude_terminal_lifecycle": True,
            },
        )
        assert conjoined == set()

        without_state = await _catalog_ids(
            multi_client,
            "example_vault",
            {"pipeline_status": "abstraction_skipped", "exclude_terminal_lifecycle": True},
        )
        assert without_state == {ids["both-live"]}

        without_flag = await _catalog_ids(
            multi_client,
            "example_vault",
            {"pipeline_status": "abstraction_skipped", "lifecycle_status": "archived"},
        )
        assert without_flag == {ids["both-gone"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", ["first", "other"])
@pytest.mark.parametrize("transport", ["REST", "MCP"])
async def test_supersession_after_promotion(multi_vault_app, multi_client, successor, transport):
    services = multi_vault_app.state.vault_registry["example_vault"]
    store = services.graph_store
    for name in ("old", "first", "other", "valid", "next"):
        await store.insert_document(_make_document(name))
    candidate = _make_staging_edge(
        _STG_001, "first", "old", EdgeType.SUPERSEDES, "[version_chain] review"
    )
    await store.insert_staging_edge(candidate)
    result = await services.staging_edges_service.confirm_staging_edge(candidate.id)
    original = await store.get_edge(result.production_edge_id)
    for dry in (True, False):
        items = [
            dict(document_id=_id("old"), action="supersede", successor_id=_id(successor)),
            dict(document_id=_id("valid"), action="supersede", successor_id=_id("next")),
        ]
        if transport == "REST":
            response = await multi_client.post(
                "/sage_vaults/example_vault/lifecycles", json={"items": items, "dry_run": dry}
            )
            assert response.status_code == 200
            ans = response.json()
        else:
            ans = await mcp.update_lifecycles("example_vault", items, dry_run=dry)
        assert ans["error_count"] == ans["success_count"] == 1
        error = ans["results"][0]["error"]
        assert error["error"] == "invalid_parameter"
        assert error["detail"]["parameter"] == "successor_id"
        assert (await store.get_document(_id("valid"))).lifecycle_status == (
            "active" if dry else "archived"
        )
        assert await store.get_edges_by_target(_id("old")) == [original]
        assert (await store.get_document(_id("old"))).lifecycle_status == "active"
