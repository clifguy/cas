"""Staging edge operations: list, update (confirm or dismiss).

Owns the work behind the staging-edge endpoints and the ``update_staging_edge``
tool:
- GET /staging-edges -- list all Tier 2 staging edges (BE-010).
- POST /staging-edges/{edge_id} -- resolve a staging edge by ``action``; the
  dispatch both request surfaces share (CAS-ADR-052).
- POST /staging-edges/{edge_id}/confirm -- promote a staging edge to
  production (BE-011): mint UUID, construct Edge, insert + delete sequence.
- POST /staging-edges/{edge_id}/dismiss -- delete a staging edge without
  promotion (BE-012).
"""

import uuid
from datetime import datetime, timezone

from sage.adapters.interfaces import EdgeDefinitionBusy, GraphStore
from sage.api.errors import EdgeDefinitionBusyError, InvalidActionError, StagingEdgeNotFoundError
from sage.config import VaultConfig
from sage.models.schemas import (
    Edge,
    StagingEdgeConfirmResponse,
    StagingEdgeDismissResponse,
    StagingEdgeListResponse,
)
from sage.request_identity import asserted_agent, edge_attribution
from sage.storage.edge_provenance import derive_rationale_kind

#: The actions that resolve a staging edge; any other is refused.
STAGING_EDGE_ACTIONS: tuple[str, ...] = ("confirm", "dismiss")


class StagingEdgesService:
    def __init__(self, graph_store: GraphStore, config: VaultConfig) -> None:
        self._store = graph_store
        self._config = config

    async def list_staging_edges(self) -> StagingEdgeListResponse:
        """Return all Tier 2 suggested edges awaiting review.

        Which edges are staged is decided by the vault's edge-inference
        tiers, so the answer names the configuration it was computed under
        (CAS-ADR-055).
        """
        edges = await self._store.list_staging_edges()
        response = StagingEdgeListResponse(items=edges, count=len(edges))
        response.read_meta = response.read_meta.stamped(self._config.fingerprint())
        return response

    async def confirm_staging_edge(
        self, edge_id: str, agent: str | None = None
    ) -> StagingEdgeConfirmResponse:
        """Promote a staging edge to the production edge table.

        ``agent``, when given, is the asserted agent recorded on the
        production edge in place of the one the request's User-Agent names.

        Mints a new production-edge UUID, copies source/target/edge_type
        from the staging record, sequences insert + delete. The staging
        evidence becomes the edge's rationale, and its ``rationale_kind``
        is derived from the evidence prefix, as ``create_edges`` derives
        it; evidence with no recognized prefix yields ``manual``.

        Confirm idempotency on natural-key collision:
        If the staging edge's natural-key triple
        ``(source_id, target_id, edge_type)`` already exists in the
        production edges table -- for example, because a parallel
        ``GraphOpsService._create_edge_strict`` call or an earlier auto-inference path
        already created the production edge -- the underlying
        ``insert_edge`` invocation passes ``on_conflict="noop"``, which
        returns the existing production edge's id rather than raising
        ``NaturalKeyConflict``. The staging row is then consumed in either
        case. Callers cannot distinguish "this confirm caused the
        production edge to be created" from "the production edge
        pre-existed; this confirm only consumed the staging row" by
        inspecting the response.

        Insert-then-delete atomicity gap:
        ``insert_edge`` and ``delete_staging_edge`` are sequenced without
        a wrapping transaction. If the delete fails after the insert
        succeeds, the staging row persists alongside the production edge;
        the natural-key triple then exists in both tables until a
        subsequent confirm consumes the orphaned staging row (which is
        itself a silent-idempotent no-op per the rule above).
        Callers should treat confirm as "at-least-once" for the
        production-edge insert and rely on the natural-key UNIQUE
        constraint plus idempotency to absorb retries.
        """
        staging = await self._store.get_staging_edge(edge_id)
        if staging is None:
            raise StagingEdgeNotFoundError(edge_id)

        with asserted_agent(agent):
            attribution = edge_attribution(self._config.vault.owner)
        candidate = Edge(
            id=str(uuid.uuid4()),
            source_id=staging.source_id,
            target_id=staging.target_id,
            edge_type=staging.edge_type,
            created_at=datetime.now(timezone.utc),
            notes=f"Confirmed from staging edge {edge_id}",
            rationale=staging.inference_evidence,
            rationale_kind=derive_rationale_kind(staging.inference_evidence),
            **attribution,
        )
        # If the natural-key triple already exists in production
        # (e.g., a parallel create_edge or earlier auto-inference path
        # already created the edge), confirm-staging is idempotent:
        # consume the staging row and surface the existing production
        # edge's id rather than raising NaturalKeyConflict to the caller.
        try:
            stored, _created = await self._store.insert_edge(candidate, on_conflict="noop")
        except EdgeDefinitionBusy as exc:
            raise EdgeDefinitionBusyError(edge_id) from exc
        await self._store.delete_staging_edge(edge_id)

        return StagingEdgeConfirmResponse(
            confirmed=True,
            staging_edge_id=edge_id,
            production_edge_id=stored.id,
        )

    async def update_staging_edge(
        self, edge_id: str, action: str, agent: str | None = None
    ) -> StagingEdgeConfirmResponse | StagingEdgeDismissResponse:
        """Resolve a staging edge by ``action``: confirm it or dismiss it.

        An action outside ``STAGING_EDGE_ACTIONS`` is refused with
        ``invalid_action`` naming the accepted ones. ``agent`` is recorded on
        the production edge a confirm creates; a dismiss records nothing.
        """
        if action not in STAGING_EDGE_ACTIONS:
            raise InvalidActionError(action, list(STAGING_EDGE_ACTIONS))
        if action == "confirm":
            # Confirm inserts the production edge and then deletes the staging
            # row without one wrapping transaction. A delete that fails after
            # the insert leaves the staging row beside the new edge until a
            # later confirm consumes it, which the natural-key idempotency
            # turns into a no-op.
            return await self.confirm_staging_edge(edge_id, agent=agent)
        return await self.dismiss_staging_edge(edge_id)

    async def dismiss_staging_edge(self, edge_id: str) -> StagingEdgeDismissResponse:
        """Delete a staging edge without creating a production edge."""
        staging = await self._store.get_staging_edge(edge_id)
        if staging is None:
            raise StagingEdgeNotFoundError(edge_id)
        await self._store.delete_staging_edge(edge_id)
        return StagingEdgeDismissResponse(dismissed=True, staging_edge_id=edge_id)
