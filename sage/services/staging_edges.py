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

from sage.adapters.interfaces import GraphStore
from sage.api.errors import (
    InvalidActionError,
    InvalidParameterError,
    SAGEError,
    StagingEdgeNotFoundError,
)
from sage.config import VaultConfig
from sage.models.schemas import (
    StagingEdgeConfirmResponse,
    StagingEdgeDismissResponse,
    StagingEdgeListResponse,
)
from sage.request_identity import asserted_agent
from sage.services.edge_inference_rules import InferenceRuleError
from sage.services.graph_ops import GraphOpsService

#: The actions that resolve a staging edge; any other is refused.
STAGING_EDGE_ACTIONS: tuple[str, ...] = ("confirm", "dismiss")


class StagingEdgesService:
    def __init__(
        self,
        graph_store: GraphStore,
        config: VaultConfig,
        graph_ops_service: GraphOpsService | None = None,
    ) -> None:
        self._store = graph_store
        self._config = config
        self._graph_ops = graph_ops_service or GraphOpsService(graph_store, config)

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

        Revalidate the candidate against the current vault vocabulary and
        freeze its policy and anchors through the normal graph write path.
        Refusals leave the candidate available for review. A production
        natural-key collision consumes the candidate and returns the existing
        edge's ID without rewriting its rationale, attribution, or anchors.
        The insert precedes deletion, so a retry also repairs an interrupted
        confirmation after the production insert.
        """
        staging = await self._store.get_staging_edge(edge_id)
        if staging is None:
            raise StagingEdgeNotFoundError(edge_id)

        try:
            request = self._graph_ops.inferred_link_request(
                staging.source_id,
                staging.target_id,
                staging.edge_type,
                rationale=staging.inference_evidence,
                notes=f"Confirmed from staging edge {edge_id}",
            )
            with asserted_agent(agent):
                response = await self._graph_ops._create_edge_impl(
                    request, on_conflict="noop", from_staging=True
                )
        except (InferenceRuleError, SAGEError) as exc:
            if isinstance(exc, SAGEError) and exc.status_code not in (400, 404, 422):
                raise
            raise InvalidParameterError(
                "edge_id",
                edge_id,
                f"cannot promote {staging.edge_type}: {str(exc).rstrip('.')}",
                "The staging candidate remains available for review.",
            ) from exc
        await self._store.delete_staging_edge(edge_id)

        return StagingEdgeConfirmResponse(
            confirmed=True,
            staging_edge_id=edge_id,
            production_edge_id=response.edge.id,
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
