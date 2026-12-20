"""Staging edge operations: list, update (confirm or dismiss).

Owns the work behind the staging-edge endpoints and the ``update_staging_edge``
tool:
- GET /staging-edges -- list all Tier 2 staging edges (BE-010).
- POST /staging-edges/{edge_id} -- resolve a staging edge by ``action``; the
  dispatch both request surfaces share (CAS-ADR-052).
- POST /staging-edges/{edge_id}/confirm -- promote a staging edge to
  production through the ordinary edge write (CAS-ADR-063).
- POST /staging-edges/{edge_id}/dismiss -- delete a staging edge without
  promotion (BE-012).
"""

from sage.adapters.interfaces import GraphStore
from sage.api.errors import (
    InvalidActionError,
    InvalidParameterError,
    RetiredEdgeTypeError,
    StagingEdgeNotFoundError,
    UndeclaredEdgeTypeError,
)
from sage.config import VaultConfig
from sage.models.enums import EdgeType, ResolutionPolicy
from sage.models.schemas import (
    LinkRequest,
    StagingEdgeConfirmResponse,
    StagingEdgeDismissResponse,
    StagingEdgeListResponse,
)
from sage.request_identity import asserted_agent
from sage.services.graph_ops import GraphOpsService, endpoint_anchors

#: The actions that resolve a staging edge; any other is refused.
STAGING_EDGE_ACTIONS: tuple[str, ...] = ("confirm", "dismiss")


class StagingEdgesService:
    def __init__(
        self, graph_store: GraphStore, config: VaultConfig, graph_ops_service: GraphOpsService
    ) -> None:
        self._store = graph_store
        self._config = config
        self._graph_ops = graph_ops_service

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

        The ordinary edge write freezes the policy and uses each endpoint
        as its own anchor where the policy requires one (CAS-ADR-063).
        Staging evidence becomes the production edge rationale and its
        prefix determines the rationale kind.

        A refusal leaves the staging row available for dismissal. After a
        successful write, the staging row is deleted. If the natural key
        already exists for a candidate eligible for confirmation,
        including on retry after a failed staging delete,
        confirmation returns the existing production edge's id and keeps
        its stored fields.
        """
        staging = await self._store.get_staging_edge(edge_id)
        if staging is None:
            raise StagingEdgeNotFoundError(edge_id)

        if staging.edge_type == EdgeType.SUPERSEDES:
            raise InvalidParameterError(
                "edge_id",
                edge_id,
                "a staged supersedes candidate cannot be confirmed",
                "Dismiss the candidate and supersede the document with update_lifecycles.",
            )

        if staging.edge_type in (EdgeType.MERGED_FROM, EdgeType.RETRACTS):
            raise InvalidParameterError(
                "edge_id",
                edge_id,
                f"a staged {staging.edge_type} candidate cannot be confirmed",
                "Dismiss the candidate and create the edge with create_edges.",
            )

        definition = self._graph_ops._edge_type_registry.definition_for(staging.edge_type)
        if definition is None:
            raise UndeclaredEdgeTypeError(staging.edge_type)
        policy = definition.resolution_policy
        if policy != ResolutionPolicy.TBD and not definition.writable:
            raise RetiredEdgeTypeError(staging.edge_type)
        source_anchor, target_anchor = endpoint_anchors(
            policy, staging.source_id, staging.target_id
        )
        request = LinkRequest(
            source_id=staging.source_id,
            target_id=staging.target_id,
            edge_type=staging.edge_type,
            notes=f"Confirmed from staging edge {edge_id}",
            rationale=staging.inference_evidence,
            source_valid_from_version=source_anchor,
            target_valid_from_version=target_anchor,
        )
        with asserted_agent(agent):
            stored, _created = await self._graph_ops._create_edge(request)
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
