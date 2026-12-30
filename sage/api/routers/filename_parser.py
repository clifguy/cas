"""POST /sage_vaults/{vault_id}/parse-filename -- side-effect-free
filename parser endpoint (CAS-ADR-021).

Wraps the vault's FilenameParser through IngestionService.parse_filename
to return parsed metadata without creating a document or mutating vault
state. Intended for callers that want filename-based suggestions to
populate a UI before submitting an ingest with caller-authoritative
metadata.
"""

from fastapi import APIRouter, Depends

from sage.api.dependencies import get_ingestion_service, get_vault_id
from sage.api.response_docs import boundary_400, invalid_parameter_422, vault_unavailable_503
from sage.api.wire_route import WireRoute
from sage.models.schemas import (
    ErrorResponse,
    ParseFilenameRequest,
    ParseFilenameResponse,
    VaultIdStr,
)
from sage.services.ingestion import IngestionService

router = APIRouter(route_class=WireRoute, tags=["Utilities"])


@router.post(
    "/parse-filename",
    response_model=ParseFilenameResponse,
    responses={
        400: boundary_400(
            path=("invalid_vault_id",),
            request=("unknown_parameter",),
            extra="`adapter_not_found`: no source adapter is registered for `source_type`.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(),
    },
)
async def parse_filename(
    request: ParseFilenameRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    ingestion_service: IngestionService = Depends(get_ingestion_service),
) -> ParseFilenameResponse:
    return ingestion_service.parse_filename(request.filename, request.source_type)
