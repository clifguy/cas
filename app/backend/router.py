"""CAS Application backend router (BE-017 through BE-035).

POST /app/scan -- directory scan with filename parsing
POST /app/ingest -- batch ingest with edge inference and SSE streaming

Service resolution flows through the FastAPI ``Depends`` factories in
``app.backend.dependencies``, so each handler reduces to a
single-statement dispatch matching the SAGE F1 canonical shape.

Every operation here refuses a request name it does not declare, as the Core
API operations do (CAS-ADR-037, CAS-ADR-052). The refusal is attached to this
router rather than where an application includes it, because both the
co-located application and the standalone backend-for-frontend include it. The
sign-in routes are a separate router and do not carry it: an identity
provider's callback returns query parameters no operation declares.

Each route names its published operation id, which the refusal reports as the
operation it refused: the standalone backend-for-frontend serves no document
the specification's ids are overlaid on, so without it the refusal would name
a framework-generated one there.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.backend.dependencies import (
    get_ingest_streaming_service,
    get_scan_service,
    refuse_undeclared_entry_keys,
)
from app.backend.ingest_streaming_service import IngestStreamingService
from app.backend.models import (
    ErrorResponse,
    IngestRequest,
    ScanRequest,
    ScanResponse,
)
from app.backend.scan_service import ScanService
from sage.api.dependencies import refuse_undeclared_parameters
from sage.api.response_docs import boundary_400, invalid_parameter_422, vault_unavailable_503
from sage.api.wire_route import WireRoute

router = APIRouter(
    route_class=WireRoute,
    prefix="/app",
    tags=["app"],
    dependencies=[Depends(refuse_undeclared_parameters)],
)


@router.post(
    "/scan",
    operation_id="list_directory",
    response_model=ScanResponse,
    responses={
        400: boundary_400(
            request=("invalid_vault_id", "unknown_parameter"),
            extra="`invalid_directory`: `directory` does not exist or is not readable.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; "
                "`detail.available_vaults` lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        501: {
            "model": ErrorResponse,
            "description": (
                "`caller_filesystem_unavailable`: the caller and the server share no "
                "filesystem, as in a hosted deployment, so nothing was read. "
                "`detail.remedy` names the upload to use instead."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def scan_endpoint(
    body: ScanRequest,
    service: ScanService = Depends(get_scan_service),
) -> ScanResponse:
    """Scan a directory and return files with status and parsed metadata."""
    return await service.scan(body)


@router.post(
    "/ingest",
    operation_id="bulk_ingest_document",
    dependencies=[Depends(refuse_undeclared_entry_keys)],
    responses={
        400: boundary_400(
            request=(
                "invalid_vault_id",
                "invalid_document_date",
                "invalid_sha256",
                "unknown_parameter",
                "undeclared_key",
            ),
            extra=(
                "`empty_file_list`: `files` was empty. Choose at least one file or skip the call."
            ),
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; "
                "`detail.available_vaults` lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(
            extra=(
                "`invalid_parameter`: an entry of `files` supplies both "
                "`codes` and `tags` in its `parsed_metadata`, which set the "
                "same field. `detail.parameter` locates the entry as "
                "`files.<n>.parsed_metadata.tags` and `detail.value` carries "
                "its value. No file is ingested. An undeclared key in an "
                "entry is refused as `undeclared_key` (400) instead."
            ),
        ),
        501: {
            "model": ErrorResponse,
            "description": (
                "`caller_filesystem_unavailable`: the caller and the server share no "
                "filesystem, as in a hosted deployment. The refusal comes before the "
                "stream opens, and nothing was read or ingested. "
                "`detail.remedy` names the upload to use instead."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def ingest_endpoint(
    body: IngestRequest,
    service: IngestStreamingService = Depends(get_ingest_streaming_service),
) -> StreamingResponse:
    """Batch ingest with two-phase edge inference, streamed via SSE."""
    return service.stream(body)
