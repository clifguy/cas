"""Lifecycle state machine and transition validation (BH-012 through BH-017).

The transition table is the central data structure, built from the vault's
lifecycle configuration. It powers both validation and the 409 valid_actions
error response.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sage.adapters.interfaces import (
    ContentStore,
    EdgeEndpointMissing,
    GraphStore,
    NaturalKeyConflict,
    SupersessionCycle,
)
from sage.api.errors import (
    DocumentNotFoundError,
    InvalidActionError,
    InvalidLifecycleTransitionError,
    MissingFieldError,
    RelocationProvenanceMismatchError,
    ReservedTransitionError,
    SAGEError,
    SelfReferentialEdgeError,
    SupersedesEdgeExistsError,
    SupersedeTargetNotActiveError,
    SupersessionCycleError,
    UnexpectedFieldError,
)
from sage.config import (
    RELOCATED_STATE,
    RELOCATION_ACTION,
    TransitionTable,
    VaultConfig,
    build_transition_table,
    document_scope,
)
from sage.models.enums import (
    LIGHT_DEFAULT_THRESHOLD,
    TERMINAL_PIPELINE_STATUSES,
    EdgeType,
    RationaleKind,
    ResolutionPolicy,
    ResponseMode,
)
from sage.models.schemas import (
    BulkLifecycleItemResult,
    BulkLifecycleRequest,
    BulkLifecycleResponse,
    Document,
    Edge,
    FieldChange,
    SetLifecycleRequest,
    SetLifecycleResponse,
)
from sage.request_identity import asserted_agent, current_actor, edge_attribution, modifier_fields
from sage.services._bulk_envelope import resolve_item_document_id, sage_error_to_envelope
from sage.services._dry_run import DRY_RUN_SENTINEL_EDGE_ID as _DRY_RUN_SENTINEL_EDGE_ID
from sage.services.cancellation import cancelled_once
from sage.services.deprecations import with_item_coverage_warnings
from sage.services.document_surface import (
    index_follows_a_cancelled_change,
    settle_search_index,
)
from sage.storage.locks import DocumentLockManager


@dataclass
class SupersedeTransition:
    """Pre-built supersede transition ready for atomic commit.

    Produced by LifecycleService.prepare_supersede and consumed by
    IngestionService when a supersede is bundled with a new document
    insert (BH-136).
    """

    predecessor_updates: dict
    edge: Edge


def validate_relocation_landing(from_state: str, action: str, to_state: str) -> None:
    """Enforce the relocation pointer requirement even on lenient tables."""
    if to_state == RELOCATED_STATE and action != RELOCATION_ACTION:
        raise ReservedTransitionError(
            from_state,
            action,
            to_state,
            f"only '{RELOCATION_ACTION}' may land a document in "
            f"'{RELOCATED_STATE}', because the relocation pointer is "
            "required on that action alone",
        )


async def refuse_supersession_cycle(
    store: GraphStore, predecessor_id: str, successor_id: str
) -> None:
    """Raise ``SupersessionCycleError`` if the predecessor already supersedes the successor.

    This reads stored state without a lock, for a call that writes no edge or
    has work to do first. The store checks again, under lock, when it writes one.
    """
    if successor_id in await store.get_supersedes_lineage(predecessor_id):
        raise SupersessionCycleError(predecessor_id, successor_id)


class LifecycleService:
    def __init__(
        self,
        graph_store: GraphStore,
        lock_manager: DocumentLockManager,
        config: VaultConfig,
        content_store: ContentStore | None = None,
    ) -> None:
        self._store = graph_store
        self._locks = lock_manager
        self._config = config
        self._content = content_store
        self._table = build_transition_table(config)

    @property
    def transition_table(self) -> TransitionTable:
        return self._table

    def _writer(self, modified_by: str | None) -> str:
        """Who a transition is attributed to: the authenticated
        principal where the request carries one, otherwise the writer the
        calling operation supplies, otherwise the vault owner."""
        return current_actor() or modified_by or self._config.vault.owner

    async def _set_lifecycle(
        self,
        document_id: str,
        request: SetLifecycleRequest,
        *,
        modified_by: str | None = None,
        index_warnings: list[str] | None = None,
    ) -> SetLifecycleResponse:
        """Execute a lifecycle state transition (or preview it on dry-run).

        A failed search-index write after the stored transition is a warning on
        the response, and is appended to ``index_warnings`` when given, for a
        caller that wants it apart from the pipeline advisory.

        When ``request.dry_run`` is True, runs every validator in
        the same order as a real run but skips the persistence call
        (``update_document`` / ``supersede_atomic``) and the chunk-store
        sync. The response carries the would-be document and, for
        ``supersede``, a would-be ``created_edge`` with sentinel id
        ``<dry-run>`` (the real id is non-deterministic at commit time).

        Raises:
            DocumentNotFoundError: document_id does not exist.
            InvalidActionError: action is unknown (400).
            InvalidLifecycleTransitionError: action invalid from current state (409).
            SelfReferentialEdgeError: successor_id is the document itself.
            DocumentNotFoundError: successor_id does not exist (supersede).
            ReservedTransitionError: the table breaks the relocation reservation.
            SupersedesEdgeExistsError: the supersede would duplicate an edge.
            SupersessionCycleError: the document already supersedes its successor.
        """
        written = None if request.dry_run else self._content
        async with (
            self._locks.lock(document_id),
            index_follows_a_cancelled_change(self._store, written, document_id),
        ):
            doc = await self._store.get_document(document_id)
            if doc is None:
                raise DocumentNotFoundError(document_id)

            # Validate action is known (400 vs 409 distinction). Both
            # questions are asked for the document's doc_type, so an action
            # scoped away from it is unknown here (CAS-ADR-054).
            scope = document_scope(doc.doc_type)
            if not self._table.is_known_action(request.action, scope):
                raise InvalidActionError(request.action, self._table.known_actions(scope))

            # Validate transition from current state
            result = self._table.validate_transition(doc.lifecycle_status, request.action, scope)
            if result is None:
                valid = self._table.get_valid_actions(doc.lifecycle_status, scope)
                raise InvalidLifecycleTransitionError(
                    doc.lifecycle_status,
                    request.action,
                    valid,
                    pipeline_status=doc.pipeline_status.value if doc.pipeline_status else None,
                )

            to_state, creates_edge = result

            # Keyed on the state the transition lands in, not on the
            # action's name. The invariant is a property of the state --
            # a document resting in it names where it went -- so an
            # action-keyed guard holds only for as long as one action can
            # reach the state, which is a vault's configuration to decide
            # rather than this code's. The configuration validator
            # reserves the action and the state to each other, and this
            # reads the state so the two cannot drift apart.
            lands_in_relocated = to_state == RELOCATED_STATE

            # The reservation itself, enforced before either write branch
            # rather than only on the one that carries the pointer. The
            # configuration validator refuses a table that breaks it, but
            # an already-on-disk table loads leniently, so a vault can be
            # serving one now -- and a `supersede` row landing in the
            # state would otherwise pass the pointer check and then take
            # the supersede branch, which builds its own update and never
            # writes a pointer, leaving exactly the document the state
            # exists to rule out and no action able to repair it.
            validate_relocation_landing(doc.lifecycle_status, request.action, to_state)
            if request.action == RELOCATION_ACTION and not lands_in_relocated:
                raise ReservedTransitionError(
                    doc.lifecycle_status,
                    request.action,
                    to_state,
                    f"'{RELOCATION_ACTION}' may land a document only in "
                    f"'{RELOCATED_STATE}'; landing it elsewhere would stamp a "
                    "relocation pointer onto a document that has not relocated",
                )

            # Checked before any write, so a relocation that cannot record
            # where the document went leaves the document exactly as it
            # was. The state and the pointer travel together or not at
            # all: a document resting in the relocated state with nothing
            # naming its destination is the one shape the state exists to
            # rule out (CAS-ADR-050).
            if lands_in_relocated and request.relocated_to is None:
                raise MissingFieldError("relocated_to", "relocate requires relocated_to")

            # The converse, and checked here for the same reason: a
            # qualifier supplied with a transition that does not take it
            # is a caller who believes the call does something it does
            # not. Accepting it silently would return a success that
            # confirms the belief. Both are refused before any write.
            if request.action != "supersede" and request.successor_id is not None:
                raise UnexpectedFieldError("successor_id", request.action, "supersede")
            if not lands_in_relocated and request.relocated_to is not None:
                raise UnexpectedFieldError("relocated_to", request.action, RELOCATION_ACTION)

            # A relocation moves a document without modifying it, so the
            # pointer names the bytes that travelled and each side checks
            # that against what it can account for locally (CAS-ADR-050).
            #
            # The origin accounts for either digest it records. It cannot
            # know which of its two byte-sets the caller took: a caller
            # still holding the file it originally ingested relocates
            # that, while a caller that does not fetches what the vault
            # serves, which is the retained copy. Under a binding that
            # rewrites its copy at rest (CAS-ADR-043) the second is the
            # ordinary case -- an Office package carries that store's own
            # enrichment, so the two digests differ by design and the only
            # byte channel out serves the stamped copy. Admitting the
            # provenance digest alone would refuse every relocation out of
            # such a vault while the integrity audit reported the document
            # healthy. Two known values is not any value: a digest
            # matching neither is still refused.
            #
            # Nothing is followed and nothing is read from the counterpart:
            # a caller-supplied value is tested against this record, which
            # is what keeps the check available across deployments and
            # leaves the no-engine-follows-a-pointer rule intact.
            #
            # Below the qualifier refusals rather than above them, because
            # a call supplying a field the action does not take has not yet
            # described a coherent operation, and answering its digest
            # first would answer a question it did not ask. Still above
            # every write, on the same reasoning as those refusals.
            if lands_in_relocated:
                accounted = {doc.source_content_hash}
                if doc.stored_content_hash is not None:
                    accounted.add(doc.stored_content_hash)
                if request.relocated_to.source_content_hash not in accounted:
                    raise RelocationProvenanceMismatchError(
                        "relocated_to",
                        request.relocated_to.source_content_hash,
                        doc.source_content_hash,
                        also_accounted=(
                            doc.stored_content_hash
                            if doc.stored_content_hash != doc.source_content_hash
                            else None
                        ),
                    )

            created_edge: Edge | None = None

            # Supersede-specific validation (BH-016, BH-017) and atomic commit.
            # The lifecycle flip and the supersedes edge insert run in a
            # single database transaction so a mid-operation failure cannot
            # leave the predecessor archived without the corresponding
            # edge (BH-135).
            if request.action == "supersede":
                if not request.successor_id:
                    raise MissingFieldError("successor_id", "supersede requires successor_id")
                if request.successor_id == document_id:
                    raise SelfReferentialEdgeError(document_id)
                new_doc = await self._store.get_document(request.successor_id)
                if new_doc is None:
                    raise DocumentNotFoundError(request.successor_id)

                now = datetime.now(timezone.utc)
                predecessor_updates = {
                    "lifecycle_status": to_state,
                    "updated_at": now.isoformat(),
                    **modifier_fields(self._writer(modified_by)),
                }
                if request.dry_run:
                    existing = await self._store.find_edge_by_natural_key(
                        request.successor_id, document_id, "supersedes"
                    )
                    if existing is not None:
                        raise SupersedesEdgeExistsError(
                            document_id, request.successor_id, existing.id, doc.lifecycle_status
                        )
                    await refuse_supersession_cycle(self._store, document_id, request.successor_id)
                # On dry-run, build the would-be edge with a
                # sentinel id so callers can never mistake it for a
                # persisted edge. On real-run, mint the real uuid up
                # front so it can be returned alongside the document.
                edge_id = _DRY_RUN_SENTINEL_EDGE_ID if request.dry_run else str(uuid.uuid4())
                edge = Edge(
                    id=edge_id,
                    source_id=request.successor_id,
                    target_id=document_id,
                    edge_type=EdgeType.SUPERSEDES,
                    resolution_policy=ResolutionPolicy.NONE,
                    created_at=now,
                    **edge_attribution(self._writer(modified_by)),
                )
                if request.dry_run:
                    # Compute the would-be predecessor without persisting.
                    # `model_copy` receives the raw `datetime` so Pydantic's
                    # serializer does not warn on a string `updated_at`; the
                    # store-bound dict keeps the ISO string it expects.
                    updated_doc = doc.model_copy(update={**predecessor_updates, "updated_at": now})
                    created_edge = edge
                else:
                    try:
                        updated_doc = await self._store.supersede_atomic(
                            document_id, predecessor_updates, edge
                        )
                    except EdgeEndpointMissing as exc:
                        raise DocumentNotFoundError(exc.document_id) from exc
                    except SupersessionCycle as exc:
                        raise SupersessionCycleError(document_id, request.successor_id) from exc
                    except NaturalKeyConflict as exc:
                        existing = await self._store.find_edge_by_natural_key(
                            request.successor_id, document_id, "supersedes"
                        )
                        if existing is None:
                            # A purge of either document takes the edge with it.
                            for endpoint in (document_id, request.successor_id):
                                if await self._store.get_document(endpoint) is None:
                                    raise DocumentNotFoundError(endpoint) from exc
                        raise SupersedesEdgeExistsError(
                            document_id,
                            request.successor_id,
                            existing.id if existing else None,
                            doc.lifecycle_status,
                        ) from exc
                    created_edge = edge
            else:
                # Non-supersede actions: single-row update is naturally atomic.
                now = datetime.now(timezone.utc)
                updates: dict = {
                    "lifecycle_status": to_state,
                    "updated_at": now.isoformat(),
                    **modifier_fields(self._writer(modified_by)),
                }
                if lands_in_relocated:
                    updates["relocated_to"] = request.relocated_to
                if request.dry_run:
                    updated_doc = doc.model_copy(update={**updates, "updated_at": now})
                else:
                    updated_doc = await self._store.update_document(document_id, updates)

            # A purge does not take the per-document lock, so the row can go
            # between the read above and the write.
            if updated_doc is None:
                raise DocumentNotFoundError(document_id)

            # Sync the new lifecycle_status to the chunk store so its
            # pre-filter pushdown stays accurate after the
            # transition. Best-effort: legacy wiring that omits
            # content_store falls through as a no-op.
            #
            # Skipped on dry-run — the chunk-store sync is a
            # persistence side effect and must not run when the caller
            # asked for a preview.
            warnings: list[str] = []
            if self._content is not None and not request.dry_run:
                warnings = await settle_search_index(
                    self._content.update_chunk_metadata(
                        document_id, {"lifecycle_status": to_state}
                    ),
                    document_id,
                )
                if index_warnings is not None:
                    index_warnings.extend(warnings)

            # Generate warnings (BH-014, BH-015)
            if updated_doc.pipeline_status not in TERMINAL_PIPELINE_STATUSES:
                warnings.append(
                    f"Document pipeline is {updated_doc.pipeline_status}; "
                    f"lifecycle transition completed but pipeline is still in progress."
                )

            # On dry-run, compute the field-level lifecycle_status
            # delta. Real-run responses carry `changes=None`. Skipped if
            # the action is a no-op (e.g., to_state == current state),
            # matching the real-run-absence pattern. The would-be
            # `supersedes` edge stays in `created_edge` and is NOT
            # duplicated in `changes` — edge mutations are a separate
            # concept from document field-level deltas.
            changes: list[FieldChange] | None = None
            if request.dry_run and to_state != doc.lifecycle_status:
                changes = [
                    FieldChange(
                        path="lifecycle_status",
                        before=doc.lifecycle_status,
                        after=to_state,
                    )
                ]
                if lands_in_relocated:
                    changes.append(
                        FieldChange(
                            path="relocated_to",
                            before=(
                                doc.relocated_to.model_dump(mode="json")
                                if doc.relocated_to
                                else None
                            ),
                            after=request.relocated_to.model_dump(mode="json")
                            if request.relocated_to
                            else None,
                        )
                    )

            return SetLifecycleResponse(
                document=updated_doc,
                warnings=warnings if warnings else None,
                dry_run=request.dry_run,
                created_edge=created_edge,
                changes=changes,
            )

    async def bulk_set_lifecycle(self, request: BulkLifecycleRequest) -> BulkLifecycleResponse:
        """Apply one lifecycle transition per item; per-item lock and
        per-item transaction.

        The batch is NOT atomic (CAS-ADR-029). A SAGEError raised by one
        item does not roll back earlier-or-later successful items; the
        item's per-document lock and per-item transaction provide
        isolation. Anything outside the SAGEError hierarchy is treated
        as a programmer or infrastructure bug and propagates out of the
        batch. A failed search-index write after a stored transition is
        reported on the item as a warning.

        Per-item validation surface:
        Each item resolves its identifier through
        ``resolve_item_document_id`` inside the per-item ``try``, so
        ``MissingDocumentIdentifierError`` and
        ``AmbiguousDocumentIdentifierError`` land in the item's error
        envelope having mutated nothing. It then inherits the full
        ``LifecycleService._set_lifecycle`` precondition surface —
        ``DocumentNotFoundError`` for the item's document,
        ``InvalidActionError`` for an action outside the vault-config
        vocabulary, ``InvalidLifecycleTransitionError`` when the table
        does not permit the action from the current state, and, for
        ``supersede``, ``MissingFieldError`` and
        ``DocumentNotFoundError`` on the successor or
        ``SupersedesEdgeExistsError`` on a duplicate edge, or
        ``SupersessionCycleError`` where the versions would form a loop. See
        ``LifecycleService._set_lifecycle`` for other refusals.

        Ingest validation and ``prepare_supersede`` can raise
        ``SupersedeTargetNotActiveError``. Here the table refuses the same condition
        as ``InvalidLifecycleTransitionError``, which is also what
        catches an already-superseded predecessor (no
        ``archived --supersede-->`` row), so there is no separate
        chain-head check. ``IdenticalContentSupersedeError`` compares
        content hashes, which this path never reads.

        A non-terminal ``pipeline_status`` is not part of the surface
        either, on ``complete`` or on any other action: the transition
        applies and the item's ``warnings`` carries the
        pipeline-still-in-progress advisory. Waiting for a terminal
        ``pipeline_status`` before completing a document is a judgement
        about whether to record a resting state on a document whose
        abstraction may still fail — not a way to avoid a refusal,
        because none is raised here.

        Empty ``items`` is valid: the response carries an empty
        ``results`` array and all counts are zero. Callers building
        bulk operations programmatically may pass ``items=[]`` without
        special-casing the call site.

        The performance win versus N sequential ``update_lifecycle``
        MCP calls comes from eliminating per-call MCP framing overhead
        and asyncio scheduling between items; the per-document lock and
        the per-item database transaction are unchanged.

        ``request.response_mode`` controls per-item payload
        depth. ``light`` drops the per-item ``document`` body from
        success entries; failure entries always carry the full structured
        error envelope. When unset, the default-resolution rule mirrors
        ``search``: batches with more than
        ``LIGHT_DEFAULT_THRESHOLD = 5`` items default to ``light``,
        smaller batches default to ``full``.
        """
        with self._locks.hold_services(), asserted_agent(request.agent):
            return await cancelled_once(self._bulk_set_lifecycle)(request)

    async def _bulk_set_lifecycle(self, request: BulkLifecycleRequest) -> BulkLifecycleResponse:
        """The body of :meth:`bulk_set_lifecycle`."""
        # Resolve the effective response_mode the same way
        # ``RetrievalService._edges`` does, but driven by ``len(items)``
        # instead of ``total_count``. The default-threshold rule is
        # courtesy for the human-readable single-item call; the bulk
        # endpoint exists precisely for the case where ``full`` becomes
        # ruinous (28-item batch in the field report ~79K chars).
        effective_mode = request.response_mode
        if effective_mode is None:
            effective_mode = (
                ResponseMode.LIGHT
                if len(request.items) > LIGHT_DEFAULT_THRESHOLD
                else ResponseMode.FULL
            )

        results: list[BulkLifecycleItemResult] = []
        for item in request.items:
            # Best-effort id for the error envelope's echo: the supplied
            # value when exactly one is present, the canonical when both
            # are (ambiguous), None when neither is (missing).
            echo_id = item.document_id if item.document_id is not None else item.doc_id
            single = SetLifecycleRequest(
                action=item.action,
                successor_id=item.successor_id,
                relocated_to=item.relocated_to,
                # Propagate envelope dry_run to each per-item
                # call. Per-item override is not supported.
                dry_run=request.dry_run,
            )
            try:
                # Resolve document_id/doc_id before the transition so an
                # ambiguous/missing item performs no mutation; the raised
                # SAGEError lands in the per-item error envelope below.
                resolved_id = resolve_item_document_id(
                    item.document_id, item.doc_id, tool="update_lifecycles"
                )
                response = await self._set_lifecycle(resolved_id, single)
                results.append(
                    BulkLifecycleItemResult(
                        document_id=resolved_id,
                        status="success",
                        # Light mode: drop the document body. The
                        # caller already knows the document_id (they
                        # passed it); the body's primary bloat field
                        # (semantic_abstract) and the rest are stripped.
                        document=(
                            response.document if effective_mode == ResponseMode.FULL else None
                        ),
                        warnings=response.warnings,
                        # Propagate the per-item changes block
                        # from the single-item service. Populated only
                        # on dry-run; small enough to survive light
                        # mode, so the response_mode gate above does
                        # not apply.
                        changes=response.changes,
                        # Propagate the would-be / committed supersedes
                        # edge so callers can confirm the atomic edge
                        # creation on successful supersede items.
                        # Small payload; survives light mode.
                        created_edge=response.created_edge,
                    )
                )
            except SAGEError as exc:
                results.append(
                    BulkLifecycleItemResult(
                        document_id=echo_id,
                        status="error",
                        error=sage_error_to_envelope(exc),
                    )
                )
        success_count = sum(1 for r in results if r.status == "success")
        built = BulkLifecycleResponse(
            results=results,
            success_count=success_count,
            error_count=len(results) - success_count,
            total=len(results),
            # Envelope echo so callers can confirm the batch ran
            # as a preview even when every per-item document was
            # dropped under light response_mode.
            dry_run=request.dry_run,
        )
        return with_item_coverage_warnings("update_lifecycles", built)

    def prepare_supersede(
        self,
        predecessor: Document,
        successor_id: str,
        *,
        rationale: str | None = None,
        rationale_kind: RationaleKind = RationaleKind.MANUAL,
        modified_by: str | None = None,
    ) -> SupersedeTransition:
        """Validate the supersede transition and build the writes for it
        without committing. Used by IngestionService to bundle the
        predecessor flip and edge insert into the same database transaction
        as the new document insert (BH-136), and by batch edge inference
        to commit a planned Tier-1 supersession atomically.

        The caller is responsible for ensuring `predecessor` is freshly
        loaded and that the calling context holds whatever lock is
        appropriate.

        `rationale` and `rationale_kind` land on the built edge. An
        auto-inference caller must stamp its typed provenance here — the
        chain-repair provenance gate reads the `rationale_kind` column,
        and an inferred edge left at the default `manual` would downgrade
        every future repair of its chain to staging review.

        Raises:
            SupersedeTargetNotActiveError: `supersede` is not a legal
                transition from the predecessor's state (409). Ingest
                and batch inference recheck this under the predecessor
                lock after their initial validation.
            ReservedTransitionError: the supersede would land in relocated.
        """
        scope = document_scope(predecessor.doc_type)
        result = self._table.validate_transition(predecessor.lifecycle_status, "supersede", scope)
        if result is None:
            raise SupersedeTargetNotActiveError(
                predecessor.id,
                predecessor.lifecycle_status,
                self._table.states_allowing("supersede", scope),
            )
        to_state, _ = result
        validate_relocation_landing(predecessor.lifecycle_status, "supersede", to_state)
        now = datetime.now(timezone.utc)
        predecessor_updates = {
            "lifecycle_status": to_state,
            "updated_at": now.isoformat(),
            **modifier_fields(self._writer(modified_by)),
        }
        edge = Edge(
            id=str(uuid.uuid4()),
            source_id=successor_id,
            target_id=predecessor.id,
            edge_type=EdgeType.SUPERSEDES,
            resolution_policy=ResolutionPolicy.NONE,
            created_at=now,
            rationale=rationale,
            rationale_kind=rationale_kind,
            **edge_attribution(self._writer(modified_by)),
        )
        return SupersedeTransition(predecessor_updates=predecessor_updates, edge=edge)
