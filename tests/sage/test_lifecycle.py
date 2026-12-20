"""Lifecycle State Machine tests: BH-012 through BH-017.

Covers invalid transition error responses, domain-specific valid_actions,
pipeline warnings during transitions, and supersede with edge creation.
"""

import hashlib
import re
from datetime import datetime, timezone

import pytest

from sage.api.errors import (
    DocumentNotFoundError,
    InvalidActionError,
    InvalidLifecycleTransitionError,
    MissingFieldError,
)
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import Document, SetLifecycleRequest

_DOC_ID_RE = re.compile(r"^[0-9a-f]{8}_[a-z0-9_]+$")


def _id(name: str) -> str:
    """Translate a short test name to a shape-conformant document ID.

    The ID validator in sage/models/schemas.py requires the pattern
    ^[0-9a-f]{8}_[a-z0-9_]+$. Test fixtures use short readable names
    like "a1" or "doc_a"; this helper wraps them so the values still
    construct valid SetLifecycleRequest instances. Idempotent: an
    already-canonical id passes through unchanged so wrapping is safe
    to apply at every call site.
    """
    if _DOC_ID_RE.fullmatch(name):
        return name
    return f"{hashlib.sha256(name.encode()).hexdigest()[:8]}_{name}"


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


def _make_doc(
    doc_id: str,
    lifecycle_status: str = "active",
    pipeline_status: PipelineStatus = PipelineStatus.ABSTRACTION_COMPLETE,
) -> Document:
    """Helper to create a Document with sensible defaults."""
    now = datetime.now(timezone.utc)
    return Document(
        id=doc_id,
        title=f"Test {doc_id}",
        source_type=SourceType.MARKDOWN,
        source_path=f"test/{doc_id}.md",
        lifecycle_status="active",
        source_content_hash=_sha(doc_id),
        adapter_version="0.1.0",
        created_by="testuser",
        created_at=now,
        last_modified_by="testuser",
        updated_at=now,
        projected_at=now,
        pipeline_status=pipeline_status,
    )


# ---------------------------------------------------------------------------
# BH-012: Invalid transition returns 409 with valid_actions
# ---------------------------------------------------------------------------


async def test_bh_012_invalid_transition_returns_409(graph_store, lifecycle_service):
    doc = _make_doc(_id("doc_archived"), lifecycle_status="archived")
    await graph_store.insert_document(doc)
    # Manually set to archived
    await graph_store.update_document(_id("doc_archived"), {"lifecycle_status": "archived"})

    with pytest.raises(InvalidLifecycleTransitionError) as exc_info:
        await lifecycle_service._set_lifecycle(
            _id("doc_archived"),
            SetLifecycleRequest(action="complete"),
        )

    err = exc_info.value
    assert err.status_code == 409
    assert err.code == "invalid_lifecycle_transition"
    assert err.detail["current_state"] == "archived"
    assert err.detail["attempted_action"] == "complete"
    assert "reactivate" in err.detail["valid_actions"]


# ---------------------------------------------------------------------------
# BH-013: valid_actions reflects domain-specific transitions
# ---------------------------------------------------------------------------


async def test_bh_013_domain_specific_valid_actions(graph_store, extended_lifecycle_service):
    """Extended vault: a domain-defined 'file' action is valid from active."""
    doc = _make_doc(_id("doc_active"))
    await graph_store.insert_document(doc)

    # Try an action that is invalid from active
    with pytest.raises(InvalidLifecycleTransitionError) as exc_info:
        await extended_lifecycle_service._set_lifecycle(
            _id("doc_active"),
            SetLifecycleRequest(action="reactivate"),
        )

    valid = exc_info.value.detail["valid_actions"]
    # Base actions
    assert "supersede" in valid
    assert "complete" in valid
    assert "archive" in valid
    # Domain-specific extension
    assert "file" in valid


# ---------------------------------------------------------------------------
# BH-014: Lifecycle transition allowed during pipeline, with warning
# ---------------------------------------------------------------------------


async def test_bh_014_transition_with_pipeline_warning(graph_store, lifecycle_service):
    doc = _make_doc(_id("doc_indexing"), pipeline_status=PipelineStatus.INDEXING_IN_PROGRESS)
    await graph_store.insert_document(doc)

    response = await lifecycle_service._set_lifecycle(
        _id("doc_indexing"),
        SetLifecycleRequest(action="archive"),
    )

    assert response.document.lifecycle_status == "archived"
    # Pipeline status unchanged
    assert response.document.pipeline_status == PipelineStatus.INDEXING_IN_PROGRESS
    # Warnings present
    assert response.warnings is not None
    assert len(response.warnings) > 0
    assert "pipeline" in response.warnings[0].lower()


# ---------------------------------------------------------------------------
# BH-015: Lifecycle transition with no pipeline warning when terminal
# ---------------------------------------------------------------------------


async def test_bh_015_no_warning_when_pipeline_terminal(graph_store, lifecycle_service):
    doc = _make_doc(
        _id("doc_complete_pipeline"), pipeline_status=PipelineStatus.ABSTRACTION_COMPLETE
    )
    await graph_store.insert_document(doc)

    response = await lifecycle_service._set_lifecycle(
        _id("doc_complete_pipeline"),
        SetLifecycleRequest(action="archive"),
    )

    assert response.document.lifecycle_status == "archived"
    assert response.warnings is None or len(response.warnings) == 0


# ---------------------------------------------------------------------------
# A non-terminal pipeline is not a precondition on `complete`
# ---------------------------------------------------------------------------


async def test_complete_with_nonterminal_pipeline_is_not_refused(graph_store, lifecycle_service):
    """`complete` applies while the pipeline is still running, and warns.

    The sibling above covers `archive`, which is the action the warning
    was written for. `complete` is covered separately because it is the
    action a caller was told to guard: the transition surface documented
    a pipeline precondition on `complete` specifically, so a caller
    waited for a terminal `pipeline_status` to avoid a refusal that is
    not raised anywhere in this module. The advisory warning is the only
    thing a non-terminal pipeline produces here, and it is what tells a
    caller the resting state was recorded ahead of the abstraction that
    may still fail.
    """
    doc_id = _id("doc_indexing_complete_action")
    await graph_store.insert_document(
        _make_doc(doc_id, pipeline_status=PipelineStatus.INDEXING_IN_PROGRESS)
    )

    response = await lifecycle_service._set_lifecycle(
        doc_id,
        SetLifecycleRequest(action="complete"),
    )

    assert response.document.lifecycle_status == "completed"
    # The transition does not advance or reset the pipeline.
    assert response.document.pipeline_status == PipelineStatus.INDEXING_IN_PROGRESS
    assert response.warnings is not None
    assert len(response.warnings) == 1
    assert "pipeline" in response.warnings[0].lower()


# ---------------------------------------------------------------------------
# BH-016: Supersede requires existing successor_id
# ---------------------------------------------------------------------------


async def test_supersede_naming_the_document_as_its_own_successor_is_refused(
    graph_store, lifecycle_service
):
    from sage.api.errors import SelfReferentialEdgeError

    doc = _make_doc(_id("self"))
    await graph_store.insert_document(doc)
    request = SetLifecycleRequest(action="supersede", successor_id=doc.id)
    with pytest.raises(SelfReferentialEdgeError) as real:
        await lifecycle_service._set_lifecycle(doc.id, request)

    assert real.value.status_code == 400
    assert real.value.code == "self_referential_edge"
    assert real.value.detail == {"document_id": doc.id}
    assert (await graph_store.get_document(doc.id)).lifecycle_status == "active"
    assert await graph_store.get_edges_by_source(doc.id, edge_type="supersedes") == []


async def test_bh_016_supersede_requires_existing_version(graph_store, lifecycle_service):
    doc_old = _make_doc(_id("doc_old"))
    await graph_store.insert_document(doc_old)

    with pytest.raises(DocumentNotFoundError) as exc_info:
        await lifecycle_service._set_lifecycle(
            _id("doc_old"),
            SetLifecycleRequest(action="supersede", successor_id=_id("nonexistent_id")),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail["document_id"] == _id("nonexistent_id")


async def test_bh_016_supersede_requires_successor_id_field(graph_store, lifecycle_service):
    """Supersede without successor_id raises 400."""
    doc = _make_doc(_id("doc_no_version"))
    await graph_store.insert_document(doc)

    with pytest.raises(MissingFieldError):
        await lifecycle_service._set_lifecycle(
            _id("doc_no_version"),
            SetLifecycleRequest(action="supersede"),
        )


# ---------------------------------------------------------------------------
# BH-017: Supersede creates supersedes edge
# ---------------------------------------------------------------------------


async def test_bh_017_supersede_creates_edge(graph_store, lifecycle_service):
    doc_old = _make_doc(_id("doc_to_supersede"))
    doc_new = _make_doc(_id("doc_replacement"))
    await graph_store.insert_document(doc_old)
    await graph_store.insert_document(doc_new)

    response = await lifecycle_service._set_lifecycle(
        _id("doc_to_supersede"),
        SetLifecycleRequest(action="supersede", successor_id=_id("doc_replacement")),
    )

    # doc_old transitions to archived
    assert response.document.lifecycle_status == "archived"

    # Supersedes edge exists: new -> old
    edges = await graph_store.get_edges_by_source(_id("doc_replacement"), "supersedes")
    assert len(edges) == 1
    assert edges[0].source_id == _id("doc_replacement")
    assert edges[0].target_id == _id("doc_to_supersede")
    assert edges[0].id  # auto-generated ID


# ---------------------------------------------------------------------------
# Additional: Unknown action returns 400 (not 409)
# ---------------------------------------------------------------------------


async def test_unknown_action_returns_400(graph_store, lifecycle_service):
    doc = _make_doc(_id("doc_unknown_action"))
    await graph_store.insert_document(doc)

    with pytest.raises(InvalidActionError) as exc_info:
        await lifecycle_service._set_lifecycle(
            _id("doc_unknown_action"),
            SetLifecycleRequest(action="nonexistent_action"),
        )

    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# InvalidLifecycleTransitionError includes pipeline_status
# ---------------------------------------------------------------------------


async def test_invalid_transition_includes_pipeline_status(graph_store, lifecycle_service):
    """InvalidLifecycleTransitionError detail includes pipeline_status."""
    doc = _make_doc(
        _id("doc_pipe_check"),
        lifecycle_status="archived",
        pipeline_status=PipelineStatus.INDEXING_COMPLETE,
    )
    await graph_store.insert_document(doc)
    await graph_store.update_document(_id("doc_pipe_check"), {"lifecycle_status": "archived"})

    with pytest.raises(InvalidLifecycleTransitionError) as exc_info:
        await lifecycle_service._set_lifecycle(
            _id("doc_pipe_check"),
            SetLifecycleRequest(action="complete"),
        )

    detail = exc_info.value.detail
    assert "pipeline_status" in detail
    assert detail["pipeline_status"] == "indexing_complete"


@pytest.fixture
async def existing_pair(graph_store):
    from tests.sage.test_retracts import _seed_supersedes_chain

    old, new = _id("old"), _id("new")
    for key in (old, new):
        await graph_store.insert_document(_make_doc(key))
    await _seed_supersedes_chain(graph_store, [old, new])
    edge = await graph_store.find_edge_by_natural_key(new, old, "supersedes")
    return old, new, edge


def _assert_conflict(error, old, new, edge):
    assert (error.status_code, error.code) == (409, "supersedes_edge_exists")
    assert error.detail == {
        "predecessor_id": old,
        "successor_id": new,
        "existing_edge_id": edge.id if edge else None,
        "current_state": "active",
    }
    assert "predecessor" in error.message and "not changed" in error.message


async def test_supersede_over_an_existing_edge_is_refused_with_a_typed_error(
    graph_store, lifecycle_service, existing_pair
):
    from sage.api.errors import SAGEError

    old, new, edge = existing_pair
    before = await graph_store.get_document(old)
    with pytest.raises(SAGEError) as err:
        await lifecycle_service._set_lifecycle(
            old, SetLifecycleRequest(action="supersede", successor_id=new)
        )
    _assert_conflict(err.value, old, new, edge)
    assert "other than" in err.value.message
    assert await graph_store.get_document(old) == before
    assert await graph_store.get_edges_by_source(new) == [edge]


@pytest.mark.parametrize("replace", [False, True])
async def test_conflict_reports_edge_observed_after_rollback(
    graph_store, graph_ops_service, lifecycle_service, existing_pair, monkeypatch, replace
):
    from sage.adapters.interfaces import NaturalKeyConflict
    from sage.api.errors import SAGEError
    from tests.sage.test_retracts import _seed_supersedes_chain

    old, new, original = existing_pair
    atomic = graph_store.supersede_atomic

    async def interleave(*args, **kwargs):
        try:
            return await atomic(*args, **kwargs)
        except NaturalKeyConflict:
            assert (await graph_ops_service.unlink(original.id)).deleted
            if replace:
                await _seed_supersedes_chain(graph_store, [old, new])
            raise

    monkeypatch.setattr(graph_store, "supersede_atomic", interleave)
    with pytest.raises(SAGEError) as err:
        await lifecycle_service._set_lifecycle(
            old, SetLifecycleRequest(action="supersede", successor_id=new)
        )
    assert await graph_store.get_edge(original.id) is None
    observed = await graph_store.find_edge_by_natural_key(new, old, "supersedes")
    assert (observed is not None) == replace
    _assert_conflict(err.value, old, new, observed)
    assert ("other than" in err.value.message) == replace
    assert (await graph_store.get_document(old)).lifecycle_status == "active"


async def test_bulk_supersede_over_an_existing_edge_errors_that_item_and_other_items_proceed(
    graph_store, lifecycle_service, existing_pair
):
    from sage.models.schemas import BulkLifecycleRequest

    old, new, edge = existing_pair
    other = _id("independent")
    await graph_store.insert_document(_make_doc(other))
    result = await lifecycle_service.bulk_set_lifecycle(
        BulkLifecycleRequest(
            items=[
                {"document_id": old, "action": "supersede", "successor_id": new},
                {"document_id": other, "action": "complete"},
            ]
        )
    )
    assert (result.error_count, result.success_count) == (1, 1)
    failed, success = result.results
    assert failed.status == "error" and failed.created_edge is None
    assert failed.error["error"] == "supersedes_edge_exists"
    assert failed.error["detail"]["existing_edge_id"] == edge.id
    assert success.status == "success"
    assert (await graph_store.get_document(other)).lifecycle_status == "completed"
    assert (await graph_store.get_document(old)).lifecycle_status == "active"


async def test_dry_run_supersede_over_an_existing_edge_reports_the_same_error(
    graph_store, lifecycle_service, existing_pair
):
    from sage.api.errors import SAGEError

    old, new, edge = existing_pair
    with pytest.raises(SAGEError) as err:
        await lifecycle_service._set_lifecycle(
            old, SetLifecycleRequest(action="supersede", successor_id=new, dry_run=True)
        )
    _assert_conflict(err.value, old, new, edge)
    assert await graph_store.get_edge(edge.id) == edge
    assert (await graph_store.get_document(old)).lifecycle_status == "active"


async def test_supersede_with_no_existing_edge_still_creates_it(graph_store, lifecycle_service):
    old, new = _id("original"), _id("replacement")
    for key in (old, new):
        await graph_store.insert_document(_make_doc(key))
    preview = await lifecycle_service._set_lifecycle(
        old, SetLifecycleRequest(action="supersede", successor_id=new, dry_run=True)
    )
    assert preview.created_edge.target_id == old
    assert not await graph_store.get_edges_by_source(new)
    result = await lifecycle_service._set_lifecycle(
        old, SetLifecycleRequest(action="supersede", successor_id=new)
    )
    assert (await graph_store.get_document(old)).lifecycle_status == "archived"
    assert (
        result.created_edge.id
        == (await graph_store.find_edge_by_natural_key(new, old, "supersedes")).id
    )
