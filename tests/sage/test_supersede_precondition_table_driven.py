"""The supersede precondition is derived from the vault's transition table.

`IngestionService.ingest` runs a pre-projection fail-fast on the supersede
predecessor's lifecycle state. The fail-fast exists so that pipeline work
stays behind cheap validity checks, and it must agree with the vault's
configured lifecycle transition table by construction rather than by
coincidence: a vault that declares `supersede` from a state other than
`active` gets a transition the table honours, and the fail-fast must not
reject it before the table is consulted.

These tests pin three properties:

- the predicate is table-derived, so a configured non-`active` supersede
  transition works end to end;
- the fail-fast still short-circuits before projection, so the performance
  property that motivated it survives the correctness fix;
- every enforcement point on the ingest surface reports one error code for
  one condition.
"""

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from sage.api.errors import (
    InvalidLifecycleTransitionError,
    SAGEError,
    SupersedeTargetNotActiveError,
)
from sage.config import (
    LifecycleTransition,
    TransitionTable,
    VaultConfig,
    build_transition_table,
)
from sage.models.enums import RationaleKind, SourceType
from sage.models.schemas import IngestRequest, SetLifecycleRequest
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.services.vault_registry import VaultRegistryService
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.test_retracts import _seed_supersedes_chain


def _seed_file(tmp_vault_dir, relative: str, content: str):
    full = tmp_vault_dir / "sources" / relative
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content)
    return full


class _ProjectionSpy:
    """Wraps a source adapter and counts `project()` calls.

    Used to prove the predecessor fail-fast short-circuits before Stage 1
    projection rather than merely returning the right error afterwards.
    """

    def __init__(self, inner):
        self._inner = inner
        self.project_calls = 0

    async def project(self, path, config):
        self.project_calls += 1
        return await self._inner.project(path, config)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _config_allowing_supersede_from(config_dict: dict, *extra_states: str) -> VaultConfig:
    """Return a config whose table permits `supersede` from extra states.

    The base dict already declares `active -> supersede -> archived`; each
    extra state gets its own supersede row landing in `archived`.
    """
    mutated = copy.deepcopy(config_dict)
    for state in extra_states:
        mutated["lifecycle"]["transitions"].append(
            {
                "from_state": state,
                "action": "supersede",
                "to_state": "archived",
                "creates_edge": "supersedes",
            }
        )
    return VaultConfig.model_validate(mutated)


def _build_services(
    config,
    graph_store,
    lock_manager,
    content_store,
    embedding_provider,
    abstraction_provider,
    adapter=None,
):
    """Build a lifecycle + ingestion pair from one config object.

    Both services must share the same config: an ingestion service built
    from a different config than its lifecycle service would exercise two
    different transition tables and make a table-driven assertion
    meaningless.
    """
    lifecycle = LifecycleService(graph_store, lock_manager, config, content_store)
    ingestion = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=content_store,
        embedding_provider=embedding_provider,
        abstraction_provider=abstraction_provider,
        config=config,
        source_adapters={SourceType.MARKDOWN: adapter or MarkdownAdapter()},
        lifecycle_service=lifecycle,
    )
    return lifecycle, ingestion


def test_states_allowing_returns_configured_from_states(minimal_vault_config_dict):
    """`states_allowing` reports exactly the states a table permits.

    Asserted against a strict subset of the declared states: an
    implementation that returned every declared state, or every state
    with any transition at all, would pass a single-state assertion but
    fails this one. `archived` declares `reactivate` and no supersede,
    so it must not appear.
    """
    config = _config_allowing_supersede_from(minimal_vault_config_dict, "completed")
    table = build_transition_table(config)

    assert table.states_allowing("supersede") == ["active", "completed"]
    assert table.states_allowing("reactivate") == ["archived"]
    assert table.states_allowing("no_such_action") == []


def test_states_allowing_excludes_the_ingest_pseudo_state(minimal_vault_config_dict):
    """The `(new)` row is not a state a document can be in.

    `TransitionTable` drops `(new)` rows on construction because they are
    not user-invocable; `states_allowing` inherits that and must never
    offer `(new)` as a state a caller could transition from.

    Anti-coincidental-pass: both `(new)` assertions are satisfied by an
    implementation that returns an empty list for every action, so they
    do not discriminate on their own. The non-empty control below is what
    excludes that rival and makes this a gate rather than a restatement
    of emptiness.
    """
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    table = build_transition_table(config)

    assert table.states_allowing("supersede") == ["active"], (
        "control: a table reporting nothing for every action would "
        "satisfy the `(new)`-absence assertions vacuously"
    )
    assert table.states_allowing("ingest") == []
    assert "(new)" not in table.states_allowing("supersede")


def test_landing_states_reports_every_state_the_action_lands_in():
    """`landing_states` derives the arrival set from the table.

    Two supersede rows landing in different states must both be
    reported. Asserting set equality on a two-landing table excludes an
    implementation that hardcodes `archived`, and the `reactivate` row
    excludes one that pools the `to_state` of every action.
    """
    table = TransitionTable(
        [
            LifecycleTransition(
                from_state="active",
                action="supersede",
                to_state="archived",
                creates_edge="supersedes",
            ),
            LifecycleTransition(
                from_state="completed",
                action="supersede",
                to_state="retired",
                creates_edge="supersedes",
            ),
            LifecycleTransition(
                from_state="archived",
                action="reactivate",
                to_state="active",
                creates_edge=None,
            ),
        ]
    )

    assert table.landing_states("supersede") == {"archived", "retired"}
    assert table.landing_states("reactivate") == {"active"}
    assert table.landing_states("no_such_action") == set()


async def test_supersede_from_table_permitted_non_active_state_succeeds(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """A vault that declares `completed -> supersede -> archived` gets it.

    This is the defect the hardcoded fail-fast caused: the transition is
    configured and the table would honour it, but a literal `!= "active"`
    check rejected the request before the table was ever consulted. Fails
    against the pre-fix tree with `supersede_target_not_active`.
    """
    config = _config_allowing_supersede_from(minimal_vault_config_dict, "completed")
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "tdp_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "tdp_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion.ingest(IngestRequest(source="tdp_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="complete"))

    predecessor = await graph_store.get_document(v1.document.id)
    assert predecessor.lifecycle_status == "completed", (
        "precondition: the predecessor must rest at `completed` for this test "
        "to exercise the non-active supersede path"
    )

    v2 = await ingestion.ingest(
        IngestRequest(
            source="tdp_v2.md",
            source_type=SourceType.MARKDOWN,
            predecessor_id=v1.document.id,
        )
    )

    edges = await graph_store.get_edges_by_source(v2.document.id)
    supersedes = [e for e in edges if e.edge_type == "supersedes"]
    assert len(supersedes) == 1
    assert supersedes[0].target_id == v1.document.id

    flipped = await graph_store.get_document(v1.document.id)
    assert flipped.lifecycle_status == "archived"


async def test_fail_fast_short_circuits_before_projection(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """The predecessor check runs before Stage 1 projection.

    The fail-fast exists for pipeline cost, not just for correctness, so
    a correctness fix that moved the check after projection would satisfy
    every other test in this file while giving up the property that
    motivated the check.

    Anti-coincidental-pass: the positive control is what makes the
    zero-call assertion mean anything — a spy never wired into
    `source_adapters` reports zero calls against any implementation.

    Scope: this pins the check ahead of *projection* only. A check placed
    after source retention but still before projection would pass here,
    so the ordering of the check against `retain_source` is not gated by
    this test.
    """
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    spy = _ProjectionSpy(MarkdownAdapter())
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
        adapter=spy,
    )

    _seed_file(tmp_vault_dir, "ffs_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "ffs_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion.ingest(IngestRequest(source="ffs_v1.md", source_type=SourceType.MARKDOWN))
    assert spy.project_calls == 1, "positive control: a real ingest must project"

    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="archive"))
    calls_before = spy.project_calls

    with pytest.raises(SupersedeTargetNotActiveError):
        await ingestion.ingest(
            IngestRequest(
                source="ffs_v2.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=v1.document.id,
            )
        )

    assert spy.project_calls == calls_before, "the rejected supersede must not have run projection"


async def test_rejection_reports_table_derived_allowed_states_single_state_table(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """A table permitting one source state reports just that one.

    Backward-compatibility guard: existing callers key remediation prose
    off `required_state`, so a single-state table must keep rendering the
    bare state name rather than a set. The fixture's table is the case
    under test -- not "the default", which permits supersede from
    `completed` as well, and not "every vault in service", which the cas
    vault stopped being an example of when it declared that row.
    """
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "dt_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "dt_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion.ingest(IngestRequest(source="dt_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="archive"))

    with pytest.raises(SupersedeTargetNotActiveError) as exc_info:
        await ingestion.ingest(
            IngestRequest(
                source="dt_v2.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=v1.document.id,
            )
        )

    err = exc_info.value
    assert err.status_code == 409
    assert err.detail["predecessor_id"] == v1.document.id
    assert err.detail["current_state"] == "archived"
    assert err.detail["required_state"] == "active"
    assert err.detail["allowed_states"] == ["active"]


async def test_rejection_reports_table_derived_allowed_states_custom_table(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """A table permitting two source states reports both.

    This is the load-bearing case for the table-derived predicate:
    `"active or completed"` cannot be produced by the hardcoded literal
    the fix removes, so it cannot pass coincidentally.
    """
    config = _config_allowing_supersede_from(minimal_vault_config_dict, "completed")
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "ct_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "ct_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion.ingest(IngestRequest(source="ct_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="archive"))

    with pytest.raises(SupersedeTargetNotActiveError) as exc_info:
        await ingestion.ingest(
            IngestRequest(
                source="ct_v2.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=v1.document.id,
            )
        )

    err = exc_info.value
    assert err.detail["current_state"] == "archived"
    assert err.detail["allowed_states"] == ["active", "completed"]
    assert err.detail["required_state"] == "active or completed"


async def test_prepare_supersede_raises_supersede_target_not_active(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    """`prepare_supersede` reports the ingest surface's code.

    It is reached only from the ingest path, under the predecessor lock,
    and fires when a racer changed the predecessor's state after the
    fail-fast passed. Reporting a different code than the fail-fast for
    the same condition would make the caller-visible error depend on
    timing.
    """
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "ps_v1.md", "# V1\n\nOriginal.")
    v1 = await ingestion.ingest(IngestRequest(source="ps_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="archive"))
    archived = await graph_store.get_document(v1.document.id)

    with pytest.raises(SupersedeTargetNotActiveError) as exc_info:
        lifecycle.prepare_supersede(archived, "00000000_successor")

    err = exc_info.value
    assert err.status_code == 409
    assert err.detail["predecessor_id"] == v1.document.id
    assert err.detail["current_state"] == "archived"


def test_prepare_supersede_carries_caller_edge_provenance():
    """The built edge carries caller-supplied rationale and kind.

    An auto-inference caller committing the transition atomically stamps
    its provenance on the supersedes edge here, because the chain-repair
    provenance gate reads the typed `rationale_kind` column: an edge that
    landed with the default `manual` kind would downgrade every future
    repair of its chain to staging. Omitting the kwargs must preserve
    the prior defaults — that is the existing single-ingest contract.
    """
    svc = LifecycleService.__new__(LifecycleService)
    svc._table = TransitionTable(
        [
            LifecycleTransition(
                from_state="active",
                action="supersede",
                to_state="archived",
                creates_edge="supersedes",
            )
        ]
    )
    svc._config = SimpleNamespace(vault=SimpleNamespace(owner="owner"))
    predecessor = SimpleNamespace(id="0000000b_pred", lifecycle_status="active", doc_type="note")

    stamped = svc.prepare_supersede(
        predecessor,
        "0000000a_succ",
        rationale="[version_chain] v2 supersedes v1",
        rationale_kind=RationaleKind.VERSION_CHAIN,
    )
    assert stamped.edge.rationale == "[version_chain] v2 supersedes v1"
    assert stamped.edge.rationale_kind is RationaleKind.VERSION_CHAIN
    assert stamped.edge.source_id == "0000000a_succ"
    assert stamped.edge.target_id == "0000000b_pred"
    assert stamped.predecessor_updates["lifecycle_status"] == "archived"

    default = svc.prepare_supersede(predecessor, "0000000a_succ")
    assert default.edge.rationale is None
    assert default.edge.rationale_kind is RationaleKind.MANUAL


@pytest.fixture
async def forced_pair(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    _, service = _build_services(
        VaultConfig.model_validate(minimal_vault_config_dict),
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    ids = []
    for name in ("old.md", "new.md"):
        _seed_file(tmp_vault_dir, name, f"# {name}\n\nBody of {name}.")
        result = await service.ingest(IngestRequest(source=name, source_type=SourceType.MARKDOWN))
        await await_pipeline_idle(graph_store, result.document.id, service=service)
        ids.append(result.document.id)
    old, new = ids
    req = IngestRequest(
        source="new.md", source_type=SourceType.MARKDOWN, predecessor_id=old, force=True
    )
    try:
        yield service, req, await graph_store.get_document(old), await graph_store.get_document(new)
    finally:
        await service.stop_worker()


async def test_force_reingest_supersede_surfaces_the_ingest_surface_code(
    forced_pair, graph_store, monkeypatch
):
    service, req, old, new = forced_pair
    _change_after_validation(graph_store, monkeypatch, old.id)
    with pytest.raises(SupersedeTargetNotActiveError) as err:
        await service.ingest(req)
    assert err.value.code == "supersede_target_not_active"
    assert err.value.detail["predecessor_id"] == old.id
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


async def test_forced_preview_rechecks_state(forced_pair, graph_store, monkeypatch):
    service, req, old, new = forced_pair
    _change_after_validation(graph_store, monkeypatch, old.id)
    with pytest.raises(SupersedeTargetNotActiveError) as err:
        await service.ingest(req.model_copy(update={"dry_run": True}))
    assert err.value.code == "supersede_target_not_active"
    assert err.value.detail["predecessor_id"] == old.id
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


def _change_after_validation(store, monkeypatch, old_id, delete=False):
    original = store.find_documents_by_hashes

    async def race(*args, **kwargs):
        monkeypatch.setattr(store, "find_documents_by_hashes", original)
        if delete:
            await store.remove_document(old_id)
        else:
            await store.update_document(old_id, {"lifecycle_status": "archived"})
        return await original(*args, **kwargs)

    monkeypatch.setattr(store, "find_documents_by_hashes", race)


# ---------------------------------------------------------------------------
# The default scaffold's own table
# ---------------------------------------------------------------------------
#
# The tests above build their tables from `minimal_vault_config_dict`, which
# permits `supersede` from `active` only and is the negative control for the
# refusal path. These four pin the table a vault actually gets when it is
# created from `VaultRegistryService.get_default_config`, which is what a
# caller who declares no lifecycle of their own is handed.


def _scaffold_config(tmp_vault_dir) -> VaultConfig:
    """Return the creation-time scaffold's config, rooted in the tmp vault.

    The scaffold hardcodes `~/sage_vaults/<id>/...` for both roots, which a
    test must not touch; everything else is taken verbatim, so an assertion
    below reads the shipped table rather than a local restatement of it.
    """
    raw = VaultRegistryService.get_default_config("scaffold_vault", "Scaffold Vault", "testuser")
    raw["vault"]["storage_root"] = str(tmp_vault_dir / "sources")
    raw["vault"]["brain_root"] = str(tmp_vault_dir / "brain")
    return VaultConfig.model_validate(raw)


async def test_default_scaffold_permits_supersede_from_completed(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
):
    """A vault created from the scaffold can revise a completed document.

    The scaffold is what every vault inherits when its creator declares no
    lifecycle of their own. Shipping a table without this row makes the
    common case -- revising a document that rests at `completed`, which is
    the resting state of every typed document with a done state -- reachable
    only through a reactivation walk-back.
    """
    config = _scaffold_config(tmp_vault_dir)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "sc_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "sc_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion.ingest(IngestRequest(source="sc_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="complete"))

    predecessor = await graph_store.get_document(v1.document.id)
    assert predecessor.lifecycle_status == "completed", (
        "precondition: the predecessor must rest at `completed` for this test "
        "to exercise the scaffold's new supersede row"
    )

    v2 = await ingestion.ingest(
        IngestRequest(
            source="sc_v2.md",
            source_type=SourceType.MARKDOWN,
            predecessor_id=v1.document.id,
        )
    )

    edges = await graph_store.get_edges_by_source(v2.document.id)
    supersedes = [e for e in edges if e.edge_type == "supersedes"]
    assert len(supersedes) == 1, (
        "the scaffold's supersede row declares `creates_edge: supersedes`; a "
        "transition that fires without the edge leaves the chain unlinked"
    )
    assert supersedes[0].target_id == v1.document.id

    flipped = await graph_store.get_document(v1.document.id)
    assert flipped.lifecycle_status == "archived"


async def test_default_scaffold_permits_reactivate_from_completed(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
):
    """The scaffold reactivates from `completed` without an archive detour.

    Where a walk-back is still required, routing it through `archived`
    briefly reports completed work as dropped. The `completed -> active` row
    is what lets the caller avoid that.
    """
    config = _scaffold_config(tmp_vault_dir)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "sr_v1.md", "# V1\n\nOriginal.")

    v1 = await ingestion.ingest(IngestRequest(source="sr_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="complete"))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="reactivate"))

    revived = await graph_store.get_document(v1.document.id)
    assert revived.lifecycle_status == "active"


async def test_default_scaffold_still_refuses_supersede_from_archived(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
):
    """Anti-coincidental control for the two positive arms above.

    Both would also pass against a tree with the fail-fast deleted
    outright. This one fails there: it needs the gate live. It is also the
    discriminator on the rows themselves -- `allowed_states` reads
    `["active"]` against the pre-change scaffold and `["active",
    "completed"]` after, so a passing assertion here proves the table the
    engine consulted is the shipped one.
    """
    config = _scaffold_config(tmp_vault_dir)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "sa_v1.md", "# V1\n\nOriginal.")
    _seed_file(tmp_vault_dir, "sa_v2.md", "# V2\n\nRevised.")

    v1 = await ingestion.ingest(IngestRequest(source="sa_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="archive"))

    with pytest.raises(SupersedeTargetNotActiveError) as exc_info:
        await ingestion.ingest(
            IngestRequest(
                source="sa_v2.md",
                source_type=SourceType.MARKDOWN,
                predecessor_id=v1.document.id,
            )
        )

    err = exc_info.value
    assert err.status_code == 409
    assert err.detail["current_state"] == "archived"
    assert err.detail["allowed_states"] == ["active", "completed"]
    assert err.detail["required_state"] == "active or completed"


async def test_default_scaffold_still_rejects_an_unconfigured_action_from_completed(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
):
    """Anti-coincidental control for the reactivate arm.

    Reactivating from `completed` would also succeed against a
    `_set_lifecycle` that validated nothing at all. The scaffold declares
    no `completed -> complete` row, so a tree that still consults the table
    refuses this one.

    Anti-coincidental-pass: the exception type alone is non-discriminating
    -- a guard that rejected every action from a non-`active` state would
    raise it too, and so would one that rejected `complete` as a no-op
    against a document already `completed`. The `valid_actions` payload is
    what separates them: it is rendered from the rows the table holds for
    `completed`, so naming all three (including the `reactivate` row this
    change adds) proves the refusal came from the table rather than from a
    blanket guard. Type and payload together are the gate; neither alone.
    """
    config = _scaffold_config(tmp_vault_dir)
    lifecycle, ingestion = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )

    _seed_file(tmp_vault_dir, "su_v1.md", "# V1\n\nOriginal.")

    v1 = await ingestion.ingest(IngestRequest(source="su_v1.md", source_type=SourceType.MARKDOWN))
    await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="complete"))

    with pytest.raises(InvalidLifecycleTransitionError) as exc_info:
        await lifecycle._set_lifecycle(v1.document.id, SetLifecycleRequest(action="complete"))

    err = exc_info.value
    assert err.detail["current_state"] == "completed"
    assert err.detail["attempted_action"] == "complete"
    assert sorted(err.detail["valid_actions"]) == [
        "archive",
        "reactivate",
        "relocate",
        "supersede",
    ], (
        "the payload must name every action the table holds for `completed`; a "
        "blanket non-active guard would refuse without being able to render these"
    )


async def test_forced_reingest_over_an_existing_supersedes_edge_reports_the_typed_error(
    forced_pair, graph_store
):
    service, req, old, new = forced_pair
    await _seed_supersedes_chain(graph_store, [old.id, new.id])
    edge = await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
    with pytest.raises(SAGEError) as err:
        await service.ingest(req)
    assert (err.value.code, err.value.status_code) == ("supersedes_edge_exists", 409)
    assert err.value.detail["existing_edge_id"] == edge.id
    assert (await graph_store.get_document(old.id)).lifecycle_status == "active"
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


async def test_forced_preview_existing_edge(forced_pair, graph_store):
    service, req, old, new = forced_pair
    await _seed_supersedes_chain(graph_store, [old.id, new.id])
    edge = await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
    with pytest.raises(SAGEError) as err:
        await service.ingest(req.model_copy(update={"dry_run": True}))
    assert err.value.code == "supersedes_edge_exists"
    assert err.value.detail["existing_edge_id"] == edge.id
    assert await graph_store.get_edge(edge.id) == edge
    assert (await graph_store.get_document(old.id)).lifecycle_status == "active"
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


async def test_forced_existing_edge_message(forced_pair, graph_store):
    from sage.api.errors import SupersedesEdgeExistsError

    service, req, old, new = forced_pair
    await _seed_supersedes_chain(graph_store, [old.id, new.id])
    edge = await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
    with pytest.raises(SupersedesEdgeExistsError) as err:
        await service.ingest(req)
    assert err.value.message == SupersedesEdgeExistsError(old.id, new.id, edge.id, "active").message
    assert "updated" not in err.value.message and "recompute_pipeline" not in err.value.message


@pytest.mark.parametrize("preview", [False, True])
async def test_forced_deleted_predecessor(forced_pair, graph_store, monkeypatch, preview):
    service, req, old, new = forced_pair
    _change_after_validation(graph_store, monkeypatch, old.id, delete=True)
    with pytest.raises(SAGEError) as err:
        await service.ingest(req.model_copy(update={"dry_run": preview}))
    assert err.value.code == "document_not_found"
    assert await graph_store.get_document(old.id) is None
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


async def test_forced_reserved_transition(forced_pair, graph_store):
    service, req, _, new = forced_pair
    for row in service._config.lifecycle.transitions:
        if row.action == "supersede":
            row.to_state = "relocated"
    service._transition_table = build_transition_table(service._config)
    with pytest.raises(SAGEError) as err:
        await service.ingest(req)
    assert err.value.code == "reserved_transition"
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


@pytest.mark.parametrize("preview", [False, True])
async def test_forced_self_reference(forced_pair, graph_store, preview):
    service, req, _, new = forced_pair
    with pytest.raises(SAGEError) as err:
        await service.ingest(req.model_copy(update={"predecessor_id": new.id, "dry_run": preview}))
    assert err.value.code == "identical_content_supersede"
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()


async def test_forced_stale_head(forced_pair, graph_store):
    service, req, old, new = forced_pair
    with pytest.raises(SAGEError) as err:
        await service.ingest(req.model_copy(update={"expected_head_version": "999"}))
    assert err.value.code == "stale_chain_head"
    assert err.value.detail["current_head_version"] == old.version_token
    for doc in (old, new):
        assert (await graph_store.get_document(doc.id)).model_dump() == doc.model_dump()


async def test_forced_preview_ignores_stale_head(forced_pair, graph_store):
    service, req, old, new = forced_pair
    result = await service.ingest(
        req.model_copy(update={"expected_head_version": "999", "dry_run": True})
    )
    assert result.would_supersede and result.duplicate_of == new.id
    for doc in (old, new):
        assert (await graph_store.get_document(doc.id)).model_dump() == doc.model_dump()


@pytest.mark.parametrize("matching_token", [False, True])
async def test_forced_success(forced_pair, graph_store, stub_content_store, matching_token):
    service, req, old, new = forced_pair
    if matching_token:
        req = req.model_copy(update={"expected_head_version": old.version_token})
    result = await service.ingest(req)
    assert result.document.id == new.id
    assert (await graph_store.get_document(new.id)).version_token != new.version_token
    assert (await graph_store.get_document(old.id)).lifecycle_status == "archived"
    edges = await graph_store.get_edges_by_source(new.id)
    assert [e.target_id for e in edges if e.edge_type == "supersedes"] == [old.id]
    chunks = await stub_content_store.get_all_chunks(old.id)
    assert chunks and all(c.lifecycle_status == "archived" for c in chunks)


async def test_forced_without_predecessor(forced_pair, graph_store):
    service, req, old, new = forced_pair
    result = await service.ingest(req.model_copy(update={"predecessor_id": None}))
    assert result.document.id == new.id
    assert (await graph_store.get_document(new.id)).version_token != new.version_token
    assert (await graph_store.get_document(old.id)).model_dump() == old.model_dump()


async def _late_refusal(forced_pair, graph_store, monkeypatch):
    service, req, old, new = forced_pair
    commit = graph_store.supersede_atomic

    async def race(*args, **kwargs):
        monkeypatch.setattr(graph_store, "supersede_atomic", commit)
        await _seed_supersedes_chain(graph_store, [old.id, new.id])
        return await commit(*args, **kwargs)

    monkeypatch.setattr(graph_store, "supersede_atomic", race)
    with pytest.raises(SAGEError) as err:
        await service.ingest(req)
    assert err.value.code == "supersedes_edge_exists"
    edge = await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
    assert err.value.detail == {
        "predecessor_id": old.id,
        "successor_id": new.id,
        "current_state": "active",
        "existing_edge_id": edge.id,
    }
    assert (await graph_store.get_document(old.id)).model_dump() == old.model_dump()
    doc = await graph_store.get_document(new.id)
    assert doc.version_token != new.version_token and doc.pipeline_status == "projection_complete"
    return err.value


async def test_forced_late_message(forced_pair, graph_store, monkeypatch):
    late_refusal = await _late_refusal(forced_pair, graph_store, monkeypatch)
    _, _, _, new = forced_pair
    assert new.id in late_refusal.message.split("was already present.")[-1]
    assert "updated" in late_refusal.message and "recompute_pipeline" in late_refusal.message
    assert f". Document {new.id} was updated before this refusal." in late_refusal.message


async def test_forced_late_recompute(forced_pair, graph_store, monkeypatch):
    await _late_refusal(forced_pair, graph_store, monkeypatch)
    service, _, _, new = forced_pair
    await service.recompute_pipeline(new.id)
    settled = await await_pipeline_idle(graph_store, new.id, service=service)
    assert settled.pipeline_status in (
        "abstraction_complete",
        "abstraction_skipped",
    )


def test_forced_published_refusals():
    from sage.api.routers.ingestion import router
    from sage.models.schemas import IngestPreview

    folder = Path(__file__).resolve().parents[2] / "docs/fs"
    core, app = [
        yaml.safe_load((folder / p).read_text())
        for p in ("sage/sage_core_api.openapi.yaml", "cas_app_api.openapi.yaml")
    ]
    field = IngestPreview.model_fields["would_supersede"].description
    for spec in (core, app):
        assert (
            spec["components"]["schemas"]["IngestPreview"]["properties"]["would_supersede"][
                "description"
            ]
            == field
        )
    assert "Forced ingest previews do not check" not in field
    assert "supersedes_edge_exists" in field and "predecessor" in field
    route = next(r for r in router.routes if r.path == "/documents")
    op = next(
        v["post"] for k, v in core["paths"].items() if k.endswith("/documents") and "post" in v
    )
    for text in (route.responses[409]["description"], op["responses"]["409"]["description"]):
        assert "forced re-ingest updated" not in text
        assert "before" in text and "recompute_pipeline" in text


async def test_forced_supersede_holds_predecessor_lock(
    forced_pair, graph_store, lock_manager, monkeypatch
):
    service, req, old, new = forced_pair
    lock = lock_manager.lock(old.id)
    events = []

    def observe(name, matches):
        original = getattr(graph_store, name)

        async def call(*args, **kwargs):
            if matches(*args, **kwargs):
                events.append((name, lock.locked()))
            return await original(*args, **kwargs)

        monkeypatch.setattr(graph_store, name, call)

    observe("get_document", lambda doc_id: doc_id == old.id)
    observe("find_edge_by_natural_key", lambda *args, **kw: args == (new.id, old.id, "supersedes"))
    observe("update_document", lambda *args, **kw: kw.get("processing_stage") == "indexing")
    observe("supersede_atomic", lambda *args, **kw: True)
    await service.ingest(req)
    end = events.index(("supersede_atomic", True))
    assert events[end - 4 : end] == [
        ("get_document", True),
        ("find_edge_by_natural_key", True),
        ("update_document", False),
        ("get_document", True),
    ]


@pytest.mark.parametrize("change", ["archive", "delete", "version"])
async def test_forced_post_write_revalidation(forced_pair, graph_store, monkeypatch, change):
    service, req, old, new = forced_pair
    request = req.model_copy(update={"expected_head_version": old.version_token})
    write = graph_store.update_document

    async def interleave(doc_id, updates, **kwargs):
        result = await write(doc_id, updates, **kwargs)
        if doc_id == new.id and kwargs.get("processing_stage") == "indexing":
            monkeypatch.setattr(graph_store, "update_document", write)
            if change == "delete":
                await graph_store.remove_document(old.id)
            elif change == "archive":
                await write(old.id, {"lifecycle_status": "archived"})
            else:
                await write(old.id, {"title": "concurrent edit"})
        return result

    monkeypatch.setattr(graph_store, "update_document", interleave)
    if change == "version":
        # The base lifecycle path does not apply an ingest token a second time.
        await service.ingest(request)
        assert (await graph_store.get_document(old.id)).title == "concurrent edit"
        assert await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
        return

    with pytest.raises(SAGEError) as caught:
        await service.ingest(request)
    error = caught.value
    assert error.code == (
        "document_not_found" if change == "delete" else "supersede_target_not_active"
    )
    assert new.id in error.message and "recompute_pipeline" in error.message
    # The recovery advice starts a new sentence after the refusal's own text.
    head, _, _ = error.message.partition(f" Document {new.id} was updated before this refusal.")
    assert head.endswith(".") and head.count(f"Document {new.id}") == 0
    assert str(error) == error.message
    assert not await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
    updated = await graph_store.get_document(new.id)
    assert (
        updated.version_token != new.version_token
        and updated.pipeline_status == "projection_complete"
    )
    await service.recompute_pipeline(new.id)
    settled = await await_pipeline_idle(graph_store, new.id, service=service)
    assert settled.pipeline_status in ("abstraction_complete", "abstraction_skipped")


@pytest.mark.parametrize("token", [False, True])
@pytest.mark.parametrize(
    "change,code",
    [
        ("block", "lifecycle_state_not_applicable"),
        ("metadata", "tier3_schema_violation"),
        ("move", "force_reingest_path_mismatch"),
        ("delete", "document_not_found"),
        ("valid", None),
    ],
)
async def test_forced_target_wait(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    monkeypatch,
    token,
    change,
    code,
):
    import asyncio

    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService
    from tests.sage.test_lifecycle_doc_type_scoping import _scoped
    from tests.sage.test_tier3_metadata import _config_dict_with_tier3

    config = VaultConfig.model_validate(_scoped(_config_dict_with_tier3(tmp_vault_dir)))
    life, service = _build_services(
        config,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    metadata = MetadataService(graph_store, lock_manager, config, stub_content_store)
    docs = []
    try:
        for name in ("first.md", "second.md"):
            _seed_file(tmp_vault_dir, name, f"# Body of {name}")
            result = await service.ingest(
                IngestRequest(
                    source=name,
                    source_type=SourceType.MARKDOWN,
                    metadata={
                        "doc_type": "failure_record" if change == "metadata" else "work_item"
                    },
                )
            )
            docs.append(await await_pipeline_idle(graph_store, result.document.id, service=service))
        old, new = docs
        req = IngestRequest(
            source=new.source_path,
            source_type=SourceType.MARKDOWN,
            force=True,
            predecessor_id=old.id,
            expected_head_version=old.version_token if token else None,
            metadata={"doc_type": "control_exception"}
            if change == "block"
            else {"title": "incoming"},
            tier3_metadata={"severity": "high"} if change == "metadata" else None,
        )
        lock = lock_manager.lock(old.id)
        waiting = asyncio.Event()
        acquire = lock.acquire

        async def observed():
            waiting.set()
            return await acquire()

        async def attempt():
            try:
                await service.ingest(req)
            except SAGEError as exc:
                return exc
            return None

        async with asyncio.timeout(12), asyncio.TaskGroup() as tasks:
            async with lock:
                monkeypatch.setattr(lock, "acquire", observed)
                writer = tasks.create_task(attempt())
                await waiting.wait()
                if change == "block":
                    await life._set_lifecycle(new.id, SetLifecycleRequest(action="block"))
                elif change == "metadata":
                    await metadata._update_metadata(new.id, UpdateMetadataRequest(doc_type="misc"))
                elif change == "move":
                    _seed_file(tmp_vault_dir, "moved.md", "# Body of second.md")
                    await service.ingest(
                        IngestRequest(
                            source="moved.md",
                            source_type=SourceType.MARKDOWN,
                            force=True,
                            document_id=new.id,
                            metadata={"title": "moved"},
                        )
                    )
                    await await_pipeline_idle(graph_store, new.id, service=service)
                elif change == "delete":
                    await graph_store.remove_document(new.id)
                winner = await graph_store.get_document(new.id)
        error = writer.result()
        if code is None:
            assert error is None
            assert await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
            return
        assert error is not None and error.code == code
        assert "recompute_pipeline" not in error.message
        assert await graph_store.get_document(new.id) == winner
        assert await graph_store.get_document(old.id) == old
        assert not await graph_store.get_edges_by_target(old.id)
    finally:
        await service.stop_worker()


async def test_forced_check_precedence(forced_pair, graph_store):
    service, req, old, new = forced_pair
    await graph_store.update_document(new.id, {"source_path": "elsewhere.md"})
    with pytest.raises(SAGEError) as caught:
        await service.ingest(req.model_copy(update={"expected_head_version": "999"}))
    assert caught.value.code == "stale_chain_head"


@pytest.mark.parametrize("after", [False, True])
async def test_forced_target_loss(forced_pair, graph_store, monkeypatch, after):
    service, req, old, new = forced_pair
    write = graph_store.update_document

    async def interleave(doc_id, updates, **kw):
        if doc_id != new.id or kw.get("processing_stage") != "indexing":
            return await write(doc_id, updates, **kw)
        if not after:
            await graph_store.remove_document(new.id)
        result = await write(doc_id, updates, **kw)
        if after:
            await graph_store.remove_document(new.id)
        return result

    monkeypatch.setattr(graph_store, "update_document", interleave)
    with pytest.raises(SAGEError) as caught:
        await service.ingest(req)
    assert caught.value.code == "document_not_found"
    assert caught.value.detail == {"document_id": new.id}
    if after:
        assert "recompute_pipeline" in caught.value.message
        assert "cannot" in caught.value.message
    else:
        assert "recompute_pipeline" not in caught.value.message
    assert await graph_store.get_document(old.id) == old


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("edge", [False, True])
async def test_forced_metadata_precedence(forced_pair, graph_store, preview, edge):
    service, req, old, new = forced_pair
    if edge:
        await _seed_supersedes_chain(graph_store, [old.id, new.id])
    invalid = req.model_copy(update={"dry_run": preview, "tier3_metadata": {"bad": "value"}})
    with pytest.raises(SAGEError) as caught:
        await service.ingest(invalid)
    assert caught.value.code == ("supersedes_edge_exists" if edge else "tier3_schema_violation")
    assert await graph_store.get_document(new.id) == new


async def test_forced_wait_timestamp(
    forced_pair, graph_store, lock_manager, monkeypatch, stub_content_store
):
    import asyncio

    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService

    service, _, old, new = forced_pair
    metadata = MetadataService(graph_store, lock_manager, service._config, stub_content_store)
    lock = lock_manager.lock(old.id)
    waiting = asyncio.Event()
    acquire = lock.acquire

    async def observed():
        waiting.set()
        return await acquire()

    async with asyncio.timeout(12), asyncio.TaskGroup() as tasks:
        async with lock:
            monkeypatch.setattr(lock, "acquire", observed)
            tasks.create_task(_late_refusal(forced_pair, graph_store, monkeypatch))
            await waiting.wait()
            await metadata._update_metadata(new.id, UpdateMetadataRequest(title="changed"))
            edited = await graph_store.get_document(new.id)
    reused = await graph_store.get_document(new.id)
    assert reused.version_token != edited.version_token
    assert reused.updated_at >= edited.updated_at


def test_forced_token_timing_is_published():
    """The request field states when a forced re-ingest checks the token."""
    from sage.models.schemas import IngestRequest

    folder = Path(__file__).resolve().parents[2] / "docs/fs"
    core = yaml.safe_load((folder / "sage/sage_core_api.openapi.yaml").read_text())
    field = IngestRequest.model_fields["expected_head_version"].description
    spec = core["components"]["schemas"]["IngestRequest"]["properties"]["expected_head_version"]
    assert " ".join(spec["description"].split()) == " ".join(field.split())
    assert "once before the document update" in field
