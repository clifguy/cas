"""POST /sage_vaults/{vault_id}/documents -- ingest (BH-018 through BH-026).

Also exposes ``POST /documents:batch``: the hosted-profile bulk-ingest
surface that accepts uploaded file content (no shared filesystem) and
runs the three-phase batch pipeline server-side, streaming SSE progress.
"""

import logging
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as ReceivedFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser, parse_options_header
from starlette.types import Message

from sage.api.dependencies import get_ingestion_service, get_vault_id, get_vault_services
from sage.api.errors import (
    BatchUploadTooLargeError,
    InvalidParameterError,
    SAGEError,
    UndeclaredKeyError,
    codes_and_tags_conflict_error,
    describe_validation_failure,
    translate_validation_error,
    undeclared_entry_key_error,
)
from sage.api.response_docs import boundary_400, invalid_parameter_422, vault_unavailable_503
from sage.api.wire_route import WireRoute
from sage.mcp_init import SAGEServices
from sage.models.schemas import (
    BatchIngestFileMetadata,
    BatchIngestParsedMetadata,
    BatchIngestUploadMetadata,
    ErrorResponse,
    IngestPreview,
    IngestRequest,
    IngestResponse,
    UploadRecipe,
    VaultIdStr,
)
from sage.models.wire import to_wire
from sage.services.batch_ingest_stream import UploadedFile, stream_uploaded_batch_ingest
from sage.services.ingestion import IngestionService
from sage.services.streamed_run import UNCOMPRESSED_HEADERS, close_stream
from sage.services.transfer import max_batch_upload_bytes

logger = logging.getLogger(__name__)


class _ClosingMultiPartParser(MultiPartParser):
    """Closes every file it received that the form it returns does not hold.

    The framework closes the files of a returned form, and its parser closes
    them for two kinds of error. For any other error or a cancellation, and for
    a file whose part never ended, nothing closes them before a garbage
    collection.
    """

    async def parse(self) -> FormData:
        kept: list[object] = []
        try:
            form = await super().parse()
            kept = [item.file for _, item in form.multi_items() if isinstance(item, ReceivedFile)]
            return form
        finally:
            for file in self._files_to_close_on_error:
                if file.closed or any(file is other for other in kept):
                    continue
                try:
                    file.close()
                except Exception:
                    # The others still have to be closed, and the caller is
                    # owed the answer to what went wrong first.
                    logger.warning("A received upload file did not close", exc_info=True)


class _BatchUploadRequest(Request):
    """A request whose multipart form is read by ``_ClosingMultiPartParser``.

    The framework offers no way to choose the parser for one request, so this
    replaces the method that does. Any other content type is left to it.
    """

    async def _get_form(self, **limits: int | float) -> FormData:
        content_type, _ = parse_options_header(self.headers.get("content-type"))
        if self._form is None and content_type == b"multipart/form-data":
            parser = _ClosingMultiPartParser(self.headers, self.stream(), **limits)
            try:
                self._form = await parser.parse()
            except MultiPartException as exc:
                raise HTTPException(status_code=400, detail=exc.message) from exc
        return await super()._get_form(**limits)


class _IngestionWireRoute(WireRoute):
    """Refuses a batch upload whose request body is over the ceiling.

    The framework reads the whole form before it resolves a dependency or calls
    the endpoint, so neither can refuse a declared length unread, and neither can
    stop a body that declared none.
    """

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()
        if self.name != "bulk_ingest_document_upload":
            return handle

        async def bounded(request: Request) -> Response:
            ceiling = max_batch_upload_bytes()
            declared = request.headers.get("content-length", "")
            if declared.isdecimal() and int(declared) > ceiling:
                raise BatchUploadTooLargeError(ceiling)
            received = 0

            async def counted() -> Message:
                nonlocal received
                message = await request.receive()
                # An error of the parser's own kind is answered as a malformed body.
                if message["type"] == "http.disconnect":
                    raise MultiPartException("The upload was interrupted.")
                received += len(message.get("body", b""))
                if received > ceiling:
                    raise MultiPartException("The upload is over the ceiling.")
                return message

            try:
                return await handle(_BatchUploadRequest(request.scope, counted))
            except HTTPException:
                # The framework reports any failure while it reads a form as a
                # malformed body.
                if received > ceiling:
                    raise BatchUploadTooLargeError(ceiling) from None
                raise

        return bounded


router = APIRouter(route_class=_IngestionWireRoute, tags=["Ingestion"])

# The framework keeps each uploaded file in memory until it passes this size, so
# at its default of 1 MiB a batch of many small files is held whole. The parser
# offers no setting for one route; the batch upload is the only one that takes
# files.
MultiPartParser.spool_max_size = 64 * 1024


def _undeclared_file_entry_key(exc: ValidationError) -> UndeclaredKeyError | None:
    """Return the refusal for an undeclared key in a batch file entry, if any.

    Only a key under ``files.<n>`` or ``files.<n>.parsed_metadata`` qualifies;
    every other defect in the envelope stays ``invalid_batch_metadata``. Which
    object is reported, and which of its keys, is ``undeclared_entry_key_error``'s.
    The accepted sets are the two models' own, so an entry here is refused
    against what an upload declares -- no ``file_path``, because the bytes
    arrive as file parts.
    """
    candidates = []
    for err in exc.errors():
        loc = tuple(err.get("loc") or ())
        if err.get("type") != "extra_forbidden" or len(loc) < 3 or loc[0] != "files":
            continue
        if not isinstance(loc[1], int):
            continue
        if len(loc) == 3:
            candidates.append((loc[1], 0, str(loc[2]), err.get("input")))
        elif len(loc) == 4 and loc[2] == "parsed_metadata":
            candidates.append((loc[1], 1, str(loc[3]), err.get("input")))
    return undeclared_entry_key_error(
        candidates,
        recognized_by_depth={
            0: BatchIngestFileMetadata.model_fields,
            1: BatchIngestParsedMetadata.model_fields,
        },
    )


def _codes_and_tags_conflict(
    envelope: BatchIngestUploadMetadata,
) -> InvalidParameterError | None:
    """Return the refusal for an entry supplying both codes and tags, if any.

    Runs once the envelope has validated, so every entry's names and types are
    settled before this is asked. Which entry is reported, and where, is
    ``codes_and_tags_conflict_error``'s -- the rule the MCP bulk ingest tool
    reports through too.
    """
    return codes_and_tags_conflict_error(
        (index, meta.parsed_metadata.tags)
        for index, meta in enumerate(envelope.files)
        if meta.parsed_metadata is not None
        and meta.parsed_metadata.codes
        and meta.parsed_metadata.tags
    )


@router.post(
    "/documents",
    response_model=IngestResponse,
    # 201 is the default status, so ``response_model`` attaches to it and the
    # 200 below declares its own union. Without the explicit status the route
    # defaulted to 200, the 200 entry merged into that default and contributed
    # only a description, and the served contract said every outcome was an
    # ``IngestResponse`` with no 201 declared at all -- while the handler
    # returned 201 on a create and 200 on both a force-reuse and a preview.
    status_code=201,
    responses={
        200: {
            "model": IngestPreview | IngestResponse | UploadRecipe,
            "description": (
                "Returned in three cases, distinguished by the body. With "
                "`dry_run` true, an `IngestPreview` reporting what a real run "
                "would do, having persisted nothing. For an absolute `source` "
                "on a machine the server cannot reach, an `UploadRecipe` "
                "(`status: upload_required`): deliver the file to the recipe's "
                "URL with its token, then repeat the call with "
                "`transfer_token`. Otherwise an `IngestResponse` for a `force` "
                "re-ingest that reused an existing record rather than creating "
                "one."
            ),
        },
        400: boundary_400(
            path=("invalid_vault_id",),
            request=(
                "invalid_document_id",
                "invalid_sha256",
                "invalid_document_date",
                "unknown_parameter",
                "undeclared_key",
            ),
            extra="`misplaced_top_level_field`: `metadata` carries a name this "
            "operation declares as an argument of its own. `detail.fields` names "
            "them and `detail.recognized` lists every argument that belongs at "
            "the top level.\n\n"
            "`adapter_not_found`: no source adapter is registered for "
            "`source_type`.\n\n"
            "`adapter_config_invalid`: the source adapter refused a value it "
            "cannot use in its config, the vault's `adapter_defaults` merged "
            "with the request's `config`. The detail names the source type, "
            "the key and the value.\n\n"
            "`source_type_unresolved`: `source_type` was omitted and no "
            "registered adapter claims the source's extension. The detail "
            "carries `extension` (null when the source has none), "
            "`registered_source_types`, and `registered_extensions`, which maps "
            "each registered source type to the extensions it is inferred "
            "from.\n\n"
            "`source_unreadable`: the source adapter could not read the source "
            "-- malformed, truncated, encrypted, or not in the format its source "
            "type names. The detail names the source type and the source as the "
            "caller sent it.\n\n"
            "`ambiguous_ingest_source`: both `source` and `transfer_token` "
            "were supplied.\n\n"
            "`missing_ingest_source`: neither `source` nor `transfer_token` "
            "was supplied.\n\n"
            "`vault_source_path_refused`: the vault-source store refused "
            "the destination it would have retained the source at.\n\n"
            "`expected_head_version_requires_predecessor`: "
            "`expected_head_version` was supplied without "
            "`predecessor_id`. The token is bound to the chain head "
            "identified by the predecessor (CAS-ADR-038 Primitive C).\n\n"
            "`invalid_doc_type`: `metadata.doc_type` is empty or names a value "
            "the vault does not declare. Detail carries `doc_type` and "
            "`valid_types`, the whole vocabulary. Scoped to the "
            "caller-named value: omitting the field, inheriting a "
            "predecessor's value, and a filename-inferred value are all "
            "admitted.\n\n"
            "`tier3_schema_violation`: `tier3_metadata` is set but the "
            "resolved doc_type declares no `metadata_schema`, or the "
            "payload failed validation. Detail carries `doc_type`, "
            "`path`, `message`, `instance`, and `requirements` -- the "
            "doc_type's declared and required field names, unique keys "
            "and permitted source types. A `force: true` re-ingest that "
            "changes the document's doc_type and supplies no "
            "`tier3_metadata` is refused the same way when the stored typed "
            "metadata, with any field the filename supplies, does not fit "
            "the new type. A dry run judges the stored metadata alone, so it "
            "can refuse a change the real run accepts.\n\n"
            "`relocated_from_provenance_mismatch`: `relocated_from` names "
            "a source content hash this vault will not record for the "
            "source. The pointer names the bytes that travelled between "
            "the two vaults, and each half checks it against digests it "
            "already records (CAS-ADR-050); this half accounts for the "
            "digest of the bytes the call delivered, or of the record "
            "they are inherited from where a resident source is "
            "re-projected. Detail carries `field`, "
            "`pointer_content_hash` and `document_content_hash`. Checked "
            "before the source is retained, so a refused relocation "
            "leaves no copy behind.\n\n"
            "`relocation_source_undelivered`: `relocated_from` was "
            "supplied for a source already resident in the vault's store "
            "that belongs to no document here, so nothing was hashed on "
            "this call and no prior record's provenance can be inherited. "
            "There is no recorded digest to check the pointer against; "
            "deliver the document's source bytes instead. A resident "
            "source that does carry a record is checked against that "
            "record's digest rather than refused.\n\n"
            "`source_digest_mismatch`: `sha256` was supplied and the source "
            "this call ingests has a different digest -- the bytes it "
            "delivered, or the record they are inherited from where a "
            "resident source is re-projected. Detail carries `source`, "
            "`declared_sha256` and `delivered_sha256`, which is null for a "
            "resident source no document here records, since there is no "
            "digest to hold the declaration to. Checked before the source is "
            "retained, so a refused call leaves no copy behind, and a "
            "redeemed `transfer_token` stays redeemable. Also returned when "
            "the source file changed while it was being ingested: "
            "`declared_sha256` is then the digest it had at first, and nothing "
            "was ingested. Repeat the call once the file is no longer being "
            "written.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`source_file_not_found`: `source` does not resolve to a readable file on disk.\n\n"
                "`document_not_found`: `predecessor_id` names no document in the vault, and "
                "nothing is created. It can also mean that the document went missing while the "
                "call ran: the one a `force: true` re-ingest had selected to reuse, and none is "
                "created in its place, or a new one removed just after it was stored.\n\n"
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        409: {
            "model": ErrorResponse,
            "description": (
                "`transfer_not_staged`: `transfer_token` names a transfer whose "
                "bytes have not been delivered to the upload endpoint yet.\n\n"
                "`duplicate_content`: a document already carries this content "
                "hash, as the bytes delivered at its ingest "
                "(`source_content_hash`) or as its retained copy "
                "(`stored_content_hash`); detail's `matched_hash_field` says "
                "which. A file downloaded from a vault whose source binding "
                "rewrites its copy at rest therefore refuses as its "
                "document's duplicate. The key is the hash alone, so "
                "identical bytes at a path the vault has never seen refuse "
                "too. Where several documents carry it, the refusal names a "
                "version a supersession has not retired, then one that was "
                "delivered as these bytes over one keeping them as its copy, "
                "lowest document id among equals, so re-running the same "
                "call names the same document. "
                "Use `force: true` to bypass detection and re-run the "
                "pipeline on a document delivered these bytes; a retained "
                "copy is refused as `force_reingest_retained_copy`.\n\n"
                "`force_reingest_path_mismatch`: `force: true` and the "
                "content-hash match resolves to a document stored at a "
                "different `source_path` than `source`, without a "
                "`document_id` confirming the target. Force-reingest keys the "
                "record to reuse by content hash alone, so a byte-identical "
                "file at a different path can collide with an unrelated "
                "document; pass `document_id` to confirm the intended record. "
                "Detail carries `existing_document_id`, `existing_source_path`, "
                "`new_source_path`, and `source_content_hash`.\n\n"
                "`source_path_shared`: documents made from other bytes name the stored "
                "file this document would record. Another write took the name first, "
                "`source` is that stored file itself, or a forced re-ingest named no "
                "`document_id`. Nothing is recorded; ingest again from your own copy of "
                "the file, with `document_id` on a forced re-ingest, and it is stored "
                "under a name of its own. Detail carries `source_path` and "
                "`other_document_ids`.\n\n"
                "`force_reingest_pin_mismatch`: `force: true` and "
                "`document_id` names a document that does not carry the "
                "delivered content hash, or no document at all. A pin may "
                "select any document holding these bytes, never a record "
                "holding other bytes, and is refused whether or not another "
                "document holds them; one holding them only as its retained "
                "copy is refused as `force_reingest_retained_copy`. Detail "
                "carries `document_id`, "
                "`pinned_source_content_hash` (null when no document has that "
                "id), `source_content_hash`, and `existing_document_id` (null "
                "when no document holds the hash).\n\n"
                "`force_reingest_retained_copy`: `force: true` and the bytes "
                "resolve only to a retained copy (`stored_content_hash`): the "
                "document `document_id` pins holds them only as its copy, or, "
                "unpinned, no document was delivered them and one keeps them "
                "as its copy, as a file downloaded from a vault whose source "
                "binding rewrites its copy at rest is kept. Reprocessing the "
                "copy under the record's provenance is a scope change; "
                "recompute the document's pipeline instead. "
                "Detail carries `document_id` and `source_content_hash`.\n\n"
                "`force_reingest_source_type_mismatch`: `force: true` and the "
                "document these bytes resolve to was ingested as another source "
                "type. Detail carries `document_id`, `existing_source_type` and "
                "`source_type`.\n\n"
                "`processing_allowance_unavailable`: `force: true` and the "
                "document's embedding or abstract allowance was opened for another "
                "adapter version, vault default configuration or limit, or before its "
                "doc_type's `split_paragraphs` setting changed, judged as the document "
                "is when the call writes it. The document's content and metadata are "
                "unchanged; `recompute_pipeline` with a `reprocessing_decision` "
                "continues. A `config` with another effect, or a new `doc_type` that "
                "splits paragraphs otherwise, opens one fresh "
                "allowance for the call; it is refused only if other work then takes "
                "the document under another configuration. Detail carries "
                "`document_id`, `allowance` and `reason`.\n\n"
                "`lifecycle_state_not_applicable`: `force: true` would change "
                "the existing document's `doc_type` while it holds a lifecycle "
                "state whose `doc_types` excludes the new doc_type; transition "
                "it to a state the new doc_type holds first. Both are read as the call "
                "writes the document.\n\n"
                "`supersede_target_not_active`: `predecessor_id` was set but "
                "the vault's lifecycle transition table does not permit "
                "`supersede` from the predecessor's current state. Detail "
                "carries `current_state` and the `allowed_states` the table "
                "does permit; a table permitting `supersede` from no state "
                "reports an empty `allowed_states` and a `required_state` of "
                "`(none)` rather than naming a state the vault does not "
                "permit. There is no one remedy, because there is no one "
                "table: read `allowed_states`, or the vault's "
                "`lifecycle.transitions` via "
                "`GET /sage_vaults/{vault_id}/config`, for the states this "
                "vault admits. A vault may permit `supersede` from "
                "`completed` or another non-`active` state, in which case the "
                "predecessor needs no walk-back at all. Where one is needed, "
                "move the predecessor to a permitted state directly from "
                "where it stands via "
                "`POST /sage_vaults/{vault_id}/lifecycles` -- `reactivate` "
                "from `completed`, where the table declares it -- rather than "
                "archiving first, which records shipped work as dropped for "
                "the length of the walk.\n\n"
                "`identical_content_supersede`: the new file's content hash "
                "matches the predecessor's; supersede chains require "
                "distinct content per step.\n\n"
                "`reserved_transition`: fresh ingest would land in `relocated`, or "
                "`predecessor_id` was supplied and any `supersede` rule from a document state "
                "lands there, even for another type. This blocks ingest supersession before "
                "retention. Detail names the rule via `from_state`, `attempted_action` and "
                "`to_state` with a `reason`. The predecessor may be in a different state. "
                "Repair the rule via `PATCH /sage_vaults/{vault_id}/config`.\n\n"
                "`supersedes_edge_exists`: forced re-ingest refuses an existing edge "
                "before changing the reused document. The predecessor's lifecycle "
                "is unchanged. If a concurrent change causes a lifecycle refusal "
                "after the update, the message names the reused document and "
                "`recompute_pipeline` to finish its pipeline. `existing_edge_id` "
                "identifies the edge at lookup and is null if absent.\n\n"
                "`supersession_cycle`: forced re-ingest names a predecessor that "
                "already supersedes the reused document, directly or through other "
                "versions. When the refusal follows the update of the reused "
                "document, the message names that document and "
                "`recompute_pipeline`.\n\n"
                "`stale_chain_head`: `expected_head_version` was supplied "
                "and did not match the predecessor's current version at "
                "the check. Forced reuse checks once before the document update. "
                "Detail carries the id and version of the "
                "chain's current head, the version being its `version_token`: the "
                "predecessor itself when only it has "
                "changed, its latest successor when it has been superseded. The "
                "caller can retry against that head without a further read "
                "(CAS-ADR-038 Primitive C).\n\n"
                "`tier3_unique_constraint_violation`: the resolved doc_type "
                "declares a tier3 field `unique`, and another document in the "
                "vault already holds this document's value for it. Checked in "
                "the same transaction as the insert, so the existing document "
                "is never disturbed. Detail carries `doc_type`, `field`, "
                "`colliding_value` and `existing_document_id`.\n\n"
                "`tier3_unique_constraint_inactive`: the resolved doc_type "
                "declares a tier3 field this document sets `unique`, but the "
                "constraint is not enforced: existing chain heads share a "
                "value, or its index build did not complete. Detail carries "
                "`doc_type` and `field`; run `migrate_vault`, first resolving "
                "any collisions it reports.\n\n"
                "`vault_migration_in_flight`: `migrate_vault` is running on this "
                "vault. Detail carries `vault_id` and the migration's ISO 8601 "
                "`start_time`; retry once it has returned."
            ),
        },
        410: {
            "model": ErrorResponse,
            "description": (
                "`transfer_token_invalid`: `transfer_token` names no redeemable "
                "pending transfer -- unknown, expired, already spent, or scoped "
                "to another vault. Re-issue the originating call to mint a "
                "fresh recipe."
            ),
        },
        422: invalid_parameter_422(
            extra=(
                "`invalid_parameter`: `metadata` supplies both `codes` and "
                "`tags`, which set the same field, or a list under any other "
                "key. `detail.parameter` locates it, at `metadata.tags` or at "
                "that key, and `detail.constraint` states the rule. No document "
                "is created."
            ),
        ),
        500: {
            "model": ErrorResponse,
            "description": (
                "`transfer_endpoint_not_configured`: an absolute `source` needs "
                "the caller-local transfer, but this deployment declares no "
                "public transfer endpoint, so no recipe can be minted."
            ),
        },
        502: {
            "model": ErrorResponse,
            "description": (
                "`vault_source_store_refused`: the vault-source store declined the "
                "operation on its merits -- quota, a permission it withdrew, a reply "
                "that opened no usable upload session. Resolve it at the store before "
                "retrying; `detail.store_status` carries the status it declined with."
            ),
        },
        503: vault_unavailable_503(
            "`vault_source_store_unavailable`: the vault-source store declined to "
            "serve the operation just now -- throttling, a transient backend "
            "signal, an upload session it expired. The same request may succeed "
            "on a later attempt. A `force: true` re-ingest also answers this when other "
            "work on the document was accepted before each of its writes: the document's "
            "content and metadata were not changed, and the same call may be retried."
        ),
    },
)
async def ingest(
    request: IngestRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    ingestion_service: IngestionService = Depends(get_ingestion_service),
) -> JSONResponse:
    result = await ingestion_service.ingest_from_request(request)
    if isinstance(result, UploadRecipe):
        # 200: nothing was created; the recipe says how to complete the call.
        return JSONResponse(status_code=200, content=to_wire(result))
    if isinstance(result, IngestPreview):
        # 200 rather than 201: a preview reports on a creation it did not
        # make, so the status that means "created" would be a lie.
        return JSONResponse(status_code=200, content=to_wire(result))
    response = IngestResponse(
        document=result.document,
        pipeline_status=result.document.pipeline_status,
        warnings=result.warnings,
    )
    return JSONResponse(
        status_code=201 if result.is_new else 200,
        content=to_wire(response),
    )


@router.post(
    "/documents:batch",
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": (
                "SSE stream: one ``progress`` event per per-file state "
                "transition (started + completed/failed), then one final "
                "``summary`` event carrying the batch ingest counts. See "
                "sage.models.schemas.ProgressEvent and SummaryEvent. Under "
                "``dry_run`` the summary echoes the flag and carries one "
                "``IngestPreview`` in ``previews`` per file that would have "
                "been ingested; a file that would have been refused appears "
                "in ``errors`` instead, so the two lists together account "
                "for the batch. A quiet stream carries a comment line about "
                "every 15 seconds. If the client goes away, the file in "
                "progress finishes, no other is started, and the stored "
                "files are linked if the request asked for links."
            ),
        },
        400: boundary_400(
            path=("invalid_vault_id",),
            request=("unknown_parameter", "undeclared_key"),
            extra="`empty_file_list`: no files were uploaded.\n\n"
            "`invalid_batch_metadata`: the `metadata` form field is not "
            "valid JSON for the BatchIngestUploadMetadata schema, or its "
            "`files` length does not match the number of uploaded file "
            "parts. An undeclared key in a file entry is refused as "
            "`undeclared_key` instead, located at `files.<n>` or "
            "`files.<n>.parsed_metadata`. A malformed string digest refuses "
            "the request as `invalid_sha256`, located at `files.<index>.sha256`. "
            "Both refuse before any file is staged or ingested.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; "
                "`detail.available_vaults` lists the registered vaults."
            ),
        },
        413: {
            "model": ErrorResponse,
            "description": (
                "`batch_upload_too_large`: the request body is over the batch "
                "upload ceiling, `detail.max_bytes`. A declared length over it is "
                "refused unread. No file is staged or ingested. A gateway in "
                "front of SAGE may deliver this refusal only after the whole "
                "body is sent, or answer with a timeout of its own instead."
            ),
        },
        422: invalid_parameter_422(
            extra=(
                "`invalid_parameter`: an entry of `metadata.files` supplies "
                "both `codes` and `tags` in its `parsed_metadata`, which set "
                "the same field. `detail.parameter` locates the entry as "
                "`files.<n>.parsed_metadata.tags` and `detail.value` carries "
                "its value. No file is staged or ingested. An undeclared key "
                "in an entry is refused as `undeclared_key` (400) instead."
            ),
        ),
        503: vault_unavailable_503(),
    },
)
async def bulk_ingest_document_upload(
    files: list[UploadFile] | None = File(
        default=None,
        description="Uploaded source files to ingest, in the same order as `metadata.files`.",
    ),
    metadata: str = Form(
        description=(
            "JSON-encoded BatchIngestUploadMetadata: per-file source_type and "
            "optional parsed_metadata, plus the batch infer_edges, "
            "needs_review and dry_run flags and the asserted agent."
        ),
    ),
    vault_id: VaultIdStr = Depends(get_vault_id),
    services: SAGEServices = Depends(get_vault_services),
) -> StreamingResponse:
    """Upload files and run the batch-ingest pipeline server-side, streaming SSE.

    The hosted-profile counterpart to the in-process ``/app/ingest``
    path: file content is delivered by upload (the BFF and SAGE share no
    filesystem in the cloud), staged to a temporary directory under the
    SAGE process with the original filename preserved (so the vault's
    FilenameParser sees the right stem and provenance hashes the uploaded
    bytes), then ingested through the same three-phase
    ``BatchIngestService`` the co-located profile drives -- so both
    profiles produce equivalent ingest summaries.

    Pre-stream validation is load-bearing: an unknown vault (``get_vault_id``),
    an empty upload, invalid ``metadata`` JSON, or a metadata/file-count
    mismatch all raise BEFORE the ``StreamingResponse`` is constructed, so
    the client receives an ``application/json`` error envelope rather than a
    started 200 stream. Staged files are removed when the run ends. A
    client that goes away first does not cut the run off: the file in progress
    finishes, no other is started, and the stored files are linked if the
    request asked for links.

    A body over the upload ceiling is refused before any of that, but a gateway
    in front of SAGE may hold the refusal until the whole body is sent, or time
    out first, so the published text tells callers to check the size themselves.

    A dry run changes none of that: the envelope is validated and the vault
    resolved on the same terms, the bytes are staged and evaluated, and the
    staging directory is removed at the same point. What it changes is that
    nothing is persisted -- the summary carries previews and refusals in
    place of counts, and the uploaded content is gone when the stream ends,
    so a caller that then wants the batch ingested uploads it again.
    """
    try:
        envelope = BatchIngestUploadMetadata.model_validate_json(metadata)
    except ValidationError as exc:
        refusal = _undeclared_file_entry_key(exc)
        if refusal is not None:
            raise refusal from exc
        refusal = translate_validation_error(exc)
        if refusal is not None and refusal.code == "invalid_sha256":
            raise refusal from exc
        raise SAGEError(
            "invalid_batch_metadata",
            f"`metadata` is not a valid batch-ingest envelope: {describe_validation_failure(exc)}",
            400,
        ) from exc

    conflict = _codes_and_tags_conflict(envelope)
    if conflict is not None:
        raise conflict

    if not files:
        raise SAGEError("empty_file_list", "No files selected for ingestion", 400)
    if len(envelope.files) != len(files):
        raise SAGEError(
            "invalid_batch_metadata",
            f"metadata.files length ({len(envelope.files)}) does not match "
            f"the uploaded file count ({len(files)})",
            400,
        )

    uploads = [
        UploadedFile(
            filename=upload.filename or f"upload_{index}",
            file=upload.file,
            source_type=meta.source_type,
            parsed_metadata=(
                None
                if meta.parsed_metadata is None
                else meta.parsed_metadata.model_dump(exclude_unset=True)
            ),
            tier3_metadata=meta.tier3_metadata,
            sha256=meta.sha256,
        )
        for index, (upload, meta) in enumerate(zip(files, envelope.files))
    ]
    stream = stream_uploaded_batch_ingest(
        uploads,
        services,
        infer_edges=envelope.infer_edges,
        needs_review=envelope.needs_review,
        dry_run=envelope.dry_run,
        agent=envelope.agent,
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers=UNCOMPRESSED_HEADERS,
        background=BackgroundTask(close_stream, stream),
    )
