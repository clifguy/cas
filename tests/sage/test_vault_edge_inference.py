"""Behavior at the inference/staging boundary of an effective vocabulary."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from sage.api.errors import SAGEError
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType, RationaleKind, ResolutionPolicy
from sage.models.schemas import Document, LinkRequest, StagingEdge
from sage.services.batch_inference import InferenceItem, plan_batch_edges, resolve_and_execute
from sage.services.filename_parser import ParsedMetadata
from sage.services.graph_ops import GraphOpsService
from sage.services.identifier_mention_inference import infer_identifier_mentions_for_document
from sage.services.lifecycle import LifecycleService
from sage.services.staging_edges import StagingEdgesService

SOURCE = "11223344_workflow"
TARGET = "11223344_content"


async def _seed(graph_store):
    for doc_id, doc_type in [(SOURCE, "checklist"), (TARGET, "design_spec")]:
        now = datetime.now(timezone.utc)
        await graph_store.insert_document(
            Document(
                id=doc_id,
                title=doc_id,
                doc_type=doc_type,
                lifecycle_status="active",
                tags=["PV06"],
                created_at=now,
                updated_at=now,
                source_type="markdown",
                source_path=f"{doc_id}.md",
                source_content_hash="sha256:" + "0" * 64,
                adapter_version="1.0.0",
                created_by="fixture",
                last_modified_by="fixture",
            )
        )


def _registry(*entries):
    return EdgeTypeRegistry(
        {
            EdgeType.SUPERSEDES: ResolutionPolicy.NONE,
            EdgeType.REFERENCES: ResolutionPolicy.TRANSITIVE_BOTH,
            **dict(entries),
        }
    )


def _assign(config, edge_type, tier, method, **rule_settings):
    return config.model_copy(
        update={
            "edge_inference": {
                "tier_assignments": [
                    {
                        "edge_type": edge_type,
                        "tier": tier,
                        "inference_rules": [{"method": method, **rule_settings}],
                    }
                ]
            }
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("edge_type", "declared", "assigned", "tier"),
    [
        (EdgeType.COVERS, False, True, 2),
        (EdgeType.COVERS, True, False, 2),
        (EdgeType.COVERS, True, True, 2),
        (EdgeType.BUNDLES_WITH, True, True, 1),
        (EdgeType.RETRACTS, True, True, 2),
    ],
    ids=[
        "missing",
        "declaration-only",
        "declared-covers",
        "automatic-auxiliary",
        "incompatible-lineage",
    ],
)
async def test_filename_rule_respects_effective_vocabulary(
    graph_store, minimal_config, lock_manager, edge_type, declared, assigned, tier
):
    await _seed(graph_store)
    config = (
        _assign(minimal_config, edge_type, tier, "filename_code_match")
        if assigned
        else minimal_config
    )
    entries = [(edge_type, ResolutionPolicy.TRANSITIVE_TARGET)] if declared else []
    ops = GraphOpsService(graph_store, config, _registry(*entries))
    plan = await plan_batch_edges(
        scan_items=[
            InferenceItem(
                SOURCE,
                False,
                ParsedMetadata(
                    title="Checklist",
                    doc_type="checklist",
                    codes=["PV06"],
                ),
            )
        ],
        vault_services=SimpleNamespace(
            config=config,
            graph_store=graph_store,
            graph_ops_service=ops,
        ),
    )
    lifecycle = LifecycleService(graph_store, lock_manager, config)
    for _ in range(2):
        await resolve_and_execute(
            plan,
            {},
            graph_store,
            ops,
            lifecycle,
            lock_manager,
        )

    staging = await graph_store.list_staging_edges()
    production = await graph_store.get_edges_by_source(SOURCE)
    if not declared or not assigned or edge_type == EdgeType.RETRACTS:
        assert plan.edges == []
        assert staging == production == []
    elif tier == 2:
        (candidate,) = staging
        assert (candidate.source_id, candidate.target_id, candidate.edge_type) == (
            SOURCE,
            TARGET,
            edge_type,
        )
        assert production == []
    else:
        (edge,) = production
        assert (edge.source_id, edge.target_id, edge.edge_type) == (SOURCE, TARGET, edge_type)
        assert edge.rationale_kind == RationaleKind.FILENAME_CODE_MATCH
        assert edge.resolution_policy == ResolutionPolicy.TRANSITIVE_TARGET
        assert edge.source_valid_from_version is None
        assert edge.target_valid_from_version == TARGET
        assert staging == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", [1, 2])
async def test_identifier_rule_emits_assigned_auxiliary_type(graph_store, minimal_config, tier):
    await _seed(graph_store)
    config = _assign(
        minimal_config,
        EdgeType.INSTANTIATED_FROM,
        tier,
        "identifier_mention",
        patterns=[
            {"regex": r"\bPV\d+\b", "target_tags": ["{id}"], "target_doc_type": "design_spec"}
        ],
    )
    ops = GraphOpsService(
        graph_store,
        config,
        _registry(
            (EdgeType.INSTANTIATED_FROM, ResolutionPolicy.TRANSITIVE_SOURCE),
        ),
    )
    result = await infer_identifier_mentions_for_document(
        source_doc_id=SOURCE,
        body_text="Data for PV06",
        edge_inference_config=config.edge_inference,
        graph_store=graph_store,
        graph_ops_service=ops,
        resolution_states=frozenset({"active"}),
    )
    if tier == 1:
        assert result.edges_created == 1
        (edge,) = await graph_store.get_edges_by_source(SOURCE)
        assert (edge.edge_type, edge.rationale_kind, edge.resolution_policy) == (
            EdgeType.INSTANTIATED_FROM,
            RationaleKind.REFERENCES_MENTION,
            ResolutionPolicy.TRANSITIVE_SOURCE,
        )
        assert edge.source_valid_from_version == SOURCE
        assert edge.target_valid_from_version is None
    else:
        (staged,) = await graph_store.list_staging_edges()
        assert (staged.edge_type, staged.source_id, staged.target_id) == (
            EdgeType.INSTANTIATED_FROM,
            SOURCE,
            TARGET,
        )
        assert await graph_store.get_edges_by_source(SOURCE) == []


@pytest.mark.asyncio
async def test_legacy_confirmation_freezes_policy_and_preserves_manual_replay(
    graph_store, minimal_config
):
    await _seed(graph_store)
    service = StagingEdgesService(graph_store, minimal_config)
    staging = StagingEdge(
        id=str(uuid4()),
        source_id=SOURCE,
        target_id=TARGET,
        edge_type=EdgeType.COVERS,
        inference_evidence="[filename_code_match] PV06",
        created_at=datetime.now(timezone.utc),
    )
    await graph_store.insert_staging_edge(staging)
    first = await service.confirm_staging_edge(staging.id)
    edge = await graph_store.get_edge(first.production_edge_id)
    assert edge.resolution_policy == ResolutionPolicy.TRANSITIVE_BOTH
    assert (edge.source_valid_from_version, edge.target_valid_from_version) == (SOURCE, TARGET)
    assert edge.rationale_kind == RationaleKind.FILENAME_CODE_MATCH
    await graph_store.delete_edge(edge.id)

    ops = GraphOpsService(graph_store, minimal_config)
    manual, _ = await ops._create_edge(
        LinkRequest(
            source_id=SOURCE,
            target_id=TARGET,
            edge_type=EdgeType.COVERS,
            source_valid_from_version=SOURCE,
            target_valid_from_version=TARGET,
            rationale="Curated",
        )
    )
    await graph_store.insert_staging_edge(staging)
    replay = await service.confirm_staging_edge(staging.id)
    assert replay.production_edge_id == manual.id
    assert await graph_store.get_edge(manual.id) == manual
    assert (await service.list_staging_edges()).items == []


@pytest.mark.asyncio
async def test_unwritable_confirmation_keeps_candidate_for_dismissal(graph_store, minimal_config):
    await _seed(graph_store)
    service = StagingEdgesService(graph_store, minimal_config)
    candidate = StagingEdge(
        id=str(uuid4()),
        source_id=SOURCE,
        target_id=TARGET,
        edge_type=EdgeType.SYNC_TARGET,
        inference_evidence="Pending disposition",
        created_at=datetime.now(timezone.utc),
    )
    await graph_store.insert_staging_edge(candidate)

    with pytest.raises(SAGEError, match="sync_target"):
        await service.update_staging_edge(candidate.id, "confirm")
    assert (await service.list_staging_edges()).items == [candidate]
    assert await graph_store.get_edges_by_source(SOURCE) == []
    result = await service.update_staging_edge(candidate.id, "dismiss")
    assert result.dismissed
    assert await graph_store.list_staging_edges() == []


@pytest.mark.asyncio
async def test_stale_plan_and_confirmation_revalidate_live_availability(
    graph_store, minimal_config, lock_manager
):
    from sage.services.edge_inference_rules import InferenceVocabulary

    await _seed(graph_store)
    config = _assign(minimal_config, EdgeType.COVERS, 2, "filename_code_match")
    registry = _registry((EdgeType.COVERS, ResolutionPolicy.TRANSITIVE_TARGET))
    writer = GraphOpsService(graph_store, config, registry)
    plan = await plan_batch_edges(
        scan_items=[
            InferenceItem(
                SOURCE,
                False,
                ParsedMetadata(
                    title="Checklist",
                    doc_type="checklist",
                    codes=["PV06"],
                ),
            )
        ],
        vault_services=SimpleNamespace(
            config=config,
            graph_store=graph_store,
            graph_ops_service=writer,
        ),
    )
    lifecycle = LifecycleService(graph_store, lock_manager, config)
    await resolve_and_execute(
        plan,
        {},
        graph_store,
        writer,
        lifecycle,
        lock_manager,
    )
    (candidate,) = await graph_store.list_staging_edges()

    readonly = GraphOpsService(
        graph_store,
        config,
        inference_vocabulary=InferenceVocabulary(
            registry,
            unavailable=frozenset({EdgeType.COVERS}),
        ),
    )
    service = StagingEdgesService(graph_store, config, readonly)
    with pytest.raises(SAGEError, match="covers is unavailable for writes") as refusal:
        await service.confirm_staging_edge(candidate.id)
    assert refusal.value.code == "invalid_parameter"
    assert (await service.list_staging_edges()).items == [candidate]
    assert await graph_store.get_edges_by_source(SOURCE) == []

    await service.dismiss_staging_edge(candidate.id)
    result = await resolve_and_execute(plan, {}, graph_store, readonly, lifecycle, lock_manager)
    assert result.edges_dropped == 1
    assert "covers is unavailable for writes" in result.warnings[0].detail
    assert await graph_store.list_staging_edges() == []


@pytest.mark.asyncio
async def test_legacy_invalid_rule_is_not_replaced_by_covers(graph_store, minimal_config, caplog):
    await _seed(graph_store)
    config = _assign(minimal_config, EdgeType.RETRACTS, 2, "filename_code_match")
    ops = GraphOpsService(graph_store, config)
    plan = await plan_batch_edges(
        scan_items=[
            InferenceItem(
                SOURCE,
                False,
                ParsedMetadata(
                    title="Checklist",
                    doc_type="checklist",
                    codes=["PV06"],
                ),
            )
        ],
        vault_services=SimpleNamespace(
            config=config,
            graph_store=graph_store,
            graph_ops_service=ops,
        ),
    )
    assert plan.edges == []
    assert "filename_code_match cannot infer retracts" in caplog.text


@pytest.mark.parametrize("manual", [3, 3.0])
@pytest.mark.parametrize("other_method", [None, "identifier_mention"])
def test_conflicting_assignments_withhold_only_the_ambiguous_type(other_method, caplog, manual):
    from sage.services.edge_inference_rules import InferenceVocabulary, effective_rules

    other = {"edge_type": "covers", "tier": manual}
    if other_method:
        other.update(
            tier=2.0 if isinstance(manual, float) else 2, inference_rules=[{"method": other_method}]
        )
    config = {
        "tier_assignments": [
            {"edge_type": name, "tier": 1, "inference_rules": [{"method": "filename_code_match"}]}
            for name in ("covers", "bundles_with")
        ]
        + [other]
    }
    rules = effective_rules(config, "filename_code_match", InferenceVocabulary())
    assert [(name, tier) for name, tier, _ in rules] == [(EdgeType.BUNDLES_WITH, 1)]
    assert "conflicting tiers" in caplog.text


@pytest.mark.asyncio
async def test_confirmation_rechecks_lineage_at_insertion(
    graph_store, minimal_config, lock_manager, monkeypatch
):
    from sage.models.schemas import SetLifecycleRequest

    await _seed(graph_store)
    competing_id = "11223344_successor"
    source = await graph_store.get_document(SOURCE)
    await graph_store.insert_document(
        source.model_copy(update={"id": competing_id, "source_path": "successor.md"})
    )
    candidate = StagingEdge(
        id=str(uuid4()),
        source_id=SOURCE,
        target_id=TARGET,
        edge_type=EdgeType.SUPERSEDES,
        inference_evidence="[version_chain] review",
        created_at=datetime.now(timezone.utc),
    )
    await graph_store.insert_staging_edge(candidate)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)
    insert = graph_store.insert_edge

    async def interleaved(edge, **kwargs):
        await lifecycle._set_lifecycle(
            TARGET, SetLifecycleRequest(action="supersede", successor_id=competing_id)
        )
        return await insert(edge, **kwargs)

    monkeypatch.setattr(graph_store, "insert_edge", interleaved)
    service = StagingEdgesService(graph_store, minimal_config)
    with pytest.raises(SAGEError, match="fork"):
        await service.confirm_staging_edge(candidate.id)
    assert await graph_store.list_staging_edges() == [candidate]
    (stored,) = await graph_store.get_edges_by_target(TARGET)
    assert stored.source_id == competing_id


@pytest.mark.parametrize("selector", ["pattern", "source_segment", "target_segment"])
def test_unsupported_filename_selector_never_broadens_a_match(selector, caplog):
    from sage.services.batch_inference import EdgeInferenceEngine
    from sage.services.edge_inference_rules import InferenceVocabulary

    items = [
        InferenceItem(
            SOURCE, False, ParsedMetadata(title="Workflow", doc_type="checklist", codes=["PV06"])
        ),
        InferenceItem(
            TARGET, False, ParsedMetadata(title="Content", doc_type="design_spec", codes=["PV06"])
        ),
    ]
    rule = {"method": "filename_code_match"}
    config = {
        "tier_assignments": [{"edge_type": "bundles_with", "tier": 1, "inference_rules": [rule]}]
    }
    vocab = InferenceVocabulary(
        _registry((EdgeType.BUNDLES_WITH, ResolutionPolicy.TRANSITIVE_BOTH))
    )

    def plan():
        return EdgeInferenceEngine(config, vocab).build_edge_plan(items, []).edges

    (valid,) = plan()
    assert valid.edge_type == EdgeType.BUNDLES_WITH
    rule[selector] = "^NEVER$" if selector == "pattern" else "project"
    assert plan() == []
    assert selector in caplog.text


@pytest.mark.asyncio
async def test_staged_extension_excludes_competing_writes_until_commit(
    graph_store, minimal_config, monkeypatch
):
    from psycopg.errors import LockNotAvailable

    await _seed(graph_store)
    candidate = StagingEdge(
        id=str(uuid4()),
        source_id=SOURCE,
        target_id=TARGET,
        edge_type=EdgeType.SUPERSEDES,
        inference_evidence="[version_chain] review",
        created_at=datetime.now(timezone.utc),
    )
    await graph_store.insert_staging_edge(candidate)
    insert = graph_store._exec_insert_edge
    contention = []

    async def try_writer():
        async with graph_store._pool.connection() as other:
            async with other.transaction():
                await other.execute("LOCK TABLE edges IN ROW EXCLUSIVE MODE NOWAIT")

    async def during_promotion(conn, edge):
        with pytest.raises(LockNotAvailable):
            await try_writer()
        contention.append(edge.id)
        await insert(conn, edge)

    await try_writer()
    monkeypatch.setattr(graph_store, "_exec_insert_edge", during_promotion)
    result = await StagingEdgesService(graph_store, minimal_config).confirm_staging_edge(
        candidate.id
    )
    assert contention == [result.production_edge_id]
    assert await graph_store.list_staging_edges() == []
    assert (await graph_store.get_edge(result.production_edge_id)).target_id == TARGET
    await try_writer()


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["lifecycle", "ingest", "batch"])
async def test_concurrent_supersession_loser_cannot_fork_promotion(
    graph_store, minimal_config, lock_manager, monkeypatch, writer
):
    import asyncio

    from sage.adapters.interfaces import LineageConflict
    from sage.models.schemas import SetLifecycleRequest
    from sage.services.batch_inference import EdgePlan, PlannedEdge

    await _seed(graph_store)
    source = await graph_store.get_document(SOURCE)
    other = source.model_copy(update={"id": "11223344_other", "source_path": "other.md"})
    if writer != "ingest":
        await graph_store.insert_document(other)
    candidate = StagingEdge(
        id=str(uuid4()),
        source_id=SOURCE,
        target_id=TARGET,
        edge_type=EdgeType.SUPERSEDES,
        inference_evidence="[version_chain] review",
        created_at=datetime.now(timezone.utc),
    )
    await graph_store.insert_staging_edge(candidate)
    graph = GraphOpsService(graph_store, minimal_config)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)
    target = await graph_store.get_document(TARGET)
    transition = lifecycle.prepare_supersede(target, other.id)
    insert = graph_store._exec_insert_edge
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def pause_promotion(conn, edge):
        if edge.source_id == SOURCE:
            started.set()
            await proceed.wait()
        await insert(conn, edge)

    async def compete():
        if writer == "lifecycle":
            with pytest.raises(SAGEError, match="fork"):
                await lifecycle._set_lifecycle(
                    TARGET, SetLifecycleRequest(action="supersede", successor_id=other.id)
                )
        elif writer == "ingest":
            with pytest.raises(LineageConflict):
                await graph_store.insert_with_supersede_atomic(
                    other, TARGET, transition.predecessor_updates, transition.edge
                )
            assert await graph_store.get_document(other.id) is None
        else:
            plan = EdgePlan(
                edges=[PlannedEdge(other.id, TARGET, EdgeType.SUPERSEDES, 1, "version_chain", "v2")]
            )
            result = await resolve_and_execute(
                plan, {}, graph_store, graph, lifecycle, lock_manager
            )
            assert result.edges_dropped == 1
            assert "fork" in result.warnings[0].detail

    monkeypatch.setattr(graph_store, "_exec_insert_edge", pause_promotion)
    service = StagingEdgesService(graph_store, minimal_config, graph)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        confirmation = tasks.create_task(service.confirm_staging_edge(candidate.id))
        await started.wait()
        loser = tasks.create_task(compete())
        try:
            for _ in range(200):
                rows = await graph_store._fetch_rows(
                    "SELECT 1 FROM pg_locks WHERE relation = 'edges'::regclass AND NOT granted"
                )
                if rows:
                    break
                await asyncio.sleep(0.01)
            assert rows and not loser.done()
        finally:
            proceed.set()
    (edge,) = await graph_store.get_edges_by_target(TARGET)
    assert edge.id == confirmation.result().production_edge_id
    assert await graph_store.list_staging_edges() == []
    assert (await graph_store.get_document(TARGET)).lifecycle_status == target.lifecycle_status


@pytest.mark.asyncio
async def test_replay_counts_only_new_staging_rows(graph_store, minimal_config, lock_manager):
    from sage.services.batch_inference import EdgePlan, PlannedEdge

    await _seed(graph_store)
    ops = GraphOpsService(graph_store, minimal_config)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)
    plan = EdgePlan(
        edges=[
            PlannedEdge(SOURCE, TARGET, EdgeType.BUNDLES_WITH, 2, "filename_code_match", "matched")
        ]
    )

    async def execute():
        return await resolve_and_execute(plan, {}, graph_store, ops, lifecycle, lock_manager)

    assert (await execute()).edges_staged == {"bundles_with": 1}
    (first,) = await graph_store.list_staging_edges()
    replay = await execute()
    assert replay.edges_staged == {}
    assert replay.edges_dropped == 0
    assert await graph_store.list_staging_edges() == [first]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [RationaleKind.MANUAL, RationaleKind.VERSION_CHAIN])
async def test_repair_can_replace_only_its_own_inferred_links(
    graph_store, minimal_config, lock_manager, kind
):
    from sage.services.batch_inference import EdgePlan, PlannedEdge, PlannedEdgeRemoval

    await _seed(graph_store)
    source = await graph_store.get_document(SOURCE)
    middle = source.model_copy(update={"id": "11223344_middle", "source_path": "middle.md"})
    await graph_store.insert_document(middle)
    ops = GraphOpsService(graph_store, minimal_config)
    original, _ = await ops._create_edge(
        LinkRequest(
            source_id=SOURCE,
            target_id=TARGET,
            edge_type=EdgeType.SUPERSEDES,
            rationale_kind=kind,
            rationale="earlier link",
        )
    )
    plan = EdgePlan(
        edges=[
            PlannedEdge(
                SOURCE,
                middle.id,
                EdgeType.SUPERSEDES,
                1,
                "version_chain",
                "v3",
                repair_group="report",
            ),
            PlannedEdge(
                middle.id,
                TARGET,
                EdgeType.SUPERSEDES,
                1,
                "version_chain",
                "v2",
                repair_group="report",
            ),
        ],
        removals=[
            PlannedEdgeRemoval(original.id, SOURCE, TARGET, EdgeType.SUPERSEDES, "repair", "report")
        ],
    )
    result = await resolve_and_execute(
        plan,
        {},
        graph_store,
        ops,
        LifecycleService(graph_store, lock_manager, minimal_config),
        lock_manager,
    )
    if kind == RationaleKind.MANUAL:
        assert result.edges_removed == 0
        assert await graph_store.get_edge(original.id) == original
        assert await graph_store.get_edges_by_source(middle.id) == []
        assert (
            await graph_store.get_document(middle.id)
        ).lifecycle_status == middle.lifecycle_status
    else:
        assert result.edges_removed == 1
        assert result.edges_created == {"supersedes": 2}
        assert await graph_store.get_edge(original.id) is None
        (newest,) = await graph_store.get_edges_by_source(SOURCE)
        (earlier,) = await graph_store.get_edges_by_source(middle.id)
        assert newest.target_id == middle.id and earlier.target_id == TARGET


@pytest.mark.asyncio
async def test_repair_rejects_partial_chain(graph_store, minimal_config, lock_manager):
    ops = GraphOpsService(graph_store, minimal_config)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)

    def mk(v):
        return "11223344_v" + str(v)

    def item(v):
        return InferenceItem(
            mk(v),
            v in [1, 3],
            ParsedMetadata(title="Reports", doc_type="design_spec", version="v" + str(v)),
        )

    now = datetime.now(timezone.utc)

    def doc(v):
        return Document(
            id=mk(v),
            title="Reports" if v != 5 else "Renamed",
            doc_type="design_spec",
            lifecycle_status="active",
            tags=[],
            created_at=now,
            updated_at=now,
            source_type="markdown",
            source_path=f"{mk(v)}.md",
            source_content_hash="sha256:" + str(v) * 64,
            adapter_version="1.0.0",
            created_by="fixture",
            last_modified_by="fixture",
            version_label="v" + str(v),
        )

    for v in [1, 3, 5]:
        await graph_store.insert_document(doc(v))
    for a, b, kind in [(3, 1, RationaleKind.VERSION_CHAIN), (5, 3, RationaleKind.MANUAL)]:
        await graph_store.supersede_atomic(
            mk(b),
            {"lifecycle_status": "archived"},
            lifecycle.prepare_supersede(
                await graph_store.get_document(mk(b)), mk(a), rationale_kind=kind
            ).edge,
        )
    plan = await plan_batch_edges(
        scan_items=[item(2), item(4)],
        vault_services=SimpleNamespace(
            graph_store=graph_store, graph_ops_service=ops, config=minimal_config
        ),
    )
    assert len(plan.edges) == 3 and len(plan.removals) == 1
    for v in [2, 4]:
        await graph_store.insert_document(doc(v))

    async def snapshot():
        return [
            (await graph_store.get_document(mk(v)), await graph_store.get_edges_by_source(mk(v)))
            for v in range(1, 6)
        ]

    before = await snapshot()
    result = await resolve_and_execute(plan, {}, graph_store, ops, lifecycle, lock_manager)
    assert await snapshot() == before
    assert result.edges_created == {} and result.edges_removed == 0 and result.edges_dropped == 3
    assert any("fork" in w.detail for w in result.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["existing", "late", "valid"])
async def test_force_admission(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
    monkeypatch,
    scenario,
):
    from sage.api.errors import InvalidParameterError
    from sage.config import VaultConfig
    from sage.models.schemas import IngestRequest
    from tests.sage.test_supersede_precondition_table_driven import _build_services, _seed_file

    config = VaultConfig.model_validate(minimal_vault_config_dict)
    _, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    docs = {}
    for name in ["old", "first", "other", "new"]:
        _seed_file(tmp_vault_dir, name + ".md", "# " + name + "\n\n" + name + " body.")
        if name != "new":
            docs[name] = (
                await ingestion.ingest(IngestRequest(source=name + ".md", source_type="markdown"))
            ).document.id

    async def promote():
        cand = StagingEdge(
            id=str(uuid4()),
            source_id=docs["first"],
            target_id=docs["old"],
            edge_type=EdgeType.SUPERSEDES,
            inference_evidence="[version_chain] two",
            created_at=datetime.now(timezone.utc),
        )
        await graph_store.insert_staging_edge(cand)
        await StagingEdgesService(graph_store, config).confirm_staging_edge(cand.id)

    before = await graph_store.get_document(docs["other"])
    request = IngestRequest(
        source="other.md",
        source_type="markdown",
        predecessor_id=docs["old"],
        force=True,
        metadata={"title": "Changed", "tags": ["updated"]},
    )
    if scenario == "valid":
        result = await ingestion.ingest(request)
        assert result.document.id == before.id and result.document.title == "Changed"
        assert result.document.processing_coverage.attempt == before.processing_coverage.attempt + 1
        assert (await graph_store.get_document(docs["old"])).lifecycle_status == "archived"
        assert (await graph_store.get_edges_by_target(docs["old"]))[0].source_id == before.id
        return
    if scenario == "late":
        admit = graph_store.insert_with_supersede_atomic

        async def race(*args, **kwargs):
            await promote()
            return await admit(*args, **kwargs)

        monkeypatch.setattr(graph_store, "insert_with_supersede_atomic", race)
    else:
        await promote()
        for name in ["new", "other"]:
            with pytest.raises(InvalidParameterError):
                await ingestion.ingest(
                    request.model_copy(
                        update={"source": name + ".md", "force": name == "other", "dry_run": True}
                    )
                )
    with pytest.raises(InvalidParameterError) as error:
        await ingestion.ingest(request)
    assert "predecessor_id" in str(error.value)
    assert await graph_store.get_document(before.id) == before
    assert (await graph_store.get_document(docs["old"])).lifecycle_status == "active"
    (edge,) = await graph_store.get_edges_by_target(docs["old"])
    assert edge.source_id == docs["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["reserved", "fork", "cycle", "reuse_fork"])
async def test_reject_before_retention(
    tmp_vault_dir,
    tmp_path,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
    condition,
):
    import copy

    from pydantic import ValidationError

    from sage.api.errors import InvalidParameterError, ReservedTransitionError
    from sage.config import VaultConfig
    from sage.models.schemas import IngestRequest
    from sage.services.batch_inference import EdgePlan, PlannedEdge
    from tests.sage.test_supersede_precondition_table_driven import _build_services, _seed_file

    raw = copy.deepcopy(minimal_vault_config_dict)
    if condition == "reserved":
        row = next(
            r
            for r in raw["lifecycle"]["transitions"]
            if r["action"] == "supersede" and r["from_state"] == "active"
        )
        row["to_state"] = "relocated"
        with pytest.raises(ValidationError):
            VaultConfig.model_validate(raw)
    config = VaultConfig.model_validate(raw, context={"lifecycle_validation": "warn"})
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    ops = GraphOpsService(graph_store, config)
    docs = {}
    for name in ("old", "a", "b", "reuse"):
        _seed_file(tmp_vault_dir, name + ".md", f"# {name}\n\n{name} body.")
        docs[name] = (
            await ingestion.ingest(IngestRequest(source=name + ".md", source_type="markdown"))
        ).document.id
    external = tmp_path / "external.md"
    external.write_text("# External\n\nNew external bytes.")
    links = {
        "fork": [("a", "old")],
        "cycle": [("old", "a"), ("a", "old")],
        "reuse_fork": [("reuse", "a")],
    }
    for src, tgt in links.get(condition, []):
        _, created = await ops._create_edge(
            LinkRequest(
                source_id=docs[src],
                target_id=docs[tgt],
                edge_type=EdgeType.SUPERSEDES,
                rationale="existing",
            )
        )
        assert created

    async def snapshot():
        return (
            set(tmp_vault_dir.rglob("*")),
            {d.id: d for d in await graph_store.list_all_documents()},
            {d: await graph_store.get_edges_by_source(d) for d in docs.values()},
        )

    before = await snapshot()
    if condition == "reserved":
        with pytest.raises(ReservedTransitionError):
            lifecycle.prepare_supersede(await graph_store.get_document(docs["old"]), docs["reuse"])
        plan = EdgePlan(
            edges=[
                PlannedEdge(
                    docs["reuse"], docs["old"], EdgeType.SUPERSEDES, 1, "version_chain", "v2"
                )
            ]
        )
        result = await resolve_and_execute(plan, {}, graph_store, ops, lifecycle, lock_manager)
        assert result.edges_dropped == 1 and "relocated" in result.warnings[0].detail
        assert await snapshot() == before
    for force in [True] if condition == "reuse_fork" else [False, True]:
        for dry in [True, False]:
            request = IngestRequest(
                source="reuse.md" if force else str(external),
                force=force,
                source_type="markdown",
                predecessor_id=docs["old"],
                dry_run=dry,
            )
            with pytest.raises(
                ReservedTransitionError if condition == "reserved" else InvalidParameterError
            ) as caught:
                await ingestion.ingest(request)
            if condition != "reserved":
                assert caught.value.detail["parameter"] == "predecessor_id"
            assert await snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [None, 3, 3.0])
async def test_numeric_tiers_control_automatic_storage(
    graph_store, lock_manager, minimal_vault_config_dict, manual
):
    import json
    from pathlib import Path

    from jsonschema import validate

    from sage.config import VaultConfig

    await _seed(graph_store)
    assignments = [
        {
            "edge_type": "bundles_with",
            "tier": 1.0,
            "inference_rules": [{"method": "filename_code_match"}],
        }
    ]
    if manual is not None:
        assignments.append({"edge_type": "bundles_with", "tier": manual})
    rules = {"tier_assignments": assignments}
    validate(rules, json.loads(Path("docs/fs/sage/edge_inference.schema.json").read_text()))
    config = VaultConfig.model_validate(dict(minimal_vault_config_dict, edge_inference=rules))
    ops = GraphOpsService(
        graph_store, config, _registry((EdgeType.BUNDLES_WITH, ResolutionPolicy.TRANSITIVE_BOTH))
    )
    plan = await plan_batch_edges(
        scan_items=[
            InferenceItem(
                SOURCE,
                False,
                ParsedMetadata(title="Checklist", doc_type="checklist", codes=["PV06"]),
            )
        ],
        vault_services=SimpleNamespace(
            config=config, graph_store=graph_store, graph_ops_service=ops
        ),
    )
    result = await resolve_and_execute(
        plan,
        {},
        graph_store,
        ops,
        LifecycleService(graph_store, lock_manager, config),
        lock_manager,
    )
    rows = await graph_store.get_edges_by_source(SOURCE)
    if manual is None:
        assert result.edges_created == {"bundles_with": 1}
        assert [(e.edge_type, e.target_id) for e in rows] == [(EdgeType.BUNDLES_WITH, TARGET)]
    else:
        assert result.edges_created == {} and rows == []
    assert await graph_store.list_staging_edges() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,second",
    [
        (("Report|Part", "P"), ("Report", "part|P")),
        (("Report", None), ("Report", "")),
    ],
)
async def test_independent_chain_repairs(graph_store, minimal_config, lock_manager, first, second):
    """A curated chain stages both links even when the other chain repairs automatically."""
    # Both fixtures must exercise a collision under the former encoding.
    assert first != second
    assert f"{first[0].lower()}|{first[1] or ''}" == f"{second[0].lower()}|{second[1] or ''}"
    ops = GraphOpsService(graph_store, minimal_config)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)
    now = datetime.now(timezone.utc)
    incoming = []
    for prefix, (title, project), kind in [
        ("a", first, RationaleKind.VERSION_CHAIN),
        ("b", second, RationaleKind.MANUAL),
    ]:
        versions = {}
        for version in (1, 2, 3):
            name = f"11223344_{prefix}{version}"
            doc = Document(
                id=name,
                title=title,
                project=project,
                doc_type="design_spec",
                lifecycle_status="active",
                tags=[],
                created_at=now,
                updated_at=now,
                source_type="markdown",
                source_path=f"{name}.md",
                source_content_hash="sha256:" + prefix * 63 + str(version),
                adapter_version="1.0.0",
                created_by="fixture",
                last_modified_by="fixture",
                version_label=f"v{version}",
            )
            versions[version] = doc
            if version == 2:
                incoming.append(doc)
            else:
                await graph_store.insert_document(doc)
        await graph_store.supersede_atomic(
            versions[1].id,
            {"lifecycle_status": "archived"},
            lifecycle.prepare_supersede(versions[1], versions[3].id, rationale_kind=kind).edge,
        )
    plan = await plan_batch_edges(
        scan_items=[
            InferenceItem(
                doc.id,
                False,
                ParsedMetadata(
                    title=doc.title, project=doc.project, doc_type=doc.doc_type, version="v2"
                ),
            )
            for doc in incoming
        ],
        vault_services=SimpleNamespace(
            graph_store=graph_store, graph_ops_service=ops, config=minimal_config
        ),
    )
    for doc in incoming:
        await graph_store.insert_document(doc)
    result = await resolve_and_execute(plan, {}, graph_store, ops, lifecycle, lock_manager)
    assert result.edges_dropped == 0
    assert result.edges_created == {"supersedes": 2}
    assert result.edges_removed == 1
    assert result.edges_staged == {"supersedes": 2}
    assert {(row.source_id, row.target_id) for row in await graph_store.list_staging_edges()} == {
        ("11223344_b3", "11223344_b2"),
        ("11223344_b2", "11223344_b1"),
    }
    (manual,) = await graph_store.get_edges_by_source("11223344_b3")
    assert manual.target_id == "11223344_b1"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["ingest", "force", "lifecycle", "promotion", "batch"])
async def test_stored_branch_does_not_block_a_new_head(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_config,
    route,
):
    """A document with two predecessors can still be revised on every path."""
    from sage.models.schemas import IngestRequest, SetLifecycleRequest
    from sage.services.batch_inference import EdgePlan, PlannedEdge
    from tests.sage.test_supersede_precondition_table_driven import _build_services, _seed_file

    lifecycle, ingestion = _build_services(
        minimal_config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    ops = GraphOpsService(graph_store, minimal_config)
    docs = {}
    for name in ("a", "b", "head", "next"):
        _seed_file(tmp_vault_dir, name + ".md", f"# {name}\n\n{name} body.")
        if name == "next" and route == "ingest":
            continue
        docs[name] = (
            await ingestion.ingest(IngestRequest(source=name + ".md", source_type="markdown"))
        ).document.id
    for older in ("a", "b"):
        await ops._create_edge(
            LinkRequest(
                source_id=docs["head"],
                target_id=docs[older],
                edge_type=EdgeType.SUPERSEDES,
                rationale="consolidated",
            )
        )
    assert len(await graph_store.get_edges_by_source(docs["head"])) == 2

    if route in ("ingest", "force"):
        for dry in (True, False):
            result = await ingestion.ingest(
                IngestRequest(
                    source="next.md",
                    source_type="markdown",
                    predecessor_id=docs["head"],
                    force=route == "force",
                    dry_run=dry,
                )
            )
        successor = result.document.id
    else:
        successor = docs["next"]
        if route == "lifecycle":
            for dry in (True, False):
                await lifecycle._set_lifecycle(
                    docs["head"],
                    SetLifecycleRequest(action="supersede", successor_id=successor, dry_run=dry),
                )
        elif route == "promotion":
            candidate = StagingEdge(
                id=str(uuid4()),
                source_id=successor,
                target_id=docs["head"],
                edge_type=EdgeType.SUPERSEDES,
                inference_evidence="[version_chain] review",
                created_at=datetime.now(timezone.utc),
            )
            await graph_store.insert_staging_edge(candidate)
            await StagingEdgesService(graph_store, minimal_config, ops).confirm_staging_edge(
                candidate.id
            )
        else:
            plan = EdgePlan(
                edges=[
                    PlannedEdge(
                        successor, docs["head"], EdgeType.SUPERSEDES, 1, "version_chain", "v2"
                    )
                ]
            )
            result = await resolve_and_execute(plan, {}, graph_store, ops, lifecycle, lock_manager)
            assert result.edges_created == {"supersedes": 1}
    (edge,) = await graph_store.get_edges_by_target(docs["head"])
    assert edge.source_id == successor
    assert len(await graph_store.get_edges_by_source(docs["head"])) == 2


@pytest.mark.parametrize(
    "pairs, source, refusal",
    [
        ([("c", "a"), ("c", "b")], "d", None),
        ([("c", "a"), ("c", "b")], None, None),
        ([("x", "d"), ("y", "d")], "d", None),
        ([("e", "c")], "d", "fork"),
        ([("e", "c")], None, "fork"),
        ([("d", "e")], "d", "fork"),
        ([], "c", "cycle"),
        # The successor sits on the second branch of the predecessor's history.
        ([("c", "a"), ("c", "d")], "d", "cycle"),
        ([("c", "a"), ("c", "b"), ("b", "d")], "d", "cycle"),
    ],
)
def test_join_refuses_only_what_the_link_creates(pairs, source, refusal):
    from sage.adapters.interfaces import LineageConflict, check_linear_join

    if refusal is None:
        check_linear_join("c", source, pairs)
    else:
        with pytest.raises(LineageConflict, match=refusal):
            check_linear_join("c", source, pairs)


@pytest.mark.parametrize(
    "edge_type, tier, rules, covers, chain",
    [
        ("covers", 2, [{"method": "filename_code_match", "source_segment": "code"}], 2, 1),
        # The built-in match ignores the selector, so it must stay a suggestion.
        ("covers", 1, [{"method": "filename_code_match", "pattern": "^x$"}], 2, 1),
        ("covers", 1, [{"method": "filename_code_match"}], 1, 1),
        ("covers", 2, [{"method": "identifier_mention"}], 2, 1),
        ("covers", 3, None, None, 1),
        ("supersedes", 1, [{"method": "version_chain", "pattern": "v{N}"}], 2, 1),
        ("supersedes", 2, [{"method": "version_chain", "pattern": "v{N}"}], 2, 2),
        ("supersedes", 1, None, 2, 1),
        ("supersedes", 1, [{"method": "re_ingestion"}], 2, 1),
        ("supersedes", 3, None, 2, None),
        ("bundles_with", 2, [{"method": "filename_code_match", "pattern": "x"}], None, 1),
    ],
)
def test_assignment_does_not_silently_disable_a_built_in_rule(
    edge_type, tier, rules, covers, chain
):
    import json
    from pathlib import Path

    from jsonschema import validate

    from sage.services.batch_inference import EdgeInferenceEngine

    assignment = {"edge_type": edge_type, "tier": tier}
    if rules is not None:
        assignment["inference_rules"] = rules
    config = {"tier_assignments": [assignment]}
    validate(config, json.loads(Path("docs/fs/sage/edge_inference.schema.json").read_text()))
    items = [
        InferenceItem(
            "wf", False, ParsedMetadata(title="Checks", doc_type="checklist", codes=["PV06"])
        ),
        InferenceItem(
            "spec", False, ParsedMetadata(title="Spec", doc_type="design_spec", codes=["PV06"])
        ),
        *(
            InferenceItem(v, False, ParsedMetadata(title="Report", doc_type="report", version=v))
            for v in ("v1", "v2")
        ),
    ]
    planned = {
        edge.edge_type: edge.tier
        for edge in EdgeInferenceEngine(config).build_edge_plan(items, []).edges
    }
    expected = {EdgeType.COVERS: covers, EdgeType.SUPERSEDES: chain}
    assert planned == {name: value for name, value in expected.items() if value is not None}


def test_identifier_diagnostics_reject_boolean_tier():
    from sage.config import enabled_identifier_mention_patterns

    def patterns(**tier):
        rule = {"method": "identifier_mention", "patterns": [{"regex": "X"}]}
        return enabled_identifier_mention_patterns(
            {"tier_assignments": [{"edge_type": "references", "inference_rules": [rule], **tier}]}
        )

    assert patterns(tier=True) == []
    for accepted in ({"tier": 1}, {"tier": 2.0}, {}):
        assert patterns(**accepted) == [{"regex": "X"}]


@pytest.mark.asyncio
async def test_repair_refuses_a_stale_removal(graph_store, minimal_config, lock_manager):
    from sage.adapters.interfaces import LineageConflict

    await _seed(graph_store)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)
    transition = lifecycle.prepare_supersede(await graph_store.get_document(TARGET), SOURCE)
    before = await graph_store.get_document(TARGET)
    with pytest.raises(LineageConflict, match="original inferred version link"):
        await graph_store.repair_chain_atomic(
            [(str(uuid4()), SOURCE, TARGET)], [(transition.edge, transition.predecessor_updates)]
        )
    assert await graph_store.get_edges_by_target(TARGET) == []
    assert await graph_store.get_document(TARGET) == before


@pytest.mark.asyncio
async def test_repair_waits_for_a_competing_link(
    graph_store, minimal_config, lock_manager, monkeypatch
):
    """A repair that starts while another writer is mid-insert sees that writer's link."""
    import asyncio

    from sage.adapters.interfaces import LineageConflict

    await _seed(graph_store)
    other = (await graph_store.get_document(SOURCE)).model_copy(
        update={"id": "11223344_other", "source_path": "other.md"}
    )
    await graph_store.insert_document(other)
    lifecycle = LifecycleService(graph_store, lock_manager, minimal_config)
    target = await graph_store.get_document(TARGET)
    winner = lifecycle.prepare_supersede(target, SOURCE)
    repair = lifecycle.prepare_supersede(target, other.id)
    insert = graph_store._exec_insert_edge
    started, proceed = asyncio.Event(), asyncio.Event()

    async def pause(conn, edge):
        await insert(conn, edge)
        if edge.source_id == SOURCE:
            started.set()
            await proceed.wait()

    monkeypatch.setattr(graph_store, "_exec_insert_edge", pause)

    async def compete():
        with pytest.raises(LineageConflict, match="fork"):
            await graph_store.repair_chain_atomic([], [(repair.edge, {})])

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(graph_store.insert_edge(winner.edge, require_linear=True))
        await started.wait()
        loser = tasks.create_task(compete())
        try:
            for _ in range(200):
                rows = await graph_store._fetch_rows(
                    "SELECT 1 FROM pg_locks WHERE relation = 'edges'::regclass AND NOT granted"
                )
                if rows or loser.done():
                    break
                await asyncio.sleep(0.01)
            assert rows and not loser.done()
        finally:
            proceed.set()
    (edge,) = await graph_store.get_edges_by_target(TARGET)
    assert edge.source_id == SOURCE
