"""Staging edge endpoints: list, update, and the deprecated confirm and dismiss.

GET /sage_vaults/{vault_id}/staging-edges -- list Tier 2 staging edges (BE-010)
POST /sage_vaults/{vault_id}/staging-edges/{edge_id} -- confirm or dismiss by ``action``
POST /sage_vaults/{vault_id}/staging-edges/{edge_id}/confirm -- promote to production (BE-011);
    deprecated in favour of the update operation
POST /sage_vaults/{vault_id}/staging-edges/{edge_id}/dismiss -- delete (BE-012); deprecated
    in favour of the update operation
"""

from fastapi import APIRouter, Body, Depends

from sage.api.dependencies import get_staging_edges_service, get_vault_id
from sage.api.response_docs import boundary_400, invalid_parameter_422, vault_unavailable_503
from sage.api.wire_route import WireRoute
from sage.models.schemas import (
    EdgeIdStr,
    ErrorResponse,
    StagingEdgeConfirmRequest,
    StagingEdgeConfirmResponse,
    StagingEdgeDismissResponse,
    StagingEdgeListResponse,
    StagingEdgeUpdateRequest,
    VaultIdStr,
)
from sage.services.staging_edges import StagingEdgesService

router = APIRouter(route_class=WireRoute, tags=["staging_edges"])


@router.get(
    "/staging-edges",
    response_model=StagingEdgeListResponse,
    responses={
        400: boundary_400(path=("invalid_vault_id",), request=("unknown_parameter",)),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def list_staging_edges(
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: StagingEdgesService = Depends(get_staging_edges_service),
) -> StagingEdgeListResponse:
    """Return all Tier 2 suggested edges awaiting review."""
    return await service.list_staging_edges()


_STAGING_EDGE_NOT_FOUND_404 = {
    "model": ErrorResponse,
    "description": (
        "`staging_edge_not_found`: the id is unknown (already confirmed, already "
        "dismissed, or never existed).\n\n"
        "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
        "lists the registered vaults."
    ),
}


_STAGING_CONFIRM_400 = (
    "`tbd_policy_edge`: the candidate's edge type has a TBD policy.\n\n"
    "`undeclared_edge_type`: the vault does not define the candidate's edge type.\n\n"
    "`self_referential_edge`: the candidate has the same source and target document."
)
_STAGING_CONFIRM_409 = {
    "model": ErrorResponse,
    "description": (
        "`retired_edge_type`: the vault has disabled writes of the candidate's type. "
        "The candidate remains available for dismissal."
    ),
}
_STAGING_CONFIRM_422 = (
    "A staged `supersedes`, `merged_from` or `retracts` candidate cannot be confirmed."
)


@router.post(
    "/staging-edges/{edge_id}",
    response_model=StagingEdgeConfirmResponse | StagingEdgeDismissResponse,
    responses={
        400: boundary_400(
            path=("invalid_edge_id", "invalid_vault_id"),
            request=("unknown_parameter",),
            extra=(
                "`invalid_action`: the action is neither confirm nor dismiss; "
                "`detail.known_actions` names the accepted actions.\n\n"
                f"{_STAGING_CONFIRM_400}"
            ),
        ),
        404: _STAGING_EDGE_NOT_FOUND_404,
        409: _STAGING_CONFIRM_409,
        422: invalid_parameter_422(_STAGING_CONFIRM_422),
        503: vault_unavailable_503(),
    },
)
async def update_staging_edge(
    edge_id: EdgeIdStr,
    body: StagingEdgeUpdateRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: StagingEdgesService = Depends(get_staging_edges_service),
) -> StagingEdgeConfirmResponse | StagingEdgeDismissResponse:
    """Confirm or dismiss a staging edge."""
    return await service.update_staging_edge(edge_id, body.action, agent=body.agent)


@router.post(
    "/staging-edges/{edge_id}/confirm",
    deprecated=True,
    response_model=StagingEdgeConfirmResponse,
    responses={
        400: boundary_400(
            path=("invalid_edge_id", "invalid_vault_id"),
            request=("unknown_parameter",),
            extra=_STAGING_CONFIRM_400,
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`staging_edge_not_found`: the id is unknown (already confirmed, already "
                "dismissed, or never existed).\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        409: _STAGING_CONFIRM_409,
        422: invalid_parameter_422(_STAGING_CONFIRM_422),
        503: vault_unavailable_503(),
    },
)
async def confirm_staging_edge(
    edge_id: EdgeIdStr,
    body: StagingEdgeConfirmRequest = Body(default_factory=StagingEdgeConfirmRequest),
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: StagingEdgesService = Depends(get_staging_edges_service),
) -> StagingEdgeConfirmResponse:
    """Confirm an eligible staging edge by writing or reusing its production edge.

    The body is optional; a confirm that sends none records the agent the
    request's User-Agent names.
    """
    return await service.confirm_staging_edge(edge_id, agent=body.agent)


@router.post(
    "/staging-edges/{edge_id}/dismiss",
    deprecated=True,
    response_model=StagingEdgeDismissResponse,
    responses={
        400: boundary_400(
            path=("invalid_edge_id", "invalid_vault_id"), request=("unknown_parameter",)
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`staging_edge_not_found`: the id is unknown (already confirmed, already "
                "dismissed, or never existed).\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def dismiss_staging_edge(
    edge_id: EdgeIdStr,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: StagingEdgesService = Depends(get_staging_edges_service),
) -> StagingEdgeDismissResponse:
    """Dismiss a staging edge: delete it without creating a production edge."""
    return await service.dismiss_staging_edge(edge_id)
