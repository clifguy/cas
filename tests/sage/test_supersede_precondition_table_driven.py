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

import asyncio
import copy
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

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
    forced_pair, graph_store, monkeypatch
):
    service, req, old, new = forced_pair
    await _seed_supersedes_chain(graph_store, [old.id, new.id])
    edge = await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")

    async def unexpected_update(*args, **kwargs):
        pytest.fail("an existing edge must be refused before any write")

    monkeypatch.setattr(graph_store, "_exec_update_document", unexpected_update)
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


async def test_forced_without_predecessor(forced_pair, graph_store, monkeypatch):
    service, req, old, new = forced_pair
    update = graph_store._exec_update_document
    seen = []

    async def observe(conn, doc_id, *args, **kwargs):
        if kwargs.get("processing_stage") == "indexing":
            await _assert_locked(graph_store, doc_id)
            seen.append(doc_id)
        return await update(conn, doc_id, *args, **kwargs)

    monkeypatch.setattr(graph_store, "_exec_update_document", observe)
    result = await service.ingest(req.model_copy(update={"predecessor_id": None}))
    assert result.document.id == new.id
    assert seen == [new.id]
    assert (await graph_store.get_document(new.id)).version_token != new.version_token
    assert (await graph_store.get_document(old.id)).model_dump() == old.model_dump()


async def _late_refusal(forced_pair, graph_store, monkeypatch):
    service, req, old, new = forced_pair
    # Both endpoints are locked, so inject the conflicting row on the same
    # connection. PostgreSQL raises the real unique violation on the second insert.
    insert = graph_store._exec_insert_edge

    async def conflict(conn, edge):
        await insert(conn, edge.model_copy(update={"id": str(uuid4())}))
        await insert(conn, edge)

    monkeypatch.setattr(graph_store, "_exec_insert_edge", conflict)
    with pytest.raises(SAGEError) as err:
        await service.ingest(req)
    assert err.value.code == "supersedes_edge_exists"
    assert err.value.status_code == 409
    assert err.value.detail == {
        "predecessor_id": old.id,
        "successor_id": new.id,
        "current_state": "active",
        "existing_edge_id": None,
    }
    assert await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes") is None
    assert (await graph_store.get_document(old.id)).model_dump() == old.model_dump()
    return err.value


async def test_forced_late_message(forced_pair, graph_store, monkeypatch):
    error = await _late_refusal(forced_pair, graph_store, monkeypatch)
    assert "updated" not in error.message and "recompute_pipeline" not in error.message


async def test_forced_late_recompute(forced_pair, graph_store, monkeypatch):
    """Rollback leaves no interrupted admission for recompute to finish."""
    await _late_refusal(forced_pair, graph_store, monkeypatch)
    service, _, _, new = forced_pair
    assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()
    assert await service.recover_incomplete_documents() == 0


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
        assert "rolls back" in text and "recompute_pipeline" not in text


async def test_forced_supersede_holds_predecessor_lock(
    forced_pair, graph_store, lock_manager, monkeypatch
):
    service, req, old, new = forced_pair
    lock = lock_manager.lock(old.id)
    update = graph_store._exec_update_document
    seen = []

    async def observe(conn, doc_id, *args, **kwargs):
        if kwargs.get("processing_stage") == "indexing":
            assert lock.locked()
            for endpoint in (new.id, old.id):
                await _assert_locked(graph_store, endpoint)
            seen.append(doc_id)
        return await update(conn, doc_id, *args, **kwargs)

    monkeypatch.setattr(graph_store, "_exec_update_document", observe)
    await service.ingest(req)
    assert seen == [new.id]


async def _assert_locked(store, doc_id):
    from psycopg.errors import LockNotAvailable

    with pytest.raises(LockNotAvailable):
        async with store._pool.connection() as other:
            await other.execute("SELECT id FROM documents WHERE id=%s FOR UPDATE NOWAIT", (doc_id,))


def _before_reuse(monkeypatch, store, change):
    # Move a competing commit between initial resolution and authoritative reads.
    original = store.reingest_atomic

    @asynccontextmanager
    async def interleave(*args, **kwargs):
        monkeypatch.setattr(store, "reingest_atomic", original)
        await change()
        async with original(*args, **kwargs) as locked:
            yield locked

    monkeypatch.setattr(store, "reingest_atomic", interleave)


@pytest.mark.parametrize("endpoint", ["old", "new"])
async def test_forced_purged_endpoint(forced_pair, graph_store, monkeypatch, endpoint):
    service, req, old, new = forced_pair
    victim, other = (old, new) if endpoint == "old" else (new, old)
    _before_reuse(monkeypatch, graph_store, lambda: graph_store.remove_document(victim.id))
    with pytest.raises(SAGEError) as error:
        await service.ingest(req)
    assert error.value.code == "document_not_found" and victim.id in error.value.message
    assert (await graph_store.get_document(other.id)).model_dump() == other.model_dump()


@pytest.mark.parametrize(
    "retype_first,token", [(True, False), (True, True), (False, False), (False, True)]
)
async def test_forced_competing_retype(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
    monkeypatch,
    retype_first,
    token,
):
    from tests.sage.test_lifecycle_doc_type_scoping import (
        CONTROL_EXCEPTION,
        WORK_ITEM,
        _supersede_scoped,
    )

    settings = _supersede_scoped(minimal_vault_config_dict)
    for rule in settings["lifecycle"]["transitions"]:
        if rule["action"] == "supersede" and rule["from_state"] == "active":
            rule["to_state"] = "blocked"
    _, service = _build_services(
        VaultConfig.model_validate(settings),
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    docs = []
    for name in ("old.md", "new.md"):
        _seed_file(tmp_vault_dir, name, f"# {name}\n\nBody of {name}.")
        result = await service.ingest(
            IngestRequest(
                source=name, source_type=SourceType.MARKDOWN, metadata={"doc_type": WORK_ITEM}
            )
        )
        docs.append(await await_pipeline_idle(graph_store, result.document.id, service=service))
    old, new = docs
    retype = IngestRequest(
        source="old.md",
        source_type=SourceType.MARKDOWN,
        force=True,
        metadata={"doc_type": CONTROL_EXCEPTION},
    )
    supersede = IngestRequest(
        source="new.md",
        source_type=SourceType.MARKDOWN,
        force=True,
        predecessor_id=old.id,
        expected_head_version=old.version_token if token else None,
    )
    winner, loser = (retype, supersede) if retype_first else (supersede, retype)
    # Competing processes share the database but have independent document locks.
    _, competitor = _build_services(
        VaultConfig.model_validate(settings),
        graph_store,
        type(lock_manager)(),
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    _before_reuse(monkeypatch, graph_store, lambda: competitor.ingest(winner))
    with pytest.raises(SAGEError) as err:
        await service.ingest(loser)
    current = await graph_store.get_document(old.id)
    if retype_first:
        assert err.value.code == ("stale_chain_head" if token else "supersede_target_not_active")
        assert (current.doc_type, current.lifecycle_status) == (CONTROL_EXCEPTION, "active")
        assert (await graph_store.get_document(new.id)).model_dump() == new.model_dump()
        assert not await graph_store.get_edges_by_source(new.id)
    else:
        assert err.value.code == "lifecycle_state_not_applicable"
        assert (current.doc_type, current.lifecycle_status) == (WORK_ITEM, "blocked")


async def test_forced_crossed_pairs(forced_pair, graph_store, monkeypatch):
    service, req, old, new = forced_pair
    reverse = req.model_copy(update={"source": "old.md", "predecessor_id": new.id})

    # Refuse after both locks but before either write, to avoid creating a cycle.
    class StopWrite(Exception):
        pass

    entered = []

    async def observe(conn, doc_id, *args, **kwargs):
        for doc in (old, new):
            await _assert_locked(graph_store, doc.id)
        entered.append(doc_id)
        raise StopWrite

    monkeypatch.setattr(graph_store, "_exec_update_document", observe)

    async def run(request):
        with pytest.raises(StopWrite):
            await service.ingest(request)

    await asyncio.wait_for(asyncio.gather(run(req), run(reverse)), 10)
    assert set(entered) == {old.id, new.id}


async def test_direct_supersedes_waits_for_forced_commit(
    forced_pair, graph_store, graph_ops_service, monkeypatch
):
    from sage.models.schemas import LinkRequest

    service, req, old, new = forced_pair
    link = LinkRequest(source_id=new.id, target_id=old.id, edge_type="supersedes")
    update = graph_store._exec_update_document
    competitor = None

    async def interleave(conn, *args, **kwargs):
        nonlocal competitor
        monkeypatch.setattr(graph_store, "_exec_update_document", update)
        competitor = asyncio.create_task(graph_ops_service._create_edge(link))
        # Wait for an actual conflicting lock, independent of scheduler speed.
        async with asyncio.timeout(10):
            while not competitor.done():
                wait = await conn.execute(
                    "SELECT 1 FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
                if await wait.fetchone():
                    break
                await asyncio.sleep(0.01)
            else:
                await competitor
                pytest.fail("direct write did not wait for the forced admission")
        return await update(conn, *args, **kwargs)

    monkeypatch.setattr(graph_store, "_exec_update_document", interleave)
    try:
        result = await service.ingest(req)
        assert result.document.id == new.id
        assert competitor is not None
        edge, created = await competitor
        assert not created
        assert edge == await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
        assert (await graph_store.get_document(old.id)).lifecycle_status == "archived"
    finally:
        if competitor is not None:
            competitor.cancel()
            await asyncio.gather(competitor, return_exceptions=True)


async def test_lifecycle_supersede_locks_both_endpoints(forced_pair, graph_store, monkeypatch):
    service, _, old, new = forced_pair
    transition = service._lifecycle_service.prepare_supersede(old, new.id)
    update = graph_store._exec_update_document
    seen = []

    async def observe(conn, doc_id, *args, **kwargs):
        for endpoint in (new.id, old.id):
            await _assert_locked(graph_store, endpoint)
        seen.append(doc_id)
        return await update(conn, doc_id, *args, **kwargs)

    monkeypatch.setattr(graph_store, "_exec_update_document", observe)
    await graph_store.supersede_atomic(old.id, transition.predecessor_updates, transition.edge)
    assert seen == [old.id]


@asynccontextmanager
async def _pause_on_endpoint(store, endpoint, operation):
    """Hold the requested endpoint until the ordered writer is waiting."""
    async with asyncio.TaskGroup() as tasks, store._pool.connection() as conn, conn.transaction():
        await conn.execute("UPDATE documents SET title=title WHERE id=%s", (endpoint,))
        writer = tasks.create_task(operation())
        async with asyncio.timeout(10):
            while not writer.done():
                wait = await conn.execute(
                    "SELECT pid FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
                if row := await wait.fetchone():
                    break
                await asyncio.sleep(0.01)
            else:
                await writer
                pytest.fail("writer never waited for the endpoint")
        yield writer, row[0]


async def _while_paused(store, pid, operation):
    """Detect a second wait directly, before it can close a deadlock cycle."""
    task = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(10), store._pool.connection() as observer:
            while not task.done():
                wait = await observer.execute(
                    "SELECT 1 FROM pg_locks WHERE NOT granted AND %s = ANY(pg_blocking_pids(pid))",
                    (pid,),
                )
                assert not await wait.fetchone(), (
                    "competing operation blocked on the first endpoint"
                )
                await asyncio.sleep(0.01)
            return await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("route", ["force", "direct", "lifecycle"])
async def test_reference_can_link_while_supersede_waits(
    forced_pair, graph_store, graph_ops_service, route
):
    from sage.models.schemas import BulkLinkRequest, LinkRequest

    service, req, old, new = forced_pair
    low, high = sorted((old.id, new.id))
    link = LinkRequest(
        source_id=high,
        target_id=low,
        edge_type="references",
        source_valid_from_version=high,
        target_valid_from_version=low,
        rationale="Related versions",
    )

    async def write():
        if route == "force":
            return await service.ingest(req)
        transition = service._lifecycle_service.prepare_supersede(old, new.id)
        if route == "direct":
            return await graph_store.insert_edge(transition.edge)
        return await graph_store.supersede_atomic(
            old.id, transition.predecessor_updates, transition.edge
        )

    async with _pause_on_endpoint(graph_store, high, write) as (writer, pid):
        batch = BulkLinkRequest(items=[link.model_dump(exclude={"dry_run"})])
        result = await _while_paused(graph_store, pid, graph_ops_service.create_edges(batch))
        assert result.success_count == 1 and not writer.done()
    assert await graph_store.find_edge_by_natural_key(high, low, "references")
    assert await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")


async def test_busy_purge_leaves_tagged_reuse_intact(
    forced_pair, graph_store, stub_content_store, capsys
):
    from sage.maintenance.purge_document import purge_document

    service, req, old, new = forced_pair
    low, high = sorted((old.id, new.id))
    before = await graph_store.update_document(low, {"tags": ["initial"]})
    chunks = await stub_content_store.get_all_chunks(low)
    assert chunks
    req = req.model_copy(
        update={
            "source": "old.md" if low == old.id else "new.md",
            "predecessor_id": high,
            "metadata": {"tags": ["replacement"]},
        }
    )
    records = []

    class Audit:
        async def append(self, record):
            records.append(record)

    async with _pause_on_endpoint(graph_store, high, lambda: service.ingest(req)) as (
        writer,
        pid,
    ):
        purge = purge_document(
            graph_store=graph_store,
            content_store=stub_content_store,
            audit_sink=Audit(),
            document_id=low,
            reason="busy document",
            apply=True,
            input_fn=lambda _: low,
        )
        assert await _while_paused(graph_store, pid, purge) == 4
        assert not writer.done()
        assert [r["document_id"] for r in records] == [low]
        assert (
            "audit_written=True, graph_committed=False, content_removed=False"
            in capsys.readouterr().err
        )
        assert await graph_store.get_document(low) == before
        assert await stub_content_store.get_all_chunks(low) == chunks
    assert writer.result().document.id == low
    assert (await graph_store.get_document(high)).lifecycle_status == "archived"


@pytest.fixture
async def scoped_pairs(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_vault_config_dict,
):
    from tests.sage.test_lifecycle_doc_type_scoping import WORK_ITEM, _supersede_scoped

    settings = _supersede_scoped(minimal_vault_config_dict)
    for rule in settings["lifecycle"]["transitions"]:
        if rule["action"] == "supersede" and rule["from_state"] == "active":
            rule["to_state"] = "blocked"
    lifecycle, service = _build_services(
        VaultConfig.model_validate(settings),
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    docs = []
    try:
        for name in ("a.md", "b.md", "c.md", "d.md"):
            _seed_file(tmp_vault_dir, name, f"# {name}\n\nBody of {name}.")
            result = await service.ingest(
                IngestRequest(
                    source=name, source_type=SourceType.MARKDOWN, metadata={"doc_type": WORK_ITEM}
                )
            )
            docs.append(await await_pipeline_idle(graph_store, result.document.id, service=service))
        yield lifecycle, sorted(d.id for d in docs)
    finally:
        await service.stop_worker()


@pytest.mark.parametrize("route", ["lifecycle", "direct", "batch"])
@pytest.mark.parametrize("missing", ["source", "target"])
async def test_locked_missing_endpoint(
    scoped_pairs, graph_store, graph_ops_service, route, missing
):
    from sage.models.schemas import BulkLifecycleRequest, BulkLinkRequest
    from tests.sage.test_batch_inference import EdgePlan, EdgeType, PlannedEdge, _run

    lifecycle, (low, high, c, d) = scoped_pairs
    source, target = (low, high) if missing == "target" else (high, low)
    pairs = [(source, target), (c, d)]

    async def write():
        if route == "direct":
            return await graph_ops_service.create_edges(
                BulkLinkRequest(
                    items=[dict(source_id=s, target_id=t, edge_type="supersedes") for s, t in pairs]
                )
            )
        if route == "batch":
            plan = EdgePlan(
                edges=[
                    PlannedEdge(s, t, EdgeType.SUPERSEDES, 1, "version_chain", "v2 > v1")
                    for s, t in pairs
                ]
            )
            return await _run(plan, {}, graph_store, graph_ops_service, lifecycle.transition_table)
        return await lifecycle.bulk_set_lifecycle(
            BulkLifecycleRequest(
                items=[dict(document_id=t, action="supersede", successor_id=s) for s, t in pairs]
            )
        )

    async with _pause_on_endpoint(graph_store, low, write) as (writer, _):
        await graph_store.remove_document(high)
    result = writer.result()
    if route == "batch":
        assert result.edges_created == {"supersedes": 1}
        assert [w.reason for w in result.warnings] == [
            "supersede_target_missing" if missing == "target" else "edge_creation_failed"
        ]
        assert high in result.warnings[0].detail
    else:
        assert result.success_count == result.error_count == 1
        assert result.results[0].error["error"] == "document_not_found"
        assert result.results[0].error["detail"]["document_id"] == high
    assert (await graph_store.get_document(low)).lifecycle_status == "active"
    assert await graph_store.find_edge_by_natural_key(c, d, "supersedes")


@pytest.mark.parametrize("route", ["lifecycle", "batch", "duplicate"])
@pytest.mark.parametrize("change", ["retype", "completed"])
async def test_locked_transition(
    scoped_pairs, graph_store, graph_ops_service, route, change, monkeypatch
):
    from unittest.mock import AsyncMock

    from sage.models.schemas import BulkLifecycleRequest, LinkRequest
    from tests.sage.test_batch_inference import EdgePlan, EdgeType, PlannedEdge, _run
    from tests.sage.test_lifecycle_doc_type_scoping import CONTROL_EXCEPTION

    lifecycle, (source, target, c, d) = scoped_pairs
    sync = AsyncMock()
    monkeypatch.setattr(lifecycle._content, "update_chunk_metadata", sync)
    if route == "duplicate":
        await graph_ops_service._create_edge_strict(
            LinkRequest(source_id=source, target_id=target, edge_type="supersedes")
        )

    async def write():
        if route == "lifecycle":
            return await lifecycle.bulk_set_lifecycle(
                BulkLifecycleRequest(
                    items=[
                        dict(document_id=t, action="supersede", successor_id=s)
                        for s, t in [(source, target), (c, d)]
                    ]
                )
            )
        plan = EdgePlan(
            edges=[PlannedEdge(source, target, EdgeType.SUPERSEDES, 1, "version_chain", "v2 > v1")]
        )
        return await _run(
            plan,
            {},
            graph_store,
            graph_ops_service,
            lifecycle.transition_table,
            content_store=lifecycle._content,
        )

    async with _pause_on_endpoint(graph_store, source, write) as (writer, _):
        await graph_store.update_document(
            target,
            {"doc_type": CONTROL_EXCEPTION}
            if change == "retype"
            else {"lifecycle_status": "completed"},
        )
    result = writer.result()
    refused = change == "retype"
    expected = "active" if refused else "archived"
    assert (await graph_store.get_document(target)).lifecycle_status == expected
    assert bool(await graph_store.find_edge_by_natural_key(source, target, "supersedes")) == (
        not refused or route == "duplicate"
    )
    if route == "lifecycle":
        assert result.results[1].status == "success"
        if refused:
            assert result.results[0].error["error"] == "invalid_lifecycle_transition"
    else:
        assert [w.reason for w in result.warnings] == (
            ["supersede_target_not_transitionable"] if refused else []
        )
        assert result.edges_created == (
            {"supersedes": 1} if not refused and route == "batch" else {}
        )
    assert [call.args[1] for call in sync.await_args_list if call.args[0] == target] == (
        [] if refused else [{"lifecycle_status": expected}]
    )


@pytest.mark.parametrize("delete_first", [True, False])
async def test_repair_duplicate_lifetime(
    scoped_pairs, graph_store, graph_ops_service, monkeypatch, lock_manager, delete_first
):
    from psycopg.errors import LockNotAvailable

    from sage.models.schemas import LinkRequest
    from sage.services.batch_inference import (
        EdgeInferenceEngine,
        InferenceItem,
        ParsedMetadata,
        resolve_and_execute,
    )

    life, (a, b, c, _) = scoped_pairs

    async def seed(t):
        return (
            await graph_ops_service._create_edge_strict(
                LinkRequest(
                    source_id=a,
                    target_id=t,
                    edge_type="supersedes",
                    rationale="[version_chain] inferred",
                    rationale_kind="version_chain",
                )
            )
        ).edge

    prior = await seed(c)
    await life._set_lifecycle(c, SetLifecycleRequest(action="archive"))
    items = [
        InferenceItem(
            ref, ref != "middle.md", ParsedMetadata(title="one", version=v, doc_type="work_item")
        )
        for ref, v in [(a, "v3"), ("middle.md", "v2"), (c, "v1")]
    ]
    engine = EdgeInferenceEngine(life._config.edge_inference, graph_ops_service._edge_type_registry)
    plan = engine.build_edge_plan([items[1]], [items[0], items[2]], [prior])
    edge = await seed(b)
    update = graph_store._exec_update_document
    blocked = []

    async def interleave(conn, doc_id, updates):
        if doc_id == b and not delete_first:
            # A DELETE on a separate connection must wait through the transition.
            try:
                async with graph_store._pool.connection() as other, other.transaction():
                    await other.execute("SET LOCAL lock_timeout='500ms'")
                    await other.execute("DELETE FROM edges WHERE id=%s", (edge.id,))
            except LockNotAvailable:
                blocked.append(edge.id)
        return await update(conn, doc_id, updates)

    monkeypatch.setattr(graph_store, "_exec_update_document", interleave)
    if delete_first:
        assert (await graph_ops_service.unlink(edge.id)).deleted
    result = await resolve_and_execute(
        plan, {"middle.md": b}, graph_store, graph_ops_service, life, lock_manager, life._content
    )
    assert [e.target_id for e in await graph_store.get_edges_by_source(a)] == [b]
    assert [e.target_id for e in await graph_store.get_edges_by_source(b)] == [c]
    assert (await graph_store.get_document(b)).lifecycle_status == "blocked"
    assert blocked == ([] if delete_first else [edge.id])
    assert result.edges_created == {"supersedes": 2 if delete_first else 1}
    assert result.edges_removed == 1 and result.edges_dropped == 0 and not result.warnings


@pytest.mark.parametrize("change", ["unchanged", "reactivate", "complete", "source", "target"])
async def test_landed_target_rechecked(
    scoped_pairs,
    lifecycle_service,
    graph_store,
    graph_ops_service,
    lock_manager,
    monkeypatch,
    change,
):
    from unittest.mock import AsyncMock

    from sage.models.enums import EdgeType
    from sage.models.schemas import LinkRequest
    from sage.services.batch_inference import (
        EdgePlan,
        PlannedEdge,
        PlannedEdgeRemoval,
        resolve_and_execute,
    )

    _, (low, high, c, d) = scoped_pairs
    source, target = (high, low) if change == "source" else (low, high)
    await lifecycle_service._set_lifecycle(target, SetLifecycleRequest(action="archive"))
    prior = (
        await graph_ops_service._create_edge_strict(
            LinkRequest(source_id=d, target_id=c, edge_type="supersedes")
        )
    ).edge
    plan = EdgePlan(
        edges=[
            PlannedEdge(
                source,
                target,
                EdgeType.SUPERSEDES,
                1,
                "version_chain",
                "replacement",
                repair_group="g",
            ),
            PlannedEdge(c, d, EdgeType.SUPERSEDES, 1, "version_chain", "independent"),
        ],
        removals=[PlannedEdgeRemoval(prior.id, d, c, "supersedes", "repair", "g")],
    )
    sync = AsyncMock()

    async def run():
        return await resolve_and_execute(
            plan,
            {},
            graph_store,
            graph_ops_service,
            lifecycle_service,
            lock_manager,
            lifecycle_service._content,
        )

    async with _pause_on_endpoint(graph_store, low, run) as (writer, _):
        if change in ("source", "target"):
            await graph_store.remove_document(high)
        elif change != "unchanged":
            await graph_store.update_document(
                target, {"lifecycle_status": "completed" if change == "complete" else "active"}
            )
        monkeypatch.setattr(lifecycle_service._content, "update_chunk_metadata", sync)
    result = writer.result()
    refusal = {
        "source": "edge_creation_failed",
        "target": "supersede_target_missing",
        "complete": "supersede_target_not_transitionable",
    }.get(change)
    assert await graph_store.find_edge_by_natural_key(c, d, "supersedes")
    assert [w.reason for w in result.warnings] == (
        [refusal, "chain_repair_withheld"] if refusal else []
    )
    assert bool(await graph_store.get_edge(prior.id)) == bool(refusal)
    assert bool(await graph_store.find_edge_by_natural_key(source, target, "supersedes")) == (
        not refusal
    )
    assert result.edges_created == {"supersedes": 1 if refusal else 2}
    assert result.edges_dropped == int(bool(refusal))
    if change != "target":
        assert (await graph_store.get_document(target)).lifecycle_status == (
            "completed" if change == "complete" else "archived"
        )
    assert [call.args[1] for call in sync.await_args_list if call.args[0] == target] == (
        [{"lifecycle_status": "archived"}] if change == "reactivate" else []
    )


@pytest.mark.parametrize("token", [False, True])
@pytest.mark.parametrize(
    "case", ["supplied", "retained", "unique", "block_first", "valid", "version", "retype", "block"]
)
async def test_forced_competing_edit(
    tmp_vault_dir,
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    case,
    token,
):
    from sage.models.schemas import (
        BulkLifecycleRequest,
        BulkMetadataRequest,
        Tier3Patch,
        UpdateMetadataRequest,
    )
    from sage.services.metadata import MetadataService
    from tests.sage.test_lifecycle_doc_type_scoping import _scoped
    from tests.sage.test_tier3_metadata import _config_dict_with_tier3

    cfg = VaultConfig.model_validate(_scoped(_config_dict_with_tier3(tmp_vault_dir)))
    if case == "unique":
        next(t for t in cfg.document_types.doc_types if t.value == "ticket").unique_keys = [
            "ticket_id"
        ]
        assert not await graph_store.tier3_unique_index_exists("ticket", "ticket_id")
    life, service = _build_services(
        cfg,
        graph_store,
        lock_manager,
        stub_content_store,
        stub_embedding_provider,
        stub_abstraction_provider,
    )
    metadata = MetadataService(graph_store, lock_manager, cfg, stub_content_store)
    kind = (
        "work_item"
        if case.startswith("block")
        else "legacy_ticket"
        if case == "unique"
        else "failure_record"
    )
    docs = []
    async with asyncio.TaskGroup() as tasks:
        try:
            for name in ("one.md", "two.md", "three.md"):
                _seed_file(tmp_vault_dir, name, f"# Body of {name}")
                result = await service.ingest(
                    IngestRequest(
                        source=name, source_type=SourceType.MARKDOWN, metadata={"doc_type": kind}
                    )
                )
                docs.append(
                    await await_pipeline_idle(graph_store, result.document.id, service=service)
                )
            low, high, other = sorted(docs, key=lambda d: d.id)
            force_first = case in ("version", "retype", "block")
            old, new = (high, low) if force_first else (low, high)
            fields = {"tier3_metadata": {"severity": "high"}}
            if case == "unique":
                fields = {"tier3_metadata": {"ticket_id": "T-0001"}}
            elif case == "retained":
                fields = {"metadata": {"doc_type": "misc"}}
            elif case.startswith("block"):
                fields = {"metadata": {"doc_type": "control_exception"}}
            request = IngestRequest(
                source=new.source_path,
                source_type=SourceType.MARKDOWN,
                force=True,
                predecessor_id=old.id,
                expected_head_version=old.version_token if token else None,
                **fields,
            )

            async def force():
                try:
                    await service.ingest(request)
                except SAGEError as exc:
                    return exc.code
                return None

            async with _pause_on_endpoint(graph_store, old.id, force) as (writer, pid):
                if force_first:
                    if case == "block":
                        op = life.bulk_set_lifecycle(
                            BulkLifecycleRequest(
                                items=[dict(document_id=d.id, action="block") for d in (new, other)]
                            )
                        )
                    else:
                        edit = (
                            {"doc_type": "misc"}
                            if case == "retype"
                            else {"title": "changed", "expected_version": new.version_token}
                        )
                        op = metadata.bulk_update_metadata(
                            BulkMetadataRequest(
                                items=[
                                    dict(document_id=new.id, **edit),
                                    dict(document_id=other.id, title="valid"),
                                ]
                            )
                        )
                    waiting = tasks.create_task(op)
                    async with asyncio.timeout(8), graph_store._pool.connection() as observer:
                        while not waiting.done():
                            wait = await observer.execute(
                                "SELECT 1 FROM pg_locks WHERE NOT granted "
                                "AND %s = ANY(pg_blocking_pids(pid))",
                                (pid,),
                            )
                            if await wait.fetchone():
                                break
                            await asyncio.sleep(0.01)
                        else:
                            pytest.fail("edit did not wait on forced reuse")
                else:
                    if case == "block_first":
                        await life._set_lifecycle(new.id, SetLifecycleRequest(action="block"))
                    else:
                        patch = {
                            "supplied": dict(doc_type="misc"),
                            "retained": dict(tier3_metadata=Tier3Patch(set={"severity": "high"})),
                            "unique": dict(doc_type="ticket"),
                            "valid": dict(title="edited"),
                        }[case]
                        await metadata._update_metadata(new.id, UpdateMetadataRequest(**patch))
                    winner = await graph_store.get_document(new.id)
            if force_first:
                result = await waiting
                assert result.results[1].status == "success"
                assert result.results[0].status == "error"
                assert (
                    result.results[0].error["error"]
                    == {
                        "version": "stale_read",
                        "retype": "tier3_doc_type_change_stale_keys",
                        "block": "invalid_action",
                    }[case]
                )
            expected = {
                "supplied": "tier3_schema_violation",
                "retained": "tier3_schema_violation",
                "unique": "tier3_unique_constraint_inactive",
                "block_first": "lifecycle_state_not_applicable",
            }.get(case)
            assert writer.result() == expected
            assert bool(
                await graph_store.find_edge_by_natural_key(new.id, old.id, "supersedes")
            ) == (expected is None)
            if expected:
                assert await graph_store.get_document(new.id) == winner
                assert await graph_store.get_document(old.id) == old
            else:
                after = await await_pipeline_idle(graph_store, new.id, service=service)
                assert after.lifecycle_status == "active"
                assert after.doc_type == (
                    "control_exception" if case == "block" else "failure_record"
                )
                assert after.title == ("edited" if case == "valid" else new.title)
                if case != "block":
                    assert after.tier3_metadata == {"severity": "high"}
        finally:
            await service.stop_worker()
