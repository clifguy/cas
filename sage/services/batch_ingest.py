"""Batch ingestion orchestrator: the three-phase bulk-ingest pipeline.

Owns the three-phase pipeline:
  Phase 1: Per-file sequential ingestion
  Phase 2: Edge plan construction, from the documents the vault now holds
  Phase 3: Edge execution

This is substrate-level orchestration over the SAGE service bundle: it
composes ``IngestionService.ingest`` with the batch edge-inference
primitives in ``sage.services.batch_inference`` and is consumed by
every bulk-ingest caller -- the MCP tool surface, the in-process
FastAPI delivery path, and the upload+stream REST endpoint. Callers
provide delivery glue (JSON serialization or SSE streaming) via
optional progress callbacks; this module stays free of HTTP coupling.

The ``needs_review`` confirmation-queue policy is a caller input, not a
substrate constant: ``run`` defaults it to ``True`` so the CAS
bulk-ingest workflow (CAS-ADR-021) keeps surfacing inferred values for
human confirmation, but a caller that wants caller-authoritative
metadata may pass ``needs_review=False``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from sage.api.errors import SAGEError, validation_error_envelope
from sage.models.enums import PipelineStatus
from sage.models.schemas import (
    BatchIngestFileError,
    BatchPipelineFailure,
    EdgeWarning,
    IngestPreview,
    IngestRequest,
)
from sage.models.wire import to_wire
from sage.request_identity import asserted_agent
from sage.services.batch_inference import (
    EdgePlan,
    InferenceItem,
    plan_batch_edges,
    resolve_and_execute,
)
from sage.services.caller_paths import caller_basename, caller_path_is_absolute
from sage.services.filename_parser import ParsedMetadata

if TYPE_CHECKING:
    from sage.mcp_init import SAGEServices
    from sage.models.schemas import Document, UploadRecipe

logger = logging.getLogger(__name__)

#: What a REST caller refused for naming a server path does instead.
UPLOAD_REMEDY = "upload the file content to POST /sage_vaults/{vault_id}/documents:batch"


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class ParsedMetadataInput:
    """Neutral metadata representation accepted from any caller."""

    title: str
    date: str | None = None
    project: str | None = None
    codes: list[str] = field(default_factory=list)
    version: str | None = None
    doc_type: str | None = None
    #: Tags for the document, carried whole. ``codes`` sets the same field, so
    #: each caller's boundary refuses an entry supplying both before this is
    #: reached; nothing here has to settle which of the two stands.
    tags: list[str] = field(default_factory=list)


def parsed_metadata_input(
    parsed: Mapping[str, Any] | None,
    default_title: str,
) -> ParsedMetadataInput | None:
    """Build a ``ParsedMetadataInput`` from caller-supplied parsed metadata.

    The one conversion every batch caller uses. A key that is absent and a key
    that is null mean the same: the title falls back to ``default_title`` (the
    file's stem) and the codes and tags to none. Which keys may appear is
    decided at each caller's boundary, before this is reached.
    """
    if parsed is None:
        return None
    title = parsed.get("title")
    return ParsedMetadataInput(
        title=default_title if title is None else title,
        date=parsed.get("date"),
        project=parsed.get("project"),
        codes=list(parsed.get("codes") or []),
        version=parsed.get("version"),
        doc_type=parsed.get("doc_type"),
        tags=list(parsed.get("tags") or []),
    )


@dataclass
class FileDescriptor:
    """Neutral file descriptor accepted from any caller."""

    file_path: str
    #: None infers the type from ``file_path``'s extension at ingest.
    source_type: str | None
    parsed_metadata: ParsedMetadataInput | None = None
    #: The path the caller named, for a caller that put something else in
    #: ``file_path``: a delivery that staged the bytes server-side first
    #: substitutes the staging location. Handed to the per-file ingest as its
    #: ``caller_source`` and reported as the error entry's ``source_path``;
    #: ``IngestionService.ingest`` is the single home for why a refusal must
    #: name this spelling and never a resolved one. Left unset, ``file_path``
    #: stands, which is what every caller that names its own file wants.
    declared_source: str | None = None
    #: Whether this server put the bytes at ``file_path`` itself, from an upload.
    #: ``run`` refuses an absolute path without it wherever the caller's
    #: filesystem is not this one, so a caller of the pipeline that leaves it
    #: unset is refused rather than read from the server's own tree.
    server_staged: bool = False
    #: The digest the caller declared for the file, canonicalized, or ``None``.
    #: Carried onto the per-file request, where a mismatch is that file's error.
    sha256: str | None = None
    #: Tier-3 metadata for this file, or ``None``. Carried onto the per-file
    #: request, where ``IngestionService`` validates it against the resolved
    #: doc_type's declared schema; a payload that schema rejects becomes that
    #: file's ``tier3_schema_violation`` and leaves the rest of the batch to
    #: run. A sibling of ``parsed_metadata`` rather than a key in it: that one
    #: flattens into the request's Tier-1 metadata, which a nested payload
    #: cannot travel through.
    tier3_metadata: dict[str, Any] | None = None


@dataclass
class IngestSummary:
    """Result of a batch ingestion run."""

    docs_new: int = 0
    docs_version: int = 0
    metadata_pending: int = 0
    abstracts_generated: int = 0
    abstracts_deferred: int = 0
    edges_created: dict[str, int] = field(default_factory=dict)
    edges_staged: dict[str, int] = field(default_factory=dict)
    edges_removed: int = 0
    edges_dropped: int = 0
    edge_warnings: list[EdgeWarning] = field(default_factory=list)
    error_count: int = 0
    errors: list[BatchIngestFileError] = field(default_factory=list)
    pipeline_failures: list[BatchPipelineFailure] = field(default_factory=list)
    dry_run: bool = False
    previews: list[IngestPreview] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Produce the summary dict both callers need.

        Assembled by hand, so the nested models are rendered here rather
        than by the caller's serializer, and each goes through ``to_wire``
        for the same reason: a model must not acquire a second wire shape
        by being reached through a batch instead of on its own.
        """
        result: dict = {
            "documents_created": {
                "new": self.docs_new,
                "new_version": self.docs_version,
            },
            "metadata_pending": self.metadata_pending,
            "edges_created": self.edges_created,
            "edges_staged": self.edges_staged,
            "edges_removed": self.edges_removed,
            "edges_dropped": self.edges_dropped,
            "abstracts_generated": self.abstracts_generated,
            "abstracts_deferred": self.abstracts_deferred,
            "error_count": self.error_count,
            "errors": [to_wire(e) for e in self.errors],
            "pipeline_failures": [to_wire(f) for f in self.pipeline_failures],
            "dry_run": self.dry_run,
        }
        if self.dry_run:
            # Keyed on the flag rather than on the list: a dry run whose
            # files were every one refused has an empty previews list and
            # a populated errors list, and the contract says the field is
            # present on a dry run. Keying on emptiness would make that
            # run indistinguishable on the wire from a real one.
            result["previews"] = [to_wire(p) for p in self.previews]
        if self.edge_warnings:
            result["edge_warnings"] = [to_wire(w) for w in self.edge_warnings]
        return result


# Callback type aliases
OnFileStart = Callable[[int, int, str], Awaitable[None]]
OnFileDone = Callable[[int, int, str, str | None], Awaitable[None]]
OnFileError = Callable[[int, int, str, str], Awaitable[None]]
ShouldStop = Callable[[], bool]


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def require_local_batch_paths() -> None:
    """Refuse a batch named by path where the server cannot see the caller's files.

    The one refusal every path-named batch gets. A delivery that takes only
    paths calls it before its response opens; ``BatchIngestService.run`` calls
    it for any absolute path the server did not stage, so a delivery that
    forgets cannot read the server's own tree. A no-op under the local profile.

    Raises:
        CallerFilesystemUnavailableError: the caller and the server share no
            filesystem under the active profile.
    """
    from sage.mcp_init import require_caller_local_filesystem

    require_caller_local_filesystem("bulk_ingest_document", UPLOAD_REMEDY)


class BatchIngestService:
    """Shared three-phase batch ingestion pipeline."""

    async def validate_recipe_legs(
        self,
        recipe: UploadRecipe,
        legs: list[tuple[int, FileDescriptor]],
        *,
        vault_services: SAGEServices,
        needs_review: bool,
    ) -> UploadRecipe:
        """Answer a batch dry run whose sources must be uploaded first.

        ``legs`` pairs each of the recipe's upload legs, in order, with the
        entry's position in the batch and its descriptor read from the
        caller's own path. Each file is checked by the validators that read
        no bytes, on the request the batch would build for it, and its leg
        carries either the checks it passed or the refusal it would get, in
        the summary's per-file error shape.
        """
        answered = []
        for leg, (index, fd) in zip(recipe.uploads, legs, strict=True):
            try:
                ran = await vault_services.ingestion_service.validate_without_bytes(
                    file_ingest_request(fd, needs_review=needs_review, dry_run=True)
                )
                answered.append(leg.model_copy(update={"dry_run_validated": ran}))
            except SAGEError as exc:
                entry = _error_entry(index, caller_basename(fd.file_path, fd.file_path), fd, exc)
                answered.append(leg.model_copy(update={"dry_run_error": entry}))
        return recipe.model_copy(update={"uploads": answered})

    async def run(
        self,
        files: list[FileDescriptor],
        vault_services: SAGEServices,
        infer_edges: bool = True,
        needs_review: bool = True,
        on_file_start: OnFileStart | None = None,
        on_file_done: OnFileDone | None = None,
        on_file_error: OnFileError | None = None,
        dry_run: bool = False,
        agent: str | None = None,
        should_stop: ShouldStop | None = None,
    ) -> IngestSummary:
        """Execute the three-phase batch ingestion pipeline.

        ``dry_run``:
        Evaluates every file and reports one preview or one error entry
        per file without persisting anything. Only Phase 1 runs: the
        edge plan and the edge execution are both skipped whatever
        ``infer_edges`` says, because an edge plan is built from stored
        documents and a preview stores none. Every
        creation count stays at zero and ``previews`` carries the
        result. The batch limitation the sibling bulk tools document
        applies here too: each file is evaluated against committed state
        as it stood at batch start, so two entries carrying identical
        bytes each report no duplicate where a real run would refuse the
        second.

        ``needs_review`` (defaults to ``True``, CAS-ADR-021):
        Each per-file ``IngestRequest`` issued by this service sets
        ``needs_review`` to the caller-supplied value. The default of
        ``True`` lands every document with ``metadata_confirmed=False``
        in the metadata-review queue — the opposite of
        ``IngestionService.ingest``'s caller-authoritative default — so
        the CAS bulk-ingest workflow surfaces inferred values for human
        confirmation. A caller that wants caller-authoritative metadata
        passes ``needs_review=False``. See the inline comment at the
        ``IngestRequest`` construction site.

        Per-file Tier-3 metadata:
        A descriptor's ``tier3_metadata`` reaches its own per-file
        request, where ``IngestionService`` validates it against the
        ``metadata_schema`` declared for that file's resolved doc_type
        on the same terms the single-document surface applies. A
        payload the schema rejects, or any payload for a doc_type
        declaring no schema, becomes that file's
        ``tier3_schema_violation`` entry and leaves the rest of the
        batch to run — it is one file's content, not the batch's
        shape. Validation is strictly upstream of the insert and runs
        on the preview path too, so a dry run reports the same refusal
        without writing.

        Filename parsing always runs when ``needs_review=True``:
        Because ``needs_review`` opts the document into the
        confirmation queue, the vault's ``FilenameParser`` runs on every
        file regardless of the contents of
        ``FileDescriptor.parsed_metadata``. It may populate ``date``,
        ``project``, ``codes``, ``version``, and ``doc_type`` from the
        filename when the caller omits those keys — the exact fields the
        parser extracts are vault-config-defined under
        ``metadata_extraction.filename_extraction.segment_fields``.

        Per-file failure isolation (CAS-ADR-029):
        The batch is NOT atomic. Per-file exceptions are caught into
        ``IngestSummary.errors`` (with ``error_count`` advancing in
        lockstep); the batch continues with the remaining files and
        edge inference still runs across whatever did insert.
        Earlier or later items are not rolled back. Mirrors the
        bulk-tool atomicity contract used by ``sage_bulk_*``
        operations. Each entry names the staged ``filename``, the
        caller's own ``source_path`` (the declared source when the
        descriptor carries one, else ``file_path``), and the error's
        ``message``; a ``SAGEError`` additionally carries its ``code``
        and, when it has one, its typed ``detail``, so a caller can
        branch on the code and read the payload instead of parsing
        prose. See ``_error_entry``.

        Predecessor auto-transition on Tier-1 supersedes inference:
        When ``infer_edges=True`` and Phase 3 edge resolution
        creates a Tier-1 ``supersedes`` edge via version-chain
        inference, the target document transitions as part of edge
        execution — no explicit lifecycle-transition call is
        required. Both halves of that transition come from the
        vault's lifecycle table: the states it may be taken from,
        and the state it lands in (in the create-vault scaffold, from
        ``active`` or ``completed``, landing in ``archived``).

        A historical repair can link a target still in its planned
        landing state without a transition. A conflicting link or
        a state that prevents supersession drops the edge and increments
        ``edges_dropped``. The ``supersede_target_not_transitionable``
        warning reports the link mismatch or names the observed and
        permitted states. An absent or unreadable target refuses the
        edge under
        ``supersede_target_missing`` and
        ``supersede_target_read_failed``. A supersede into
        ``relocated`` is refused under the predecessor lock with
        ``reserved_transition`` and counts as a dropped edge. A repair whose
        replacement add is refused withholds its removals as well,
        under ``chain_repair_withheld``, rather than severing the
        chain it was repairing. Replacement adds are written before
        the removals they replace, and a replacement that fails on
        write (``edge_creation_failed``) withholds its group's
        removals the same way, so a repair never leaves the graph
        holding fewer supersedes edges than it found.

        Version links are planned after the files are stored, from the
        title, project, type and version each document was stored with,
        whether the caller described the file or the filename supplied
        them. A file refused as ``duplicate_content`` stands for the
        document that already holds its content, so sending files again
        makes any version link missing among them. A file that fails for
        any other reason takes no part in inference, and the other versions
        are linked to each other.

        Version order comes from the version labels. One new file whose
        label is the same as that of the chain's existing document
        supersedes it, and existing documents with equal labels keep the
        order their ``supersedes`` edges give them. A file gets no edge and
        no lifecycle change when its label has no leading number, differs
        from the one it ties with only in a part the order ignores (``v6a``
        and ``v6b``, two dates in one year), or is shared with another new
        file; nor does a file with no version label that was stored after its
        chain already held a version. It stays active and is named under
        ``version_order_undetermined``, and the other files are still
        chained unless that could fork the chain.

        For a repeated file path, inference uses only the first entry and
        warns once, while ingestion processes every entry.

        A transition-carrying supersession commits its edge and its
        lifecycle write as one database transaction, under the same
        per-predecessor lock the explicit lifecycle and ingest
        surfaces take, against a fresh in-lock read — a failed commit
        leaves neither half behind, and a state change racing the
        check refuses the edge instead of forking the chain. Only the
        single-row write that converges a pre-existing edge's
        outstanding transition can still fail with the edge standing,
        reported as ``lifecycle_transition_failed``. A successful
        transition is followed by the chunk-store lifecycle sync the
        explicit lifecycle path performs, keeping chunk-level
        pre-filtering aligned with the document's new state; a sync
        failure warns as ``chunk_lifecycle_sync_failed``. All of these
        surface as warnings in ``IngestSummary.edge_warnings``; no case
        raises, and none appears in ``IngestSummary.errors``.

        Tier-1 provenance-gate downgrade:
        If a chain repair would remove an existing ``supersedes`` edge whose
        ``rationale_kind`` is not ``version_chain``, SAGE downgrades the
        group's Tier-1 adds to Tier-2 and withholds all removals for that
        group. The staged adds trigger no lifecycle transitions. Edges the
        repair keeps do not cause a downgrade. The outcome therefore depends on
        the vault's existing graph as well as the files in the batch.

        Args:
            files: Neutral file descriptors to ingest.
            vault_services: SAGE service bundle for the target vault.
            infer_edges: When True, run two-phase edge inference.
            needs_review: When True (default), every per-file ingest
                opts into the metadata-review queue.
            on_file_start: Optional callback before each file.
            on_file_done: Optional callback after successful ingestion.
            on_file_error: Optional callback on per-file failure.
            agent: The asserted agent every write in the batch records, in
                place of the one the request's User-Agent names.
            should_stop: Read before each file. Once true, no further file
                is started; the files already stored are linked as usual.

        Raises:
            CallerFilesystemUnavailableError: an entry names an absolute path
                the server did not stage, and the caller and the server share
                no filesystem. No file of the batch is started. A relative
                path names a file of the vault's own and is not refused.
        """
        if not files:
            raise ValueError("No files selected for ingestion")
        if any(not fd.server_staged and caller_path_is_absolute(fd.file_path) for fd in files):
            require_local_batch_paths()
        with asserted_agent(agent), vault_services.ingestion_service.hold_services():
            return await self._run(
                files,
                vault_services,
                infer_edges=infer_edges,
                needs_review=needs_review,
                on_file_start=on_file_start,
                on_file_done=on_file_done,
                on_file_error=on_file_error,
                dry_run=dry_run,
                should_stop=should_stop,
            )

    async def _run(
        self,
        files: list[FileDescriptor],
        vault_services: SAGEServices,
        *,
        infer_edges: bool,
        needs_review: bool,
        on_file_start: OnFileStart | None,
        on_file_done: OnFileDone | None,
        on_file_error: OnFileError | None,
        dry_run: bool,
        should_stop: ShouldStop | None,
    ) -> IngestSummary:
        """The three phases ``run`` describes, under its agent binding."""

        summary = IngestSummary(dry_run=dry_run)
        total = len(files)

        # Phase 1: Per-file ingestion. Identifier_mention inference
        # runs inside IngestionService.ingest itself (after Stage 2,
        # before Stage 3), so all ingest pathways honor the rule. This
        # service retains batch-level planning and execution only.
        #
        # What the plan is built from: the document each path's first entry
        # was stored as, or the one that already held its content, and every
        # document the batch stored.
        stored: dict[str, Document] = {}
        resolved: dict[str, str] = {}
        stored_ids: set[str] = set()
        created_ids: set[str] = set()
        seen_paths: set[str] = set()
        for i, fd in enumerate(files):
            if should_stop is not None and should_stop():
                logger.info("Batch ingest stopped after %d of %d files", i, total)
                files = files[:i]
                break
            first_entry = fd.file_path not in seen_paths
            seen_paths.add(fd.file_path)
            filename = Path(fd.file_path).name

            if on_file_start is not None:
                await on_file_start(i, total, filename)

            try:
                request = file_ingest_request(fd, needs_review=needs_review, dry_run=dry_run)
                ingest_result = await vault_services.ingestion_service.ingest(
                    request,
                    # The staged path is where the bytes are; the caller's
                    # own path is what a refusal names back at it.
                    caller_source=fd.declared_source,
                )
                if isinstance(ingest_result, IngestPreview):
                    summary.previews.append(ingest_result)
                    if on_file_done is not None:
                        # None, not an empty string: the callback's id
                        # reaches a typed alias that refuses one, so the
                        # empty string would raise inside the consumer on
                        # the first previewed file. The field is optional
                        # for exactly this case -- the file completed and
                        # created nothing.
                        await on_file_done(i, total, filename, None)
                    continue

                stored_ids.add(ingest_result.document.id)
                if first_entry:
                    stored[fd.file_path] = ingest_result.document

                if ingest_result.is_new:
                    summary.docs_new += 1
                    created_ids.add(ingest_result.document.id)

                if not ingest_result.document.metadata_confirmed:
                    summary.metadata_pending += 1

                match ingest_result.document.pipeline_status:
                    case PipelineStatus.ABSTRACTION_COMPLETE:
                        summary.abstracts_generated += 1
                    case PipelineStatus.ABSTRACTION_SKIPPED:
                        summary.abstracts_deferred += 1
                    case PipelineStatus.FAILED:
                        summary.pipeline_failures.append(
                            BatchPipelineFailure(
                                file_index=i,
                                filename=filename,
                                document_id=ingest_result.document.id,
                                pipeline_error=ingest_result.document.pipeline_error,
                            )
                        )

                if on_file_done is not None:
                    await on_file_done(i, total, filename, ingest_result.document.id)

            except Exception as exc:
                summary.error_count += 1
                entry = _error_entry(i, filename, fd, exc)
                summary.errors.append(entry)
                if first_entry and entry.code == "duplicate_content":
                    existing_id = (entry.detail or {}).get("existing_document_id")
                    if existing_id:
                        resolved[fd.file_path] = existing_id
                if on_file_error is not None:
                    await on_file_error(i, total, filename, entry.message)

        # Phases 2 and 3: plan from what the vault now holds, then write.
        # Skipped outright on a dry run, which stores nothing to plan from.
        if infer_edges and not dry_run:
            edge_plan = await self._build_edge_plan(
                files, vault_services, stored=stored, resolved=resolved, stored_ids=stored_ids
            )
            edge_result = await resolve_and_execute(
                edge_plan,
                # Every reference is a document id already. The map still tells
                # the executor which documents this batch stored.
                {document.id: document.id for document in stored.values()},
                vault_services.graph_store,
                vault_services.graph_ops_service,
                # The vault's own lifecycle service and lock manager, not
                # parallel constructions: the batch path validates against
                # the same transition table, builds its writes through the
                # same prepare step, and serializes on the same
                # per-predecessor locks as the explicit lifecycle and
                # ingest surfaces, so a supersession cannot behave
                # differently for arriving through this path.
                vault_services.lifecycle_service,
                vault_services.lock_manager,
                # For the chunk-store lifecycle sync that follows a
                # supersede's document write.
                content_store=vault_services.content_store,
            )
            summary.edges_created = edge_result.edges_created
            summary.edges_staged = edge_result.edges_staged
            summary.edges_removed = edge_result.edges_removed
            summary.edges_dropped = edge_result.edges_dropped
            summary.edge_warnings = edge_result.warnings
            summary.docs_version = len(created_ids & edge_result.successors)
            summary.docs_new -= summary.docs_version

        return summary

    async def _build_edge_plan(
        self,
        files: list[FileDescriptor],
        vault_services: SAGEServices,
        *,
        stored: Mapping[str, Document],
        resolved: Mapping[str, str],
        stored_ids: set[str],
    ) -> EdgePlan:
        """Phase 2: build the edge plan from the documents the files became.

        ``stored`` maps a file path to the document its first entry was stored
        as, ``resolved`` to the id of the document that already held its
        content. ``stored_ids`` names every document the batch stored, the
        later entries of a repeated path included. A first entry in neither
        map failed and takes no part.

        This method turns those into ``InferenceItem``s; the vault-querying
        and rule application live in ``sage.services.batch_inference``.
        """
        scan_items: list[InferenceItem] = []
        counts: dict[str, int] = {}
        first: dict[str, FileDescriptor] = {}
        for fd in files:
            counts[fd.file_path] = counts.get(fd.file_path, 0) + 1
            first.setdefault(fd.file_path, fd)
        for path, fd in first.items():
            document = stored.get(path)
            if document is None:
                continue
            pm = fd.parsed_metadata
            if pm:
                described = ParsedMetadata(
                    title=pm.title,
                    date=pm.date,
                    project=pm.project,
                    codes=pm.codes,
                    version=pm.version,
                    doc_type=pm.doc_type,
                )
            else:
                described = ParsedMetadata(title=Path(fd.file_path).stem)
            scan_items.append(
                InferenceItem.from_document(document, is_existing=False, described=described)
            )

        sent_items: list[InferenceItem] = []
        for document_id in dict.fromkeys(resolved.values()):
            if document_id in stored_ids:
                continue
            existing = await vault_services.graph_store.get_document(document_id)
            if existing is not None:
                sent_items.append(
                    InferenceItem.from_document(existing, is_existing=True, sent=True)
                )

        plan = await plan_batch_edges(
            scan_items=scan_items,
            vault_services=vault_services,
            sent_items=sent_items,
            stored_ids=stored_ids,
        )
        for path, count in counts.items():
            if count > 1:
                plan.warnings.append(
                    EdgeWarning(
                        source="",
                        target="",
                        edge_type="",
                        reason="duplicate_batch_entry",
                        detail=f"{first[path].declared_source or path} is listed {count} times "
                        "in this batch; edge inference read its first entry only.",
                    )
                )
        return plan


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def file_ingest_request(fd: FileDescriptor, *, needs_review: bool, dry_run: bool) -> IngestRequest:
    """The single-document request one batch entry ingests as.

    Raises:
        SAGEError: the entry's fields do not form a valid request. Every
            validation failure is translated as the single-document surface
            translates it at its boundary, ``invalid_parameter`` where no more
            specific code applies.
    """
    metadata_dict = _metadata_dict_from_parsed(fd.parsed_metadata)
    try:
        request = IngestRequest(
            source=fd.file_path,
            source_type=fd.source_type,
            metadata=metadata_dict,
            # CAS-ADR-021: SAGE's default is to commit caller-supplied
            # metadata as authoritative. The CAS bulk-ingest workflow surfaces
            # inferred values for human confirmation, so it opts the document
            # into the metadata-review queue (needs_review defaults True).
            needs_review=needs_review,
            dry_run=dry_run,
            sha256=fd.sha256,
            tier3_metadata=fd.tier3_metadata,
        )
    except ValidationError as exc:
        # The single-document surface validates this request at its boundary
        # and returns the typed refusal; here the request is built per entry,
        # so the same translation is applied where it is built, to every failure.
        # Without it the entry carries no code and a message rendering the whole
        # request, staged location included.
        raise validation_error_envelope(exc) from exc
    return request


def _error_entry(
    index: int, filename: str, fd: FileDescriptor, exc: Exception
) -> BatchIngestFileError:
    """Build one ``IngestSummary.errors`` entry for a failed file.

    ``message`` is the error's own text: a ``SAGEError``'s ``message`` field,
    which is also what ``str()`` renders for it, and the rendered exception
    otherwise -- so a consumer that displays ``message`` while branching on
    ``code`` never sees the two disagree. ``code`` and ``detail`` are carried
    only for a ``SAGEError``, the one error that has them; a bare exception
    has no typed detail, and inventing one would misreport it. ``source_path``
    is the caller's own spelling of the file, so two failures that share a
    basename stay distinguishable and a refusal names something the caller
    can act on. ``file_index`` is the file's zero-based position in the
    batch, the same index the progress callbacks report: when the caller's
    spelling is itself just the filename, as it is for an upload, two
    same-named files share both ``filename`` and ``source_path``, and the
    position is what still tells their entries apart.

    The entry is the wire model itself, not a dict shaped like one, so every
    caller of the pipeline carries the same validated contract: the streaming
    leg validated its entries when it built the summary event, while the
    non-streaming leg serialized whatever the collection held.
    """
    if isinstance(exc, SAGEError):
        message, code, detail = exc.message, exc.code, exc.detail
    else:
        message, code, detail = str(exc), None, None
    return BatchIngestFileError(
        file_index=index,
        filename=filename,
        source_path=fd.declared_source or fd.file_path,
        message=message,
        code=code,
        detail=detail,
    )


def _metadata_dict_from_parsed(
    pm: ParsedMetadataInput | None,
) -> dict[str, str | list[str]] | None:
    """Convert ParsedMetadataInput to the dict IngestRequest.metadata takes.

    ``tags`` is carried as the list it arrived as, which the request's metadata
    accepts, so a tag containing a comma stays one tag. ``codes`` keeps the
    joined spelling it has always had: the request's metadata declares both
    forms and the split downstream round-trips every value a code is defined
    to carry, so the two spellings differ without either losing anything. They
    set the same field, so they never travel together -- each caller's
    boundary refuses an entry supplying both.
    """
    if pm is None:
        return None
    d: dict[str, str | list[str]] = {}
    if pm.title:
        d["title"] = pm.title
    if pm.date:
        d["date"] = pm.date
    if pm.project:
        d["project"] = pm.project
    if pm.codes:
        d["codes"] = ",".join(pm.codes)
    if pm.version:
        d["version_label"] = pm.version
    if pm.doc_type:
        d["doc_type"] = pm.doc_type
    if pm.tags:
        d["tags"] = list(pm.tags)
    return d or None
