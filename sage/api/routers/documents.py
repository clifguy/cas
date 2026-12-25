"""GET /sage_vaults/{vault_id}/documents/{document_id} -- get_document (BH-022).

Supports the agentic read-modify-reingest round-trip via two
mutually-exclusive content-delivery modes:
- `include_content=true` returns base64 bytes inline (BH-116 through BH-119).
- `write_to_path=<path>` writes bytes to disk and returns metadata
  (BH-125 through BH-128). Preferred for files that would otherwise
  exceed MCP tool-result size ceilings.
"""

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import StreamingResponse

from sage.api._disposition import SourceResponse
from sage.api.dependencies import (
    get_documents_service,
    get_ingestion_service,
    get_vault_id,
)
from sage.api.response_docs import boundary_400, invalid_parameter_422
from sage.api.wire_route import WireRoute
from sage.models.schemas import (
    DocumentDownloadUrlResponse,
    DocumentIdStr,
    DocumentWithContent,
    DownloadRecipe,
    ErrorResponse,
    OpenDocumentResponse,
    ReabstractStartedResponse,
    RecomputePipelineStartedResponse,
    ReprocessingRequest,
    VaultIdStr,
)
from sage.services.documents import DocumentsService
from sage.services.ingestion import IngestionService

router = APIRouter(route_class=WireRoute, tags=["Document Metadata"])


@router.post(
    "/documents/{document_id}/open",
    response_model=OpenDocumentResponse,
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"),
            request=("unknown_parameter",),
            extra=(
                "`open_extension_not_allowed`: the source file's extension is not "
                "one a non-media source adapter reads, so the file is not handed to "
                "the host OS opener."
            ),
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "Document or backing source file not found.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        501: {
            "model": ErrorResponse,
            "description": (
                "`local_open_only`: the host OS opener is a local-profile "
                "affordance and is gated off under the cloud profile, where "
                "SAGE runs headless."
            ),
        },
    },
)
async def open_document(
    document_id: DocumentIdStr,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: DocumentsService = Depends(get_documents_service),
) -> OpenDocumentResponse:
    return await service.open_document_locally(document_id)


@router.post(
    "/documents/{document_id}/reabstract",
    operation_id="recompute_abstract",
    response_model=ReabstractStartedResponse,
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"), request=("unknown_parameter",)
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`document_not_found` / `no_projection`: the document or its stored "
                "projection chunks could not be resolved.\n\n"
                "`vault_not_found`: no vault registered with that id; "
                "`detail.available_vaults` lists the registered vaults."
            ),
        },
        409: {
            "model": ErrorResponse,
            "description": (
                "`reabstract_document_already_in_flight`: the document is already "
                "being processed, by an ingest, a recompute or another "
                "re-abstraction. Detail carries `document_id` and that work's "
                "ISO 8601 `start_time`.\n\n"
                "`processing_allowance_unavailable`: the document's abstract "
                "allowance is spent, or was opened for another adapter version, "
                "configuration or limit. The document is unchanged. A "
                "`reprocessing_decision` not already given for it "
                "continues. Detail carries `document_id`, `allowance` and "
                "`reason` (`spent` or `changed`).\n\n"
                "`reabstract_requires_recompute`: the document's indexing did "
                "not finish, or it has no usable stored evidence to abstract "
                "from. Call `recompute_pipeline` on it instead. Detail carries "
                "`document_id` and `reason` (`indexing_unfinished` or "
                "`evidence_unavailable`).\n\n"
                "`vault_migration_in_flight`: `migrate_vault` is running on this "
                "vault. Detail carries `vault_id` and the migration's ISO 8601 "
                "`start_time`; retry once it has returned."
            ),
        },
        422: invalid_parameter_422(),
    },
)
async def recompute_abstract(
    document_id: DocumentIdStr,
    body: ReprocessingRequest = Body(default_factory=ReprocessingRequest),
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: IngestionService = Depends(get_ingestion_service),
) -> ReabstractStartedResponse:
    """Regenerate the semantic abstract for a single document (fire-and-forget).

    Calls the shared per-document re-abstraction service path so this route and
    the equivalent MCP tool dispatch identical work against one queue and one
    single-flight claim. Returns as soon as the background job is enqueued; the
    caller waits on ``GET /documents/{document_id}`` for the transition out of
    ``abstraction_in_progress``, as a single bounded wait rather than one status
    read per unit of caller work. A call made while the document is being
    processed, by an ingest or by another such call, returns 409. Regenerates
    regardless of the document's current terminal ``pipeline_status`` as long as its
    projection chunks are still stored, its indexing finished, and its abstract
    allowance covers the work or a new reprocessing decision opens another;
    otherwise the call is refused with a 409 and the document is unchanged.
    """
    result = await service.reabstract(document_id, reprocessing_decision=body.reprocessing_decision)
    return ReabstractStartedResponse(**result)


@router.post(
    "/documents/{document_id}/recompute-pipeline",
    operation_id="recompute_pipeline",
    response_model=RecomputePipelineStartedResponse,
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"),
            request=("unknown_parameter",),
            extra="`adapter_not_found`: no source adapter is registered for the "
            "document's `source_type`.\n\n"
            "`adapter_config_invalid`: the source adapter refused a value it "
            "cannot use in the vault's `adapter_defaults` merged with the request "
            "config the document's ingest recorded. The detail names the source "
            "type, the key and the value.\n\n"
            "`source_unreadable`: the source adapter could not read the "
            "document's retained source. The detail names the source type and "
            "the document's `source_path`.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`document_not_found`: the document could not be resolved.\n\n"
                "`vault_not_found`: no vault registered with that id; "
                "`detail.available_vaults` lists the registered vaults.\n\n"
                "`source_file_not_found`: the document's `source_path` no longer "
                "resolves to a readable file."
            ),
        },
        409: {
            "model": ErrorResponse,
            "description": (
                "`recompute_pipeline_already_in_flight`: the document is already "
                "being processed, by an ingest, another recompute or a "
                "re-abstraction. Detail carries `document_id` and that work's "
                "ISO 8601 `start_time`. The same code answers a call that other "
                "work overtook: processing of the document, or a title or tag "
                "edit, accepted after this call read it. Nothing was changed, and "
                "`start_time` is then this call's own start. Call again if the "
                "recompute is still wanted; the answer is for the document as it "
                "then is.\n\n"
                "`processing_allowance_unavailable`: the adapter version or the "
                "effective configuration is not the one the document's embedding or "
                "abstract allowance was opened for; a `reprocessing_decision` not "
                "already given for it continues. Or the retained bytes are not "
                "those ingested (`source_changed`), which no decision covers. The "
                "document is unchanged. Detail carries `document_id`, `allowance` "
                "and `reason`.\n\n"
                "`vault_migration_in_flight`: `migrate_vault` is running on this "
                "vault. Detail carries `vault_id` and the migration's ISO 8601 "
                "`start_time`; retry once it has returned."
            ),
        },
        422: invalid_parameter_422(),
        502: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_refused`: the vault-source store declined to "
                "serve the retained source this re-projection reads back. Resolve "
                "it at the store before retrying; `detail.store_status` carries the "
                "status it declined with."
            ),
        },
        503: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_unavailable`: the vault-source store declined to "
                "serve that read just now -- throttling, or a transient backend "
                "signal. The same request may succeed on a later attempt."
            ),
        },
    },
)
async def recompute_pipeline(
    document_id: DocumentIdStr,
    body: ReprocessingRequest = Body(default_factory=ReprocessingRequest),
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: IngestionService = Depends(get_ingestion_service),
) -> RecomputePipelineStartedResponse:
    """Re-run the full ingestion pipeline against a document (fire-and-forget).

    Calls the same service entry point as the equivalent MCP tool: projection
    re-runs within the request, so a source or adapter failure is refused
    here, and indexing and abstraction finish in a background job. The caller
    waits on ``GET /documents/{document_id}`` for a terminal
    ``pipeline_status``, as a single bounded wait rather than one status read
    per unit of caller work. A call made while the document is being processed,
    by an ingest or by another such call, returns 409.
    """
    result = await service.recompute_pipeline(
        document_id, reprocessing_decision=body.reprocessing_decision
    )
    return RecomputePipelineStartedResponse(**result)


@router.get(
    "/documents/{document_id}/download-url",
    response_model=DocumentDownloadUrlResponse,
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"), request=("unknown_parameter",)
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "Document not found.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        501: {
            "model": ErrorResponse,
            "description": (
                "`download_url_unavailable`: the active vault-source binding "
                "cannot issue a download URL (the filesystem binding has no "
                "equivalent to the document-store binding's pre-authenticated "
                "URL)."
            ),
        },
        502: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_refused`: the vault-source store declined the "
                "operation on its merits -- quota, a permission it withdrew, a reply "
                "that could not be used. Resolve it at the store before retrying; "
                "`detail.store_status` carries the status it declined with."
            ),
        },
        503: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_unavailable`: the vault-source store declined to "
                "serve the operation just now -- throttling, or a transient backend "
                "signal. The same request may succeed on a later attempt."
            ),
        },
    },
)
async def get_document_download_url(
    document_id: DocumentIdStr,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: DocumentsService = Depends(get_documents_service),
) -> DocumentDownloadUrlResponse:
    return await service.get_document_download_url(document_id)


@router.get(
    "/documents/{document_id}/content",
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"), request=("unknown_parameter",)
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "Document not found. Also returned with `content_file_missing` when the "
                "retained source file is absent from the vault-source store.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        502: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_refused`: the vault-source store declined the "
                "operation on its merits -- quota, a permission it withdrew, a reply "
                "that could not be used. Resolve it at the store before retrying; "
                "`detail.store_status` carries the status it declined with."
            ),
        },
        503: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_unavailable`: the vault-source store declined to "
                "serve the operation just now -- throttling, or a transient backend "
                "signal. The same request may succeed on a later attempt."
            ),
        },
    },
)
async def get_document_content(
    document_id: DocumentIdStr,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: DocumentsService = Depends(get_documents_service),
) -> StreamingResponse:
    """Stream a document's retained source bytes as a raw download.

    The binding-agnostic browser-delivery path (CAS-ADR-043): bytes come
    chunked from the vault-source store's streaming read, so no hop holds the
    whole file and the inline-content size ceiling does not apply.
    Binary-container sources are served raw with their correct media type --
    the CAS-ADR-039 refusal guards text-scanning of container bytes inlined
    into JSON, and this raw byte channel is the sanctioned alternative. The
    source is opened before the response starts, and ``Content-Length`` is the
    size of the content opened, so a source that is absent or refused arrives as
    a structured JSON envelope; a vault-source store refusal raised once the
    bytes are already flowing ends the body short of the promised
    Content-Length instead. The bytes are delivered as an attachment
    that a browser may neither sniff nor render as a page of this origin.
    They are the retained copy and match ``stored_content_hash`` (if null,
    ``source_content_hash``), which differs from ``source_content_hash`` (the
    bytes ingested) where the source binding rewrites the copy at rest; a copy
    kept verbatim, as text formats are, carries equal hashes.
    """
    delivery = await service.get_document_content(document_id)
    return SourceResponse(
        delivery.source, filename=delivery.filename, media_type=delivery.media_type
    )


@router.get(
    "/documents/{document_id}",
    response_model=DocumentWithContent | DownloadRecipe,
    responses={
        400: boundary_400(
            path=("invalid_document_id", "invalid_vault_id"),
            request=("unknown_parameter",),
            extra="Both `include_content` and `write_to_path` supplied "
            "(`content_delivery_conflict`). Also returned with `write_path_invalid` "
            "when `write_to_path` is not absolute, its parent is missing or not "
            "writable, or the target cannot be opened for exclusive creation after "
            "validation. An existing target instead returns `write_path_exists` (409); "
            "errors after opening are not translated into `write_path_invalid`. "
            "Also returned with "
            "`binary_content_refused` when `include_content=true` targets a "
            "binary-container source (`.docx`, `.pptx`, `.pdf`, `.xlsx`): the read "
            "path declines to inline raw container bytes and directs the "
            "caller to `read_projection` for the extracted text, or "
            "`write_to_path` for the retained source bytes (CAS-ADR-039).",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "Document not found. Also returned when `include_content=true` or "
                "`write_to_path` is set and the file at `storage_root/source_path` is absent "
                "from the vault.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        409: {
            "model": ErrorResponse,
            "description": (
                "`write_to_path` target already exists. Callers must supply a "
                "fresh path or delete the prior file before retrying."
            ),
        },
        413: {
            "model": ErrorResponse,
            "description": (
                "`include_content=true` requested, but the file exceeds the "
                "configured inline content ceiling (default 100 MB; override "
                "via `SAGE_MAX_INLINE_CONTENT_BYTES`). Does not apply to "
                "`write_to_path` delivery. Use `write_to_path` or a "
                "filesystem-based workflow for files above the ceiling."
            ),
        },
        422: invalid_parameter_422(),
        502: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_refused`: the vault-source store declined the "
                "operation on its merits -- quota, a permission it withdrew, a reply "
                "that could not be used. Resolve it at the store before retrying; "
                "`detail.store_status` carries the status it declined with."
            ),
        },
        503: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_unavailable`: the vault-source store declined to "
                "serve the operation just now -- throttling, or a transient backend "
                "signal. The same request may succeed on a later attempt."
            ),
        },
    },
)
async def get_document(
    document_id: DocumentIdStr,
    include_content: bool = Query(default=False),
    write_to_path: str | None = Query(default=None),
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: DocumentsService = Depends(get_documents_service),
) -> DocumentWithContent | DownloadRecipe:
    return await service.get_document_with_content(document_id, include_content, write_to_path)
