"""Graph operations (CAS-ADR-029 v4 plural-noun convention):
- POST /sage_vaults/{vault_id}/edges -- create_edges (a list of items).
- DELETE /sage_vaults/{vault_id}/edges/{edge_id} -- delete one edge.
- GET /sage_vaults/{vault_id}/preconditions/{document_id} -- check_preconditions.
- POST /sage_vaults/{vault_id}/traverse -- traverse.
- POST /sage_vaults/{vault_id}/chain -- chain.
"""

from fastapi import APIRouter, Depends

from sage.api.dependencies import get_graph_ops_service, get_vault_id
from sage.api.response_docs import boundary_400, invalid_parameter_422, vault_unavailable_503
from sage.api.wire_route import WireRoute
from sage.models.schemas import (
    BulkLinkRequest,
    BulkLinkResponse,
    ChainRequest,
    ChainResponse,
    DocumentIdStr,
    EdgeIdStr,
    ErrorResponse,
    PreconditionResult,
    TraverseRequest,
    TraverseResponse,
    UnlinkResponse,
    VaultIdStr,
)
from sage.services.graph_ops import GraphOpsService

router = APIRouter(route_class=WireRoute, tags=["Graph Operations"])


@router.post(
    "/edges",
    response_model=BulkLinkResponse,
    status_code=200,
    responses={
        400: boundary_400(
            path=("invalid_vault_id",),
            request=(
                "invalid_document_id",
                "invalid_edge_id",
                "invalid_sha256",
                "unknown_parameter",
                "undeclared_key",
            ),
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; "
                "`detail.available_vaults` lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(),
    },
)
async def create_edges(
    request: BulkLinkRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: GraphOpsService = Depends(get_graph_ops_service),
) -> BulkLinkResponse:
    return await service.create_edges(request)


@router.delete(
    "/edges/{edge_id}",
    response_model=UnlinkResponse,
    responses={
        400: boundary_400(
            path=("invalid_edge_id", "invalid_vault_id"), request=("unknown_parameter",)
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`edge_not_found`: no production edge with that id.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(),
    },
)
async def unlink(
    edge_id: EdgeIdStr,
    dry_run: bool = False,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: GraphOpsService = Depends(get_graph_ops_service),
) -> UnlinkResponse:
    # Dry_run is a query parameter (DELETE endpoints have no
    # body; the schema-side convention used for other tools doesn't
    # apply). When true, the edge-existence check still runs and
    # raises edge_not_found, but no delete is performed.
    return await service.unlink(edge_id, dry_run=dry_run)


@router.get(
    "/preconditions/{document_id}",
    response_model=PreconditionResult,
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"), request=("unknown_parameter",)
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`document_not_found`: no document with that id.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def check_preconditions(
    document_id: DocumentIdStr,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: GraphOpsService = Depends(get_graph_ops_service),
) -> PreconditionResult:
    return await service.check_preconditions(document_id)


@router.post(
    "/traverse",
    response_model=TraverseResponse,
    responses={
        400: boundary_400(
            path=("invalid_vault_id",),
            request=("invalid_document_id", "unknown_parameter"),
            extra=(
                "`undeclared_edge_type`: the vault does not define the requested edge type.\n\n"
                "`tbd_policy_edge`: the requested edge type has a reserved policy."
            ),
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "Starting document not found.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(),
    },
)
async def traverse(
    request: TraverseRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: GraphOpsService = Depends(get_graph_ops_service),
) -> TraverseResponse:
    return await service.traverse(request)


@router.post(
    "/chain",
    response_model=ChainResponse,
    responses={
        400: boundary_400(
            path=("invalid_vault_id",),
            request=("invalid_document_id", "unknown_parameter"),
            extra="`undeclared_edge_type`: the vault does not define the requested edge type.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`document_not_found`: no document with that id.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(),
    },
)
async def chain(
    request: ChainRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: GraphOpsService = Depends(get_graph_ops_service),
) -> ChainResponse:
    return await service.chain(request)
