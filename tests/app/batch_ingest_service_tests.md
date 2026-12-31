# BatchIngestService Tests

Tier 2 behavioral tests for the shared BatchIngestService extracted from the
duplicate batch ingest logic in `sage/mcp_server.py` (JSON) and
`app/backend/router.py` (SSE). The service owns the three-phase pipeline;
callers provide delivery glue (JSON serialization or SSE streaming).

Tests are grouped by pipeline phase, then integration behavior.

---

## 1. Service Interface

### TEST-BIS-001: BatchIngestService accepts file descriptors and returns IngestSummary

**Artifact:** Code review finding (duplicate batch ingest logic)
**Category:** batch_ingest_service

**Decision:** BatchIngestService exposes a single async method
`run(files, vault_services, infer_edges, on_file_start, on_file_done, on_file_error)`
that returns an `IngestSummary` dataclass. The summary contains the same fields
both callers need: documents_created (new, new_version), metadata_pending,
edges_created, edges_staged, edges_dropped, abstracts_generated,
abstracts_deferred, error_count, errors.

**Precondition:** Service instantiated with a valid vault's SAGEServices.

**Input:** Two files with metadata, infer_edges=False.

**Expected:**
- Returns IngestSummary
- documents_created.new == 2
- error_count == 0
- edges_created == {} (inference disabled)

**Rationale:** A single return type ensures both MCP and router callers get
identical summary data without assembling it independently.

### TEST-BIS-002: Empty file list raises ValueError

**Artifact:** Existing behavior in both callers
**Category:** batch_ingest_service

**Decision:** The service raises ValueError for an empty file list rather than
returning a zero-count summary. Callers translate this to their error format
(JSON error for MCP, HTTP 400 for router).

**Precondition:** Service instantiated.

**Input:** `run(files=[], ...)`

**Expected:**
- ValueError raised with message "No files selected for ingestion"

**Rationale:** Empty list is a caller-level validation error. Raising lets each
caller handle it in their own idiom.

---

## 2. File Descriptor Normalization

### TEST-BIS-003: Service accepts dict-style file descriptors (MCP path)

**Artifact:** MCP server uses list[dict] from tool parameters
**Category:** batch_ingest_service

**Decision:** The service accepts file descriptors as a list of `FileDescriptor`
dataclasses. The MCP caller constructs these from raw dicts; the router caller
constructs them from Pydantic models. The service does not know about either
source format.

**Precondition:** Service instantiated.

**Input:** FileDescriptor with file_path, source_type, and parsed_metadata fields.

**Expected:**
- File ingested successfully
- Metadata applied correctly (title, date, project, codes, version, doc_type)

**Rationale:** A neutral input type decouples the service from both the MCP dict
convention and the router's Pydantic models.

### TEST-BIS-004: Service handles files without parsed_metadata

**Artifact:** Both callers allow null/missing parsed_metadata
**Category:** batch_ingest_service

**Decision:** When parsed_metadata is None, the service ingests the file with
no metadata dict. No default metadata is synthesized by the service.

**Precondition:** File descriptor with parsed_metadata=None.

**Input:** Single file, no metadata.

**Expected:**
- File ingested with metadata=None in IngestRequest
- IngestSummary reflects the ingestion

**Rationale:** Metadata is optional. The service should not invent defaults
that the caller did not provide.

---

## 3. Phase 2: Edge Plan Construction

### TEST-BIS-005: Edge plan built from scan items and existing vault docs

**Artifact:** Shared planning logic from both callers
**Category:** batch_ingest_service

**Decision:** When infer_edges=True, the service stores the files first, then
builds InferenceItems from the documents they were stored as, reads the vault's
existing documents, and calls EdgeInferenceEngine.build_edge_plan(). The
batch's own documents are not read a second time as existing ones.

**Precondition:** Vault with one existing document. Two new files forming a
version chain with it.

**Input:** Two files with version metadata, infer_edges=True.

**Expected:**
- EdgeInferenceEngine.build_edge_plan() called with scan_items (2) +
  existing_items (1)
- Resulting edge plan contains supersedes edges

**Rationale:** The edge plan requires visibility into both new documents and
existing vault state. Planning from stored documents gives the same links
whether the caller described the file or the filename supplied its metadata.

### TEST-BIS-006: Edge plan skipped when infer_edges=False

**Artifact:** Both callers check infer_edges flag
**Category:** batch_ingest_service

**Decision:** When infer_edges=False, no edge plan is built, no existing docs
are queried, and no edges are created post-ingest.

**Precondition:** Service instantiated.

**Input:** Files with version chain metadata, infer_edges=False.

**Expected:**
- graph_store.list_all_documents() not called
- IngestSummary: edges_created == {}, edges_staged == {}, edges_dropped == 0

**Rationale:** The flag provides a fast path for ingestion without graph
analysis, matching existing behavior in both callers.

### TEST-BIS-007: Existing docs mapped to InferenceItems with correct field mapping

**Artifact:** Both callers map doc.tags to codes, doc.version_label to version
**Category:** batch_ingest_service

**Decision:** Existing vault documents are mapped to InferenceItems with:
ref=doc.id, is_existing=True, parsed.title=doc.title, parsed.project=doc.project,
parsed.codes=doc.tags, parsed.version=doc.version_label, parsed.doc_type=doc.doc_type.

**Precondition:** Vault with documents that have tags and version_label set.

**Input:** infer_edges=True.

**Expected:**
- Existing items passed to build_edge_plan with correct field mapping
- Tags appear as codes, version_label appears as version

**Rationale:** Field name mismatch between Document schema (tags, version_label)
and ParsedMetadata (codes, version) must be handled consistently. Both callers
currently do this identically.

---

## 4. Phase 1: Per-File Ingestion

### TEST-BIS-008: Per-file ingestion calls SAGE ingestion service sequentially

**Artifact:** Both callers iterate files and call ingestion_service.ingest()
**Category:** batch_ingest_service

**Decision:** Files are ingested one at a time in order. Each call uses
IngestRequest with source=file_path, source_type=SourceType(source_type), and the
converted metadata dict.

**Precondition:** Three files queued.

**Input:** Three FileDescriptors.

**Expected:**
- ingestion_service.ingest() called three times in order
- Each call uses the correct file_path and source_type
- path_to_id mapping populated for all three

**Rationale:** Sequential ingestion matches existing behavior and allows
per-file progress reporting.

### TEST-BIS-009: Metadata dict conversion: codes joined, version mapped to version_label

**Artifact:** Both callers convert parsed_metadata to flat dict
**Category:** batch_ingest_service

**Decision:** The metadata dict conversion joins codes as comma-separated string,
maps version to version_label key, and passes title, date, project, doc_type
as-is.

**Precondition:** File with parsed_metadata containing codes=["PV06", "CF-1"]
and version="v7".

**Input:** Single file with full metadata.

**Expected:**
- IngestRequest.metadata["codes"] == "PV06,CF-1"
- IngestRequest.metadata["version_label"] == "v7"
- IngestRequest.metadata["title"], ["date"], ["project"], ["doc_type"] set

**Rationale:** SAGE metadata values are strings. The codes list must be
serialized. The version/version_label key mismatch must be handled by the
service, not duplicated in callers.

### TEST-BIS-010: Per-file errors do not abort the batch

**Artifact:** TEST-APP-BE-027
**Category:** batch_ingest_service

**Decision:** If ingestion_service.ingest() raises for one file, the service
catches the exception, records the error, and continues with the next file.

**Precondition:** Batch of 3 files, file 2 raises an exception.

**Input:** Three files, mock ingestion_service raises on file 2.

**Expected:**
- Files 1 and 3 ingested successfully
- IngestSummary.error_count == 1
- IngestSummary.errors contains entry for file 2
- path_to_id contains entries for files 1 and 3 only

**Rationale:** Per-file error isolation is a critical behavior. Consolidating
it in the service ensures both callers get identical error handling.

### TEST-BIS-011: Each stored document counts by the outcome of its processing

**Artifact:** The batch summary's abstract counts and `pipeline_failures`
**Category:** batch_ingest_service

**Decision:** For each stored file, the `pipeline_status` its document came back
with decides the count: `abstraction_complete` increments abstracts_generated;
`abstraction_skipped` (no readable text, or abstraction is off) increments
abstracts_deferred; `failed` adds an entry to pipeline_failures. Any other
status, such as `abstraction_interrupted`, which the server takes up again, is
in none of the three.

**Precondition:** An ingestion service that returns one document of each status.

**Input:** Four files: generated, skipped, interrupted and failed.

**Expected:**
- IngestSummary.abstracts_generated == 1
- IngestSummary.abstracts_deferred == 1
- IngestSummary.pipeline_failures has one entry, with the failed file's
  position and name, its document id and the document's pipeline_error
- IngestSummary.docs_new == 4 and error_count == 0: a stored file is not in
  `errors`, so a caller does not send it again

**Rationale:** The vault's configuration says what was asked for, not what
happened. A failed document counted as an abstract reads as a clean batch.

---

## 5. Phase 3: Post-Ingest Edge Execution

### TEST-BIS-012: Edge plan resolved and executed after all files ingested

**Artifact:** Both callers call resolve_and_execute after ingestion loop
**Category:** batch_ingest_service

**Decision:** After all files are processed, the service builds the edge plan
and calls resolve_and_execute() with it, the ids of the documents this batch
stored (path_to_id, each id mapped to itself), graph_store,
graph_ops_service, and the vault's lifecycle transition table. The table is the
one the lifecycle service already built, not a second table built from the same
config, so the supersede transition cannot diverge between the batch path and
the explicit lifecycle path.

**Precondition:** Two versioned files forming a supersedes chain.

**Input:** Two files, infer_edges=True.

**Expected:**
- resolve_and_execute called with correct arguments
- IngestSummary.edges_created reflects Tier 1 edges
- IngestSummary.edges_staged reflects Tier 2 edges

**Rationale:** Both the plan and its execution depend on documents that exist.
They must run after all files are ingested.

### TEST-BIS-013: Edges dropped when referenced file failed ingestion

**Artifact:** the batch's edge plan holds no file that failed
**Category:** batch_ingest_service

**Decision:** A file that fails ingestion takes no part in inference. No edge is
planned for it, so none is dropped, and the other versions link to each other.
resolve_and_execute still drops an edge whose file is unresolved, for a plan a
direct caller builds.

**Precondition:** Three files forming a version chain.

**Input:** Files v1, v2 and v3; v2 raises during ingestion.

**Expected:**
- IngestSummary.errors names v2
- IngestSummary.edges_dropped == 0 and no edge warning
- v3 supersedes v1

**Rationale:** Every edge a batch plans has a document id on both ends, because
it is planned from stored documents.

---

## 6. Progress Callbacks

### TEST-BIS-014: on_file_start callback invoked before each file ingestion

**Artifact:** Router needs SSE "started" events per file
**Category:** batch_ingest_service

**Decision:** The service accepts an optional async callback
`on_file_start(index, total, filename)` called before each
ingestion_service.ingest() call.

**Precondition:** Callback provided.

**Input:** Two files.

**Expected:**
- Callback called twice with (0, 2, "file1.docx") and (1, 2, "file2.md")
- Callbacks called before the corresponding ingest calls

**Rationale:** The router needs to emit SSE "started" events. The MCP caller
can pass None or a no-op. Callbacks decouple delivery format from pipeline logic.

### TEST-BIS-015: on_file_done callback invoked after successful ingestion

**Artifact:** Router needs SSE "completed" events with document_id
**Category:** batch_ingest_service

**Decision:** The service accepts an optional async callback
`on_file_done(index, total, filename, document_id)` called after successful
ingestion.

**Precondition:** Callback provided, ingestion succeeds.

**Input:** Two files, both succeed.

**Expected:**
- Callback called twice with correct document_ids
- Callbacks called after the corresponding ingest calls

**Rationale:** The router needs document_id in completed events. Passing it
through the callback avoids the router needing to track ingestion results.

### TEST-BIS-016: on_file_error callback invoked on per-file failure

**Artifact:** Router needs SSE "failed" events with error message
**Category:** batch_ingest_service

**Decision:** The service accepts an optional async callback
`on_file_error(index, total, filename, error_message)` called when
ingestion raises an exception.

**Precondition:** Callback provided, file 2 fails.

**Input:** Three files, file 2 raises.

**Expected:**
- on_file_error called once with error message from the exception
- on_file_done called for files 1 and 3
- Batch continues after error callback

**Rationale:** Error callbacks let the router emit "failed" SSE events without
knowing about exception handling internals.

### TEST-BIS-017: Callbacks are optional (None accepted)

**Artifact:** MCP caller does not need progress events
**Category:** batch_ingest_service

**Decision:** All three callbacks default to None. When None, no callback
is invoked and no error occurs.

**Precondition:** No callbacks provided.

**Input:** Two files, one fails.

**Expected:**
- Ingestion proceeds normally
- No callback-related errors
- IngestSummary populated correctly

**Rationale:** The MCP caller returns a single JSON summary and does not need
per-file events. Optional callbacks avoid forcing a no-op implementation.

---

## 7. Caller Integration

### TEST-BIS-018: MCP bulk_ingest_document delegates to BatchIngestService

**Artifact:** Code review finding (duplicate logic elimination)
**Category:** integration

**Decision:** After refactoring, bulk_ingest_document in mcp_server.py constructs
FileDescriptors from its dict inputs, calls BatchIngestService.run(), and
serializes the IngestSummary to JSON.

**Precondition:** MCP server running.

**Input:** bulk_ingest_document tool call with 2 files and infer_edges=True.

**Expected:**
- Returns JSON with same structure as before refactoring
- documents_created, edges_created, edges_staged, etc. all present
- Behavior identical to pre-refactoring implementation

**Rationale:** The refactoring must be behavior-preserving. The MCP tool
becomes a thin adapter from dict -> FileDescriptor -> service -> JSON.

### TEST-BIS-019: Router ingest_endpoint delegates to BatchIngestService

**Artifact:** Code review finding (duplicate logic elimination)
**Category:** integration

**Decision:** After refactoring, ingest_endpoint in router.py constructs
FileDescriptors from its Pydantic models, provides SSE-emitting callbacks,
calls BatchIngestService.run(), and emits the summary SSE event from the
returned IngestSummary.

**Precondition:** Application backend running.

**Input:** POST /app/ingest with 2 files.

**Expected:**
- SSE stream with per-file progress events (from callbacks)
- Final summary event with same fields as before refactoring
- Behavior identical to pre-refactoring implementation

**Rationale:** The refactoring must be behavior-preserving. The router
becomes a thin adapter from Pydantic -> FileDescriptor -> service -> SSE.

### TEST-BIS-020: metadata_pending counts unconfirmed documents, not new+version

**Artifact:** Bug fix (post-ingest summary in CAS app)
**Category:** batch_ingest_service

**Decision:** `IngestSummary.metadata_pending` reflects the count of ingested
documents whose `metadata_confirmed` flag is False after the per-file pipeline
completes, not a blanket `docs_new + docs_version`. The previous behavior
overstated the review queue: in vaults with `metadata_extraction.review_required`
false, ingest auto-confirms metadata (CAS-ADR-015 / ME-008), so the Review tab
would show zero items while the Ingest results panel reported "N pending."
The summary counter is incremented per file from the IngestResult's document
state.

**Precondition:** Service instantiated.

**Input:** Three files. Mock `ingestion_service.ingest` to return:
- file 1: IngestResult with document.metadata_confirmed=False (pending review)
- file 2: IngestResult with document.metadata_confirmed=True (auto-confirmed)
- file 3: IngestResult with document.metadata_confirmed=False (pending review)

**Expected:**
- `summary.metadata_pending == 2`
- `summary.docs_new == 3` (unchanged)
- `to_dict()["metadata_pending"] == 2`

**Rationale:** The summary counter must agree with what the Review tab will
show. Otherwise users see contradictory information across screens (the
regression that motivated this fix).

### TEST-BIS-021: Batch-inferred supersession syncs predecessor chunk lifecycle

**Artifact:** Bug fix (batch supersede skipped the chunk-store lifecycle sync)
**Category:** batch_ingest_service

**Decision:** When Phase 3 edge execution applies the Tier-1 `supersedes`
lifecycle side effect to a predecessor document, it also syncs the new
`lifecycle_status` to the predecessor's chunks via
`ContentStore.update_chunk_metadata`, exactly as `LifecycleService` and the
atomic ingest path do after their document writes. Pre-filter pushdown
requires the chunk-level `lifecycle_status` column to stay aligned with the
document's current state; without the sync, chunks of superseded documents
remain visible to active-filtered search indefinitely. The sync is
best-effort: a failure is recorded in `edge_warnings` under
`chunk_lifecycle_sync_failed` and never fails the batch.

**Precondition:** Services wired with a real in-memory content store. An
active predecessor (v1) exists in the graph with chunks indexed as
`lifecycle_status="active"`; an active-filtered chunk search returns them
(positive control).

**Input:** One v2 file of the same chain, `infer_edges=True`, so version-chain
inference plans the supersede.

**Expected:**
- Predecessor document lands in the transition table's landing state
  (`archived` under the base lifecycle).
- Every predecessor chunk carries `lifecycle_status="archived"`.
- An active-filtered chunk search no longer returns the predecessor's chunks.
- `edge_warnings` is empty.

**Rationale:** The document store and the content store must agree on
lifecycle state after every supersede surface, not just the explicit
lifecycle path — otherwise superseded content keeps surfacing in
lifecycle-filtered retrieval until the next reprojection.

### TEST-BIS-022: Chain repair never commits a removal whose replacement failed to land

**Artifact:** Bug fix (batch supersede settlement made atomic; removals
reordered after adds)
**Category:** batch_ingest_service

**Decision:** Phase 3 commits each transition-carrying Tier-1 `supersedes`
add through the storage layer's atomic supersede primitive, under the same
per-predecessor lock the explicit lifecycle and single-document supersede
ingest paths take, so the edge and the lifecycle write land together or not
at all. Replacement adds are written before the removals they replace; a
repair group whose add is refused at settlement time or fails at write time
withholds its removals (`chain_repair_withheld`), so the graph never ends
holding fewer supersedes edges than it started with.

**Precondition:** A two-document chain (v3 supersedes v1, both active) whose
existing edge chain repair will re-route through an arriving v2. The store's
atomic supersede commit is made to fail for the v1 predecessor only.

**Input:** One v2 file of the same chain, `infer_edges=True`.

**Expected:**
- The pre-existing edge set is a subset of the post-run edge set (nothing
  severed); `edges_removed == 0` and the v3->v1 edge survives.
- `edge_warnings` carries both `edge_creation_failed` (the injected write
  failure — also the control that it fired) and `chain_repair_withheld`.
- The v1 predecessor keeps `lifecycle_status="active"`: the failed commit
  landed neither the edge nor the transition.

**Rationale:** The settlement-refusal half of this invariant already held;
a write-time failure previously left the chain shorter because removals
committed first. Ordering adds first and withholding on failure closes the
window without a wider transaction over the whole repair group.

### TEST-BIS-024: Error entries carry the file's position in the batch

**Artifact:** `_error_entry` in `sage/services/batch_ingest.py`; `BatchIngestFileError`
in `sage/models/schemas.py` and both OpenAPI specs
**Category:** batch_ingest_service

**Decision:** Every per-file error entry carries a required `file_index`, the
file's zero-based position in the batch — the same index the progress
callbacks and SSE `progress` events report. The entry's `filename` is the
staged basename and its `source_path` the caller's own spelling; for an
upload the caller's spelling is just the filename, so two same-named uploads
share both, and the position is the only field that tells their entries
apart. The builder is shared by the SSE upload leg and the MCP token leg, so
both carry the field.

**Precondition:** Batch of 3 files that all share a basename; files 1 and 3
raise, file 2 ingests. An `on_file_error` recorder captures the reported
indices.

**Input:** Three descriptors with identical basenames under distinct staging
directories, mock ingestion_service raises on files 1 and 3.

**Expected:**
- `IngestSummary.error_count == 2`
- `[e.file_index for e in errors] == [0, 2]`, equal to the indices the
  `on_file_error` callback reported
- Both entries carry the shared basename as `filename`

**Rationale:** Failures at positions 0 and 2 exclude an index taken from the
entry's ordinal among the errors (which would report `[0, 1]`) and a
constant. The shared-basename setup proves the position is doing the
discriminating work, not the filename.

### TEST-BIS-025: Error entries are the wire model both delivery legs share

**Artifact:** `_error_entry` and `IngestSummary.to_dict` in
`sage/services/batch_ingest.py`; `BatchIngestFileError` in
`sage/models/schemas.py` and both OpenAPI specs
**Category:** batch_ingest_service

**Decision:** `IngestSummary.errors` holds `BatchIngestFileError` models
rather than dicts shaped like them. The streaming leg validated its entries
when it built the summary event, while the non-streaming leg serialized
whatever the collection held; one typed builder gives both the same
contract, so an entry that is shaped wrongly is refused by the builder
rather than reaching one leg as a bad payload and the other as a raised
error. The field's annotation states the contract but does not enforce it --
`IngestSummary` is a plain dataclass -- so the builder is where the
enforcement lives. `to_dict` renders each entry through the shared wire
rendering, so the dict the non-streaming caller receives is unchanged: an
optional field the error does not have is absent, not null, and it is the
same shape the entry has when the model is rendered on its own.

**Precondition:** A two-file batch that fails twice -- once with a SAGEError
carrying a detail, once with a bare exception carrying neither code nor
detail.

**Input:** Two descriptors; mock ingestion_service raises
`VaultSourcePathRefusedError` on the first and `RuntimeError` on the second.

**Expected:**
- Every entry is a `BatchIngestFileError`
- `to_dict()["errors"]` equals the two literal dicts: the typed entry with
  `code` and `detail`, the bare one with neither key present
- The summary event's entries serialize to the same two dicts

**Rationale:** The two legs previously disagreed about who validated: the
SSE leg's `SummaryEvent` enforced the entry shape, and the MCP leg passed
the collection through untouched. The cross-leg equality is what pins that
they now agree, and equality against the literal dicts is what pins the
shape they agree on -- a serialization emitting the optional fields as null
would be self-consistent across both legs and still wrong.

### TEST-BIS-026: The runner refuses an absolute path the server did not stage

**Artifact:** `sage/services/batch_ingest.py` (`BatchIngestService.run`)
**Category:** batch_ingest_service

**Decision:** Where the caller and the server share no filesystem, `run`
raises `CallerFilesystemUnavailableError` if any descriptor names an absolute
path, under POSIX or Windows spelling, without `server_staged`. The default is
the refused one.

**Precondition:** The cloud profile; a batch pairing a staged file with an
unstaged absolute path, as a real run and as a dry run.

**Input:** `BatchIngestService.run` called directly.

**Expected:**
- The batch is refused whole: the staged file does not start either
- An uploaded batch and a redeemed transfer token still ingest
- A relative path still reads the vault's own file

**Rationale:** Per-file failures are collected into the summary, so a refusal
raised inside the loop would arrive as one entry's error after other files had
been stored.
