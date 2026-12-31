# SAGE Behavioral Tests

Tier 2 behavioral tests for the SAGE storage layer, lifecycle state machine,
ingestion pipeline, retrieval subsystem, graph operations, and utilities.

Each test encodes a design decision made during tier 2 specification (2026-04-05).
Tests are grouped by subsystem in implementation dependency order.

---

## 1. Graph Store Foundation

### TEST-SAGE-BH-001: Document ID format

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.id)
**Category:** identity
**Decision:** Doc ID = Hash(source_path + created_at) truncated to 8 hex + slugified title

**Precondition:** SAGE vault initialized.

**Input:** Ingest a document with source path `reports/2026-03-09_EXAMPLE_PV06_Claim_Set_v6_12.docx`.

**Expected:**
- `id` matches pattern `^[0-9a-f]{8}_[a-z0-9_]+$`
- Title fragment is lowercase, alphanumeric + underscores only
- Title fragment is derived from the document title (not the full filename)

**Rationale:** Human-readable IDs improve log inspection and debugging. The hash
component provides uniqueness; the slug provides quick visual identification.

### TEST-SAGE-BH-002: Document ID uniqueness -- different paths, same timestamp

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.id)
**Category:** identity
**Decision:** Hash inputs include source_path, so different paths produce different IDs.

**Precondition:** SAGE vault initialized.

**Input:** Ingest two documents at the same created_at timestamp from different paths:
- `reports/doc_a.docx`
- `reports/doc_b.docx`

**Expected:** The two documents have different `id` values.

**Rationale:** source_path is part of the hash input, ensuring uniqueness across
concurrent ingestions from different files.

### TEST-SAGE-BH-003: Document ID uniqueness -- same path, different timestamps

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.id)
**Category:** identity
**Decision:** Hash inputs include created_at, so the same path at different times produces different IDs.

**Precondition:** SAGE vault initialized.

**Input:** Ingest from `reports/doc_a.docx` at two different timestamps (simulating
re-ingestion of a changed file with `force: true`).

**Expected:** The two ingest operations produce different `id` values.

**Rationale:** created_at is part of the hash input. Note: `force: true` re-ingestion
reuses the existing ID (see TEST-SAGE-BH-019); this test covers the non-force case
where a genuinely new document record is created.

### TEST-SAGE-BH-004: RETIRED (was: SQLite WAL mode enabled at startup)

Covered SQLite-specific journal-mode PRAGMA introspection on the now-retired
embedded storage backend (CAS-ADR-042). The graph store's sole binding is
Postgres, which has no journal-mode concept; the test was removed rather than
ported. Concurrent-write behavior remains covered by TEST-SAGE-BH-005 below.

### TEST-SAGE-BH-005: Concurrent writes to different documents succeed

**Artifact:** SAGE graph store concurrency
**Category:** storage
**Decision:** Per-document locking allows concurrent writes to distinct documents.

**Precondition:** Two documents (doc_a, doc_b) ingested and active.

**Input:** Issue `update_metadata` on doc_a and doc_b concurrently (parallel async calls).

**Expected:** Both calls return 200. Neither blocks the other.

**Rationale:** Per-document locks allow maximum concurrency for independent operations.

### TEST-SAGE-BH-006: Concurrent writes to the same document serialize

**Artifact:** SAGE graph store concurrency
**Category:** storage
**Decision:** Per-document locking serializes writes to the same document.

**Precondition:** Document doc_a ingested and active.

**Input:** Issue two `set_lifecycle` calls on doc_a concurrently.

**Expected:** Both calls complete (one succeeds, the second either succeeds if the
transition is still valid after the first completes, or returns 409 if the first
transition changed the state). Neither call receives a raw SQLITE_BUSY error.

**Rationale:** Application-level per-document locking prevents database-level
contention from reaching callers.

### TEST-SAGE-BH-007: indexed_at is null before indexing completes

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.indexed_at)
**Category:** storage
**Decision:** indexed_at is nullable; null until indexing completes.

**Precondition:** SAGE vault initialized with abstraction enabled.

**Input:** Ingest a document. Immediately call `get_document` before indexing completes.

**Expected:**
- `pipeline_status` is `projection_complete` or `indexing_in_progress`
- `indexed_at` is `null`

**Rationale:** Nullable indexed_at is the cleanest semantic representation of
"not yet indexed." Avoids sentinel values.

### TEST-SAGE-BH-008: indexed_at populated after indexing completes

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.indexed_at)
**Category:** storage
**Decision:** indexed_at set when indexing completes, not updated by abstraction.

**Precondition:** Document ingested; wait for indexing to complete.

**Input:** Call `get_document` after pipeline reaches `indexing_complete`.

**Expected:**
- `indexed_at` is a valid ISO 8601 timestamp
- `indexed_at` does not change when pipeline advances to `abstraction_complete`

**Rationale:** indexed_at captures when content entered the content store,
independent of abstraction.

### TEST-SAGE-BH-137: PostgresGraphStore.close() is a dispatch barrier (post-close raise-on-use)

**Artifact:** `sage/storage/postgres/graph_store.py` (`PostgresGraphStore.close`, `_check_open`)
**Category:** storage, lifecycle, test-pattern
**Decision:** After `close()` returns, the dispatch boundary raises
`RuntimeError("PostgresGraphStore is closed")` for any subsequent operation.
Per CAS-ADR-036. The barrier is the primary signal; the pool-state idiom
(`store._pool.closed is True`) is the internal-state signal.

**Precondition:** Live `PostgresGraphStore` instance over an opened pool, with
at least one operation already dispatched.

**Input:**
1. Call `await store.close()`.
2. Dispatch any public operation, e.g. `await store.list_all_documents()`.
3. Call `await store.close()` a second time.

**Expected:**
- The first `close()` returns; the second `close()` is a no-op (idempotent,
  no error).
- The post-close dispatch raises `RuntimeError` matching `"closed"`.
- `store._pool.closed is True` (internal-state signal, retained for tests
  that document idempotency or detect resource-leak shapes distinct from
  the barrier itself).

**Rationale:** Pre-barrier, `close()` was a bookkeeping label with no
enforcement: nothing stopped a caller from dispatching through an already-
closed store. The barrier converts `close()` into an enforced terminator so
the post-close contract is verifiable from a single check, regardless of
which caller reaches it.

**Canonical test pattern.** Tests that need to assert close-state SHOULD use
the behavioural probe as the primary signal:

```python
with pytest.raises(RuntimeError, match="closed"):
    await store.list_all_documents()
```

Tests that assert "store is NOT closed" (e.g., reload-failure rollback
preserved the live store) SHOULD pair the internal-state check with a
successful dispatch probe:

```python
assert not store._pool.closed
docs = await store.list_all_documents()
assert isinstance(docs, list)
```

Internal-state-only assertions are retained where they document a specific
invariant the behavioural probe does not exercise — e.g., the
failure-cleanup tests in `tests/sage/test_initialize_services_cleanup.py`,
which guard against resource leaks that the barrier check alone would not
surface.


---

## 2. Access Control

SAGE holds no user registry. A write is attributed to the principal of the
validated credential (CAS-ADR-056), and admission is the credential's group
membership (CAS-ADR-044). TEST-SAGE-BH-009 to BH-011, which specified a
per-vault user registry, are retired with it; their ids are not reused.

### TEST-SAGE-BH-009a: A user is attributed by a key a rename leaves unchanged

**Artifact:** Write provenance on documents and edges
**Category:** access_control, provenance
**Decision:** A user principal is keyed `<tenant id>:<object id>`; the display
name is recorded beside it as a snapshot, never a key.

**Precondition:** An authenticating profile. One user writes a document, then
writes again after their preferred username changes.

**Expected:**
- `created_by` and `last_modified_by` are the same key
- `created_by_name` holds the first name, `last_modified_by_name` the second
- A `provenance` filter on the key returns the document; one on either name
  returns nothing

**Rationale:** A key taken from a mutable name splits one person's history
across two keys on a rename or a domain move.


---

## 3. Lifecycle State Machine

### TEST-SAGE-BH-012: Invalid transition returns 409 with valid_actions

**Artifact:** `sage/sage_core_api.openapi.yaml` (set_lifecycle, 409 response)
**Category:** lifecycle, error_semantics
**Decision:** 409 detail includes current_state, attempted_action, and valid_actions.

**Precondition:** Document in `archived` state.

**Input:** `set_lifecycle(action: "complete")`

**Expected:**
- HTTP 409
- `code: "invalid_lifecycle_transition"`
- `detail.current_state: "archived"`
- `detail.attempted_action: "complete"`
- `detail.valid_actions: ["reactivate"]`

**Rationale:** Discoverability: the error response tells callers what they can do
from the current state without requiring a separate lookup.

### TEST-SAGE-BH-013: valid_actions reflects domain-specific transitions

**Artifact:** `sage/sage_core_api.openapi.yaml` (set_lifecycle, 409 response)
**Category:** lifecycle, error_semantics
**Decision:** valid_actions is derived from the vault's full transition table,
including domain-specific transitions.

**Precondition:** Example Portfolio vault. Document in `active` state.

**Input:** `set_lifecycle(action: "nonexistent_action")`

**Expected:**
- HTTP 409 (or 400 for unknown action -- see note below)
- `detail.valid_actions` includes `["supersede", "complete", "archive", "file"]`
- The `file` action is Example Portfolio domain-specific

**Note:** If the action value itself is unknown (not in any transition table),
400 (invalid action value) is returned per the existing OpenAPI spec. If the action
is known but invalid from the current state, 409 is returned. This test should
use a known action that is invalid from the current state (e.g., `reactivate` on
an `active` document).

**Revised input:** `set_lifecycle(action: "reactivate")` on an `active` document.

**Expected:**
- HTTP 409
- `detail.valid_actions: ["supersede", "complete", "archive", "file"]`

**Rationale:** Domain-aware error responses require SAGE to consult the vault's
lifecycle configuration, not just the base transition table.

### TEST-SAGE-BH-014: Lifecycle transition allowed during pipeline, with warning

**Artifact:** `sage/sage_core_api.openapi.yaml` (set_lifecycle, 200 response)
**Category:** lifecycle, pipeline_coordination
**Decision:** Transitions succeed regardless of pipeline status; response includes
warnings when pipeline is non-terminal.

**Precondition:** Document with `pipeline_status: indexing_in_progress`.

**Input:** `set_lifecycle(action: "supersede", successor_id: <valid_id>)`

**Expected:**
- HTTP 200
- Document `lifecycle_status` is `archived`
- Document `pipeline_status` unchanged (`indexing_in_progress`)
- Response includes `warnings` array containing a message about the in-progress pipeline

**Rationale:** Lifecycle and pipeline are independent state dimensions. Blocking
transitions on pipeline status would prevent legitimate corrections (e.g.,
superseding a document that was ingested incorrectly).

### TEST-SAGE-BH-015: Lifecycle transition with no pipeline warning when terminal

**Artifact:** `sage/sage_core_api.openapi.yaml` (set_lifecycle, 200 response)
**Category:** lifecycle, pipeline_coordination
**Decision:** No warning when pipeline_status is terminal.

**Precondition:** Document with `pipeline_status: abstraction_complete`.

**Input:** `set_lifecycle(action: "archive")`

**Expected:**
- HTTP 200
- `warnings` is absent or empty array

**Rationale:** Warnings should only appear when there is genuinely something to warn about.

### TEST-SAGE-BH-016: Supersede requires existing successor_id

**Artifact:** `sage/sage_core_api.openapi.yaml` (set_lifecycle, supersede action)
**Category:** lifecycle, referential_integrity
**Decision:** Strict referential integrity: successor_id must resolve to an existing document.

**Precondition:** Document doc_old in `active` state.

**Input:** `set_lifecycle(action: "supersede", successor_id: "nonexistent_id")`

**Expected:**
- HTTP 404
- `code: "document_not_found"`
- `detail.document_id: "nonexistent_id"`

**Rationale:** Enforces ingest-then-supersede ordering. Prevents dangling supersedes
edges in the graph.

### TEST-SAGE-BH-017: Supersede creates supersedes edge

**Artifact:** `sage/sage_core_api.openapi.yaml` (set_lifecycle, supersede action)
**Category:** lifecycle, graph_side_effects
**Decision:** Supersede creates an edge from new_version to old document.

**Precondition:** doc_old (active), doc_new (active, already ingested).

**Input:** `set_lifecycle` on doc_old with `action: "supersede", successor_id: doc_new.id`

**Expected:**
- doc_old transitions to the supersede landing state (`archived` under the base lifecycle)
- A `supersedes` edge exists with `source_id: doc_new.id`, `target_id: doc_old.id`
- The edge has an auto-generated `id` field

**Rationale:** The supersedes edge direction (new -> old) allows traversal from
any document to its predecessors via outbound edges.


---

## 4. Ingestion Pipeline

### TEST-SAGE-BH-018: Duplicate content detection returns 409

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint)
**Category:** ingestion, duplicate_detection
**Decision:** Same source_path + same source_content_hash = 409 Conflict.

**Precondition:** Document A already ingested from `reports/doc_a.docx` with hash H.

**Input:** Ingest from `reports/doc_a.docx` with identical content (hash H), no force flag.

**Expected:**
- HTTP 409
- `code: "duplicate_content"`
- `detail.existing_document_id: <doc_A_id>`
- `detail.source_content_hash: H`

**Rationale:** Prevents accidental duplicate ingestion. Callers must explicitly
decide to re-ingest via the force flag.

### TEST-SAGE-BH-019: Force re-ingestion bypasses duplicate detection

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint, force flag)
**Category:** ingestion, duplicate_detection
**Decision:** force: true re-runs the full pipeline on the existing document record.

**Precondition:** Document A already ingested from `reports/doc_a.docx` with hash H.

**Input:** Ingest from `reports/doc_a.docx` with identical content, `force: true`.

**Expected:**
- HTTP 200 (not 201 -- existing record, re-processed)
- Document `id` is unchanged (same as doc_A)
- `pipeline_status` resets to `projection_complete`
- `projected_at` is updated to current time
- `adapter_version` reflects the current adapter version

**Rationale:** Provides a clean recovery path after pipeline failures without
creating duplicate document records.

### TEST-SAGE-BH-020: Failed pipeline quarantines document from retrieval

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, pipeline interaction)
**Category:** ingestion, retrieval_interaction
**Decision:** pipeline_status: failed = fully unusable until re-ingested.

**Precondition:** Document A with `pipeline_status: failed`.

**Input:** `discover(mode: "semantic", query: "test query")` where doc_A would
normally match.

**Expected:** doc_A does not appear in results.

**Rationale:** Strict quality gate. Documents with incomplete pipelines should
not pollute search results.

### TEST-SAGE-BH-021: Failed document excluded from deterministic retrieval

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, deterministic mode)
**Category:** ingestion, retrieval_interaction
**Decision:** All retrieval modes reject failed documents.

**Precondition:** Document A with `pipeline_status: failed`.

**Input:** `discover(mode: "deterministic", document_id: doc_A.id, heading_path: "Section 1")`

**Expected:**
- HTTP 422
- `code: "pipeline_incomplete"`

**Rationale:** Even deterministic extraction requires a valid projection. A failed
pipeline means the projection may be corrupt or incomplete.

### TEST-SAGE-BH-022: Failed document still visible via get_document

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document)
**Category:** ingestion
**Decision:** get_document returns the record regardless of pipeline status.

**Precondition:** Document A with `pipeline_status: failed`.

**Input:** `get_document(document_id: doc_A.id)`

**Expected:**
- HTTP 200
- `pipeline_status: "failed"`
- `pipeline_error` contains failure description

**Rationale:** Callers need to see the failure to diagnose and decide on recovery.

### TEST-SAGE-BH-023: Failed document does not satisfy preconditions

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_preconditions)
**Category:** ingestion, graph_interaction
**Decision:** Failed documents do not satisfy depends_on checks.

**Precondition:** doc_function depends_on doc_dependency. doc_dependency has
`pipeline_status: failed`.

**Input:** `check_preconditions(document_id: doc_function.id)`

**Expected:**
- `satisfied: false`
- Check for doc_dependency: `satisfied: false`, `actual: "failed (pipeline_incomplete)"`

**Rationale:** A quarantined document is not a reliable dependency.

### TEST-SAGE-BH-024: LLM failure during abstraction results in failed status

**Artifact:** SAGE ingestion pipeline, Stage 3
**Category:** ingestion, llm_interaction
**Decision:** LLM failure = pipeline_status: failed. Strict quality gate.

**Precondition:** Vault with `abstraction.enabled: true`. LLM endpoint unavailable
(simulated via mock or network block).

**Input:** Ingest a document.

**Expected:**
- Stage 1 (projection) and Stage 2 (indexing) complete normally
- Stage 3 (abstraction) fails due to LLM unavailability
- `pipeline_status: "failed"`
- `pipeline_error` describes the LLM failure
- `semantic_abstract: null`

**Rationale:** CAS-ADR-011 specifies graceful degradation, but the design decision
is that degradation is a configuration choice (abstraction.enabled: false), not a
runtime fallback. LLM failure is a genuine failure requiring re-ingestion.

### TEST-SAGE-BH-025: Abstraction disabled produces abstraction_skipped

**Artifact:** SAGE ingestion pipeline, Stage 3
**Category:** ingestion, configuration
**Decision:** abstraction_skipped is reserved for deliberate configuration, not runtime failure.

**Precondition:** Vault with `abstraction.enabled: false`.

**Input:** Ingest a document.

**Expected:**
- Stage 1 and Stage 2 complete normally
- `pipeline_status: "abstraction_skipped"`
- `semantic_abstract: null`
- Document is fully usable in all retrieval modes

**Rationale:** Distinguishes between "we chose not to generate abstracts" and
"we tried and failed."

### TEST-SAGE-BH-026: Pipeline stages run sequentially when the caller waits

**Artifact:** SAGE ingestion pipeline, sequential execution model
**Category:** ingestion, execution
**Decision:** With `wait_for_pipeline=True`, which bulk ingest uses, Stages 1-3
run sequentially within the `ingest()` call. The method returns only after all
stages complete (or fail), which caps peak memory during bulk ingest. A
single-document ingest returns earlier, on every surface (BH-130).

**Precondition:** SAGE vault initialized.

**Input:** Ingest a document and verify the returned result immediately.

**Expected:**
- Ingest returns with `pipeline_status: "abstraction_complete"`
- `indexed_at` is set (Stage 2 completed)
- `semantic_abstract` is set (Stage 3 completed)
- No background tasks are pending after the call returns

**Rationale:** Sequential execution ensures only one document's projection,
embeddings, and abstraction context reside in memory at a time, preventing
unbounded memory growth during bulk ingest. Throughput impact is acceptable
because Stage 3 (MLX inference) is the bottleneck and is inherently serial.


---

## 5. Retrieval

### TEST-SAGE-BH-027: Hybrid retrieval uses Reciprocal Rank Fusion

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, semantic mode)
**Category:** retrieval, fusion
**Decision:** Hybrid mode uses RRF: score = sum(1 / (k + rank)).

**Precondition:** Vault with multiple indexed documents. One document matches
well on vector similarity, another matches well on BM25 keyword match, a third
matches well on both.

**Input:** `discover(mode: "semantic", query: "test query", use_hybrid: true)`

**Expected:**
- Document matching both vector and BM25 ranks highest
- `relevance_score` reflects the RRF-computed score
- Results are ordered by RRF score descending

**Rationale:** RRF is rank-based, doesn't require score normalization across
heterogeneous retrieval systems.

### TEST-SAGE-BH-028: Non-hybrid retrieval uses pure vector scores

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, semantic mode)
**Category:** retrieval
**Decision:** use_hybrid: false returns pure vector similarity scores (override of
the default hybrid behavior).

**Precondition:** Vault with indexed documents.

**Input:** `discover(mode: "semantic", query: "test query", use_hybrid: false)`

**Expected:**
- `relevance_score` reflects vector distance/similarity
- No BM25 influence on ranking

**Rationale:** Default behavior is hybrid RRF; pure vector search is opt-in for
cases where only semantic similarity is desired.

### TEST-SAGE-BH-029: Deterministic retrieval uses prefix match on heading_path

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, deterministic mode)
**Category:** retrieval, deterministic
**Decision:** heading_path matches the specified heading and all children.

**Precondition:** Document with heading hierarchy:
```
Section 3 > Definitions
Section 3 > Definitions > Normalization
Section 3 > Definitions > Normalization > Overview
Section 3 > Definitions > Normalization > Rules
```

**Input:** `discover(mode: "deterministic", document_id: doc.id, heading_path: "Section 3 > Definitions > Normalization")`

**Expected:**
- Results include chunks from:
  - `Section 3 > Definitions > Normalization`
  - `Section 3 > Definitions > Normalization > Overview`
  - `Section 3 > Definitions > Normalization > Rules`
- Chunks are returned in document order (heading hierarchy order)
- `relevance_score` is null for all results

**Rationale:** Prefix match is the natural behavior for governed content transfer.
"Give me the Normalization section" means the section and everything under it.

### TEST-SAGE-BH-030: Deterministic retrieval with non-existent heading returns 404

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, deterministic mode)
**Category:** retrieval, error_semantics
**Decision:** Missing heading path returns 404.

**Precondition:** Document exists with known headings.

**Input:** `discover(mode: "deterministic", document_id: doc.id, heading_path: "Nonexistent > Section")`

**Expected:**
- HTTP 404
- `code: "heading_not_found"`

**Rationale:** Clear error for heading path resolution failures.


---

## 6. Graph Operations

### TEST-SAGE-BH-031: Duplicate edges are permitted

**Artifact:** `sage/sage_core_api.openapi.yaml` (link endpoint)
**Category:** graph
**Decision:** Multiple edges of the same type between the same documents are allowed.

**Precondition:** doc_a and doc_b both exist and active.

**Input:** Call `link(source_id: doc_a, target_id: doc_b, edge_type: "references",
rationale: "First rationale")` then call `link(source_id: doc_a, target_id: doc_b,
edge_type: "references", rationale: "Updated understanding")`.

**Expected:**
- Both calls return 201
- Each returned edge has a distinct `id` field
- Both edges exist in the graph store

**Rationale:** Models evolving understanding. Each edge captures a distinct decision
with its own rationale and timestamp.

### TEST-SAGE-BH-032: Edge records have auto-generated IDs

**Artifact:** `sage/sage_core_api.openapi.yaml` (Edge schema)
**Category:** graph
**Decision:** Edges have an auto-generated id field for unambiguous identity.

**Precondition:** Two documents exist.

**Input:** `link(source_id: doc_a, target_id: doc_b, edge_type: "references")`

**Expected:**
- Response includes `id` field on the Edge object
- `id` is a non-empty string

**Rationale:** Required for disambiguation when duplicate edges exist, and for
future edge-level operations (update, annotate).

### TEST-SAGE-BH-033: check_preconditions -- active satisfies dependency

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_preconditions)
**Category:** graph, lifecycle_interaction
**Decision:** Active and completed satisfy depends_on checks by default; a state's `satisfies_dependency` setting may extend or restrict the set.

**Precondition:** doc_function depends_on doc_dep. doc_dep is `active`.

**Input:** `check_preconditions(document_id: doc_function.id)`

**Expected:** `satisfied: true`, individual check: `satisfied: true`

**Rationale:** Active documents are current and available.

### TEST-SAGE-BH-034: check_preconditions -- completed satisfies dependency

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_preconditions)
**Category:** graph, lifecycle_interaction
**Decision:** Completed is a valid dependency state.

**Precondition:** doc_function depends_on doc_dep. doc_dep is `completed`.

**Input:** `check_preconditions(document_id: doc_function.id)`

**Expected:** `satisfied: true`

**Rationale:** Completed documents are finished work, fully available.

### TEST-SAGE-BH-035: check_preconditions -- archived does not satisfy

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_preconditions)
**Category:** graph, lifecycle_interaction
**Decision:** Archived documents are not in active use; they don't satisfy dependencies.

**Precondition:** doc_function depends_on doc_dep. doc_dep is `archived`.

**Input:** `check_preconditions(document_id: doc_function.id)`

**Expected:**
- `satisfied: false`
- Check `actual` field reports `archived`

**Rationale:** An archived document is no longer in active use (it may have been
superseded or simply retired). Callers should depend on the active replacement.

### TEST-SAGE-BH-036: check_preconditions -- filed does not satisfy (domain-specific)

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_preconditions)
**Category:** graph, lifecycle_interaction
**Decision:** By default only base states (active, completed) satisfy dependencies.
A domain-specific state satisfies only when the vault declares it with
`satisfies_dependency: true`; without the declaration the precondition checker
does not know it.

**Precondition:** Example Portfolio vault. doc_function depends_on doc_patent. doc_patent
is `filed`.

**Input:** `check_preconditions(document_id: doc_function.id)`

**Expected:**
- `satisfied: false`
- Check `actual` field reports `filed`

**Rationale:** SAGE stays domain-agnostic. Orchestrators bring domain knowledge.
An orchestrator can read the `actual` field, see "filed", and decide in its own
logic that this is acceptable.

### TEST-SAGE-BH-036a: check_preconditions -- each row names its target

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_preconditions, PreconditionCheck)
**Category:** graph, response_contract
**Decision:** Each check row carries the target's `title` and `doc_type` alongside
`target_id`, taken from the read the check already makes of each target. Both are
null when the vault does not hold the target. Where the target has been superseded
they describe its chain head (see TEST-SAGE-CR-054).

**Precondition:** doc_function depends_on doc_dep (title "Target Plan", doc_type
`plan`). Paired control: a depends_on target the vault does not hold. A third case
has a target whose pipeline failed.

**Input:** `check_preconditions(document_id: doc_function.id)`

**Expected:**
- Found target: `title: "Target Plan"`, `doc_type: "plan"`, other fields unchanged
- Missing target: `actual: "not found"`, `title: null`, `doc_type: null`, no error
- Failed-pipeline target: `actual: "failed (pipeline_incomplete)"`, title and doc_type populated
- One store read of the document plus one per target, no more

**Rationale:** Record bodies refer to their dependencies by title, so a row that
names only an id costs a caller one more read per target before it can report
the result in the terms its readers use.

### TEST-SAGE-BH-037: Traversal deduplicates by document with edge_counts map

**Artifact:** `sage/sage_core_api.openapi.yaml` (traverse endpoint)
**Category:** graph, traversal
**Decision:** Deduplication by target document; most recent edge shown; `edge_counts`
map (keyed by edge type) reports per-type totals. Replaces scalar `edge_count`.

**Precondition:** doc_a has 3 `references` edges to doc_b (created at t1, t2, t3).

**Input:** `traverse(start_id: doc_a.id, edge_type: "references", direction: "outbound")`

**Expected:**
- doc_b appears once in results
- The edge shown is the one created at t3 (most recent)
- `edge_counts: {"references": 3}`

**Rationale:** Compact results with the signal that duplicates exist. Per-type
breakdown gives callers actionable information about relationship density without
a second query. Prevents result explosion in dense graphs.


---

## 7. Utilities

### TEST-SAGE-BH-038: export_projection enforces path containment

**Artifact:** `sage/sage_core_api.openapi.yaml` (export_projection)
**Category:** utilities, security
**Decision:** output_path must resolve within the vault's storage_root.

**Precondition:** Vault with `storage_root: "/tmp/test_vault/sources"`. Document ingested.

**Input:** `export_projection(output_path: "../../etc/passwd")`

**Expected:**
- HTTP 400
- `code: "path_traversal_denied"`

**Rationale:** Standard path traversal protection. Prevents accidental writes
to arbitrary filesystem locations.

### TEST-SAGE-BH-039: export_projection allows valid relative paths

**Artifact:** `sage/sage_core_api.openapi.yaml` (export_projection)
**Category:** utilities, security
**Decision:** Relative paths within storage_root are permitted.

**Precondition:** Vault with `storage_root: "/tmp/test_vault/sources"`. Document ingested.

**Input:** `export_projection(output_path: "exports/doc_a.md")`

**Expected:**
- HTTP 200
- File written at `/tmp/test_vault/sources/exports/doc_a.md`

**Rationale:** Normal export workflow uses relative paths within the vault.

### TEST-SAGE-BH-040: export_projection rejects absolute paths outside vault

**Artifact:** `sage/sage_core_api.openapi.yaml` (export_projection)
**Category:** utilities, security
**Decision:** Absolute paths that don't start with storage_root are rejected.

**Precondition:** Vault with `storage_root: "/tmp/test_vault/sources"`.

**Input:** `export_projection(output_path: "/home/user/outside.md")`

**Expected:**
- HTTP 400
- `code: "path_traversal_denied"`

**Rationale:** Absolute paths bypassing the vault boundary are rejected
alongside relative traversal attacks.

### TEST-SAGE-BH-040a: export_projection refused without a caller-visible filesystem

**Artifact:** `sage/sage_core_api.openapi.yaml` (export_projection)
**Category:** utilities, deployment_profiles
**Decision:** The export writes into the server's own vault tree, which a caller
can read back only when it shares that filesystem. Where it does not (the cloud
profile), the export is refused before any read.

**Precondition:** The active profile does not expose the server's filesystem to
the caller. The named document does not exist.

**Input:** `export_projection(document_id: "nonexistent", output_path: "output.md")`

**Expected:**
- HTTP 501
- `code: "caller_filesystem_unavailable"`, `detail.operation: "export_projection"`
- Not `document_not_found`: the refusal precedes the read

**Rationale:** Under the cloud profile the vault roots are inert container paths
the vault-source store ignores; an export there would write a file nobody can
reach. Both request surfaces refuse on the same terms (CAS-ADR-052).

### TEST-SAGE-BH-040b: export_projection refuses the storage root as a target

**Artifact:** `sage/sage_core_api.openapi.yaml` (export_projection)
**Category:** utilities, security
**Decision:** The target must be a strict descendant of `storage_root`; the root
itself is a directory, never a file an export can write.

**Precondition:** Vault with `storage_root: "/tmp/test_vault/sources"`.

**Input:** `export_projection(output_path: ".")`

**Expected:**
- HTTP 400
- `code: "path_traversal_denied"`, `detail.output_path: "."`
- Nothing under the storage root is created or modified; a missing document
  still answers this refusal, not `document_not_found`

**Rationale:** The containment check admitted the root, and the write then
failed on the directory with an unmapped server error on both surfaces.

### TEST-SAGE-BH-040c: export_projection refuses a target that is not a file location

**Artifact:** `sage/sage_core_api.openapi.yaml` (export_projection)
**Category:** utilities
**Decision:** An export writes one file, so a target naming an existing directory,
or one whose path runs through an existing file, is refused before anything is
read or written, with `detail.reason` saying which.

**Precondition:** Vault with `storage_root: "/tmp/test_vault/sources"`, an
existing directory `exports/` and an existing file `notes.md` under it.

**Input:** `export_projection(output_path: "exports")`;
`export_projection(output_path: "notes.md/doc.md")`

**Expected:**
- HTTP 400
- `code: "output_path_invalid"`, `detail.output_path` the path as given, and
  `detail.reason` `"a directory sits at the target"` or
  `"a file sits where a parent directory is needed"`
- Nothing under the storage root is created or modified; a missing document
  still answers this refusal, not `document_not_found`
- `export_projection(output_path: "exports/doc.md")` still writes the file

**Rationale:** The write, or the creation of its parent directories, otherwise
failed with an unmapped server error on both surfaces.

### TEST-SAGE-BH-041: Retrieval assertions loaded from separate YAML file

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_vault_retrieval)
**Category:** utilities, configuration
**Decision:** Retrieval health assertions are defined in a per-vault YAML file,
referenced from vault config.

**Precondition:** Vault config includes `retrieval_health.assertions_file: "retrieval_assertions.yaml"`.
The file exists with valid assertions.

**Input:** `eval_retrieval()`

**Expected:**
- Assertions are loaded from the referenced file
- Results contain pass/fail per assertion
- Overall `passed` reflects whether all assertions passed

**Rationale:** Assertions as a separate file keeps vault config concise and
allows assertion maintenance independent of vault configuration.

### TEST-SAGE-BH-042: Missing assertions file returns error

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_vault_retrieval)
**Category:** utilities, error_semantics
**Decision:** Missing or malformed assertions file produces a clear error.

**Precondition:** Vault config references a nonexistent assertions file.

**Input:** `eval_retrieval()`

**Expected:**
- HTTP 404 with `code: "assertions_file_not_found"` (HTTP 400 with
  `"assertions_file_invalid"` for malformed)

**Rationale:** Clear error for operational misconfiguration.

### TEST-SAGE-BH-041a: Assertions file read through the vault-source store

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_vault_retrieval)
**Category:** utilities, deployment_profiles
**Decision:** The assertions file is named by a storage-root-relative path and
read through the active vault-source store, addressed as a document's
`source_path` is (CAS-ADR-043). The same configuration reaches the file on the
local tree under the filesystem binding and in the vault's document-store folder
under the document-store binding, so both request surfaces behave alike under
both profiles (CAS-ADR-052).

**Precondition:** Vault config names `retrieval_assertions.yaml`; the file is
held only where the selected binding keeps sources -- for the document-store
binding, in the store and not on the local tree.

**Input:** `eval_retrieval()`, and `verify_vault_retrieval` on both surfaces.

**Expected:**
- The report is produced from the store-held file under either binding.
- The MCP tool and the REST route return equal reports.

**Rationale:** Under the cloud profile the storage root is inert local disk; a
local read could never find the file whatever the vault held.

### TEST-SAGE-BH-042a: Store-read refusals are typed on either binding

**Artifact:** `sage/sage_core_api.openapi.yaml` (verify_vault_retrieval)
**Category:** utilities, error_semantics
**Decision:** A store-read keeps the operation's refusals typed and identical
across bindings.

**Expected:**
- A file absent from the store: HTTP 404 `assertions_file_not_found` on both
  bindings and both surfaces, never a store refusal.
- A path leaving the storage root: HTTP 400 `assertions_file_invalid`, refused
  before the store is consulted.
- Malformed YAML read from the store: HTTP 400 `assertions_file_invalid`.
- The store declining the read: HTTP 502 `vault_source_store_refused` (or 503
  `vault_source_store_unavailable` when transient), naming the read.

**Rationale:** The caller's remedy differs for each; a missing file reported as
a store refusal would send the operator to the store instead of the config.


### TEST-SAGE-BH-043: refresh_views generates by_doc_type and by_lifecycle directories

**Artifact:** `sage/sage_core_api.openapi.yaml` (refresh_views)
**Category:** utilities, filesystem
**Decision:** Both view dimensions (doc_type and lifecycle_status) are always
generated. Output location is `{storage_root}/views/by_doc_type/` and
`{storage_root}/views/by_lifecycle/`.

**Precondition:** Vault with three documents:
- doc_a: `doc_type: "report"`, `lifecycle_status: "active"`
- doc_b: `doc_type: "report"`, `lifecycle_status: "archived"`
- doc_c: `doc_type: "glossary"`, `lifecycle_status: "active"`

**Input:** `refresh_views()`

**Expected:**
- HTTP 200
- `views_generated` >= 3 (at least: `by_doc_type/report`, `by_doc_type/glossary`,
  `by_lifecycle/active`)
- Directory `{storage_root}/views/by_doc_type/report/` exists with symlinks to
  doc_a and doc_b source files
- Directory `{storage_root}/views/by_doc_type/glossary/` exists with symlink to
  doc_c source file
- Directory `{storage_root}/views/by_lifecycle/active/` exists with symlinks to
  doc_a and doc_c source files
- Directory `{storage_root}/views/by_lifecycle/archived/` exists with symlink to
  doc_b source file

**Rationale:** Both dimensions are cheap to generate and useful for different
browsing patterns. No configuration needed for what is always a small number
of directories.

### TEST-SAGE-BH-044: Symlinks point to original source files

**Artifact:** `sage/sage_core_api.openapi.yaml` (refresh_views)
**Category:** utilities, filesystem
**Decision:** Symlinks target the original source files at
`{storage_root}/{source_path}`.

**Precondition:** Document ingested from `reports/claim_set.docx`.

**Input:** `refresh_views()`

**Expected:**
- Symlink in `views/by_doc_type/{doc_type}/` resolves to
  `{storage_root}/reports/claim_set.docx`
- Symlink target is a relative path (not absolute) to remain valid if the
  vault root is moved
- Symlink name is the original filename (`claim_set.docx`)

**Rationale:** Humans browsing the filesystem want to open the original file,
not the structured projection. Relative symlink targets survive vault relocation.

### TEST-SAGE-BH-045: refresh_views performs full regeneration

**Artifact:** `sage/sage_core_api.openapi.yaml` (refresh_views)
**Category:** utilities, filesystem
**Decision:** Full regeneration: the `views/` directory is wiped and rebuilt
from current graph state on each call.

**Precondition:** Document doc_a initially `active`. Run `refresh_views()`.
Then `set_lifecycle(action: "archive")` on doc_a.

**Input:** `refresh_views()` (second call, after lifecycle change)

**Expected:**
- `views/by_lifecycle/active/` no longer contains a symlink to doc_a
- `views/by_lifecycle/archived/` contains a symlink to doc_a
- No stale symlinks remain from the previous generation

**Rationale:** Full regeneration is the simplest correct approach. The endpoint
description says "regenerate," not "update." The number of documents in a
personal vault makes incremental updates unnecessary.

### TEST-SAGE-BH-046: Failed-pipeline documents appear in views

**Artifact:** `sage/sage_core_api.openapi.yaml` (refresh_views)
**Category:** utilities, filesystem, pipeline_interaction
**Decision:** Views reflect graph state, not retrieval eligibility. Documents
with failed pipelines appear in views like any other document.

**Precondition:** Document doc_a with `pipeline_status: failed`,
`lifecycle_status: active`, `doc_type: "report"`.

**Input:** `refresh_views()`

**Expected:**
- Symlink to doc_a appears in `views/by_lifecycle/active/`
- Symlink to doc_a appears in `views/by_doc_type/report/`

**Rationale:** The filesystem view is for human browsing, not retrieval. A human
might want to find a failed document precisely to diagnose the failure. Hiding
quarantined documents from the filesystem would be inconsistent with
`get_document` returning them (BH-022).

### TEST-SAGE-BH-047: Empty doc_type or lifecycle status produces no directory

**Artifact:** `sage/sage_core_api.openapi.yaml` (refresh_views)
**Category:** utilities, filesystem
**Decision:** Only create subdirectories that contain at least one symlink.
`views_generated` counts the number of subdirectories created.

**Precondition:** Vault with one document: `doc_type: "report"`,
`lifecycle_status: "active"`.

**Input:** `refresh_views()`

**Expected:**
- `views/by_doc_type/report/` exists (one symlink)
- `views/by_lifecycle/active/` exists (one symlink)
- No other subdirectories under `by_doc_type/` or `by_lifecycle/`
- `views_generated: 2`

**Rationale:** Empty directories are clutter. The view count gives the caller
a quick signal of vault shape without listing directory contents.

### TEST-SAGE-BH-048: Documents with null doc_type excluded from by_doc_type view

**Artifact:** `sage/sage_core_api.openapi.yaml` (refresh_views)
**Category:** utilities, filesystem
**Decision:** Documents without a doc_type assignment are not represented in
the `by_doc_type/` view. They still appear in the `by_lifecycle/` view.

**Precondition:** Document doc_a with `doc_type: null`, `lifecycle_status: "active"`.

**Input:** `refresh_views()`

**Expected:**
- `views/by_doc_type/` has no subdirectory containing a symlink to doc_a
- `views/by_lifecycle/active/` contains a symlink to doc_a

**Rationale:** A null doc_type means the document has not been classified.
Creating a `by_doc_type/null/` or `by_doc_type/unclassified/` directory
would be misleading. The lifecycle view always has a value (documents enter
the vault as `active`), so it is always complete.

### TEST-SAGE-BH-048a: refresh_views refused without a caller-visible filesystem

**Artifact:** `sage/sage_core_api.openapi.yaml` (recompute_views)
**Category:** utilities, deployment_profiles
**Decision:** The views are symlink trees in the server's own vault tree, which
a caller can browse only when it shares that filesystem. Where it does not (the
cloud profile), the regeneration is refused before the existing views are
touched.

**Precondition:** The active profile does not expose the server's filesystem to
the caller. A `views/` directory already exists under the storage root.

**Input:** `refresh_views()`

**Expected:**
- HTTP 501
- `code: "caller_filesystem_unavailable"`, `detail.operation: "recompute_views"`
- The existing `views/` directory is unchanged: the refusal precedes the wipe

**Rationale:** Under the cloud profile the vault roots are inert container paths
the vault-source store ignores; views generated there would report success while
producing nothing a caller can browse. `search` in catalog mode enumerates the
same buckets through the request. Both request surfaces refuse on the same terms
(CAS-ADR-052).

---

## 9. Source File Provenance

### TEST-SAGE-BH-049: New document ingestion sets source_modified_at from file mtime

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.source_modified_at)
**Category:** ingestion, provenance
**Decision:** The markdown adapter extracts `st_mtime` from the source file
and passes it through `ProjectionResult.metadata`. The ingestion service
parses it and stores it as `source_modified_at` on the Document.

**Precondition:** SAGE vault initialized. Source file exists with a known
modification time (set via `os.utime` for determinism).

**Input:** `ingest(source="test.md", source_type="markdown")`

**Expected:**
- `doc.source_modified_at` is not None
- `doc.source_modified_at` is a timezone-aware datetime (UTC)
- `doc.source_modified_at` matches the file's `st_mtime` (within 1-second tolerance)

**Rationale:** The source file's modification timestamp is a vital provenance
signal for graph ordering and retrieval relevance. Ingestion time (`created_at`)
is an operational detail; `source_modified_at` reflects when the content was
last changed at its origin.

### TEST-SAGE-BH-050: Force re-ingestion updates source_modified_at

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.source_modified_at)
**Category:** ingestion, provenance
**Decision:** On force re-ingestion, `source_modified_at` is updated to the
file's current `st_mtime`, even if the content hash is unchanged.

**Precondition:** Document already ingested. Source file touched (mtime updated)
but content unchanged.

**Input:** `ingest(source="test.md", source_type="markdown", force=True)`

**Expected:**
- `doc.source_modified_at` reflects the file's new mtime
- `doc.source_modified_at` differs from the original ingestion's value
- `doc.created_at` is unchanged (still the original SAGE ingestion time)

**Rationale:** Force re-ingestion is a recovery mechanism. The file's mtime
may have changed (e.g., after a restore or copy), and the document record
should reflect the current state of the source.

### TEST-SAGE-BH-051: source_modified_at round-trips through graph store

**Artifact:** `sage/storage/postgres/graph_store.py` (insert_document, get_document)
**Category:** graph_store, serialization
**Decision:** `source_modified_at` is serialized as ISO 8601 text in Postgres
and deserialized back to a datetime on retrieval, following the same pattern
as `projected_at` and `indexed_at`.

**Precondition:** SAGE vault initialized.

**Input:** Insert a Document with `source_modified_at` set to a known datetime.
Retrieve it via `get_document`.

**Expected:**
- Retrieved `doc.source_modified_at` equals the original value
- The value is a timezone-aware datetime

**Rationale:** Nullable datetime fields must survive the Postgres TEXT round-trip.
This test guards the serialization and deserialization paths.

### TEST-SAGE-BH-052: created_at remains SAGE ingestion time, distinct from source_modified_at

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.created_at, Document.source_modified_at)
**Category:** ingestion, provenance
**Decision:** `created_at` records when SAGE first processed the document.
`source_modified_at` records the source file's filesystem mtime. The two
fields serve different purposes and are set independently.

**Precondition:** Source file with mtime set to a date well in the past
(e.g., 2020-01-01).

**Input:** `ingest(source="old_file.md", source_type="markdown")`

**Expected:**
- `doc.created_at` is close to the current time (within 5 seconds)
- `doc.source_modified_at` matches the file's old mtime
- `doc.created_at != doc.source_modified_at`

**Rationale:** `created_at` as ingestion timestamp is useful for debugging
batch import issues. `source_modified_at` is the provenance signal for
content chronology. Conflating the two would lose one of those signals.


---

## 10. External Source Imports

These tests cover the rule that ingestion of a file located outside the
vault's `storage_root` copies the file verbatim into `{storage_root}/imports/`
so the vault remains self-contained. Files already inside `storage_root` are
ingested in place, except one that a document made from other bytes names, which
is copied (BH-202). Specifications backfilled 2026-04-25 from the pytest
implementations in `tests/sage/test_ingestion.py` (originally delivered
2026-04-06 as commit 5cd10d8).

### TEST-SAGE-BH-053: External file is copied verbatim to imports/ subdirectory

**Artifact:** `sage/services/ingestion.py` (external file import); commit
5cd10d8 (2026-04-06)
**Category:** ingestion

**Decision:** When the source path resolves outside the vault's
`storage_root`, ingestion copies the file verbatim into
`{storage_root}/imports/`. The original bytes are preserved exactly; no
adapter transformation is applied to the imported file at the filesystem
level.

**Precondition:** Vault initialized. Source file lives in a directory
outside `storage_root` (e.g., a Cowork session upload directory).

**Input:** `ingest(source="<absolute path outside storage_root>", source_type="markdown")`

**Expected:**
- Ingestion succeeds with `is_new=true`.
- A file exists at `{storage_root}/imports/<original-filename>`.
- The imported file's bytes match the original source file exactly.

**Rationale:** A vault must be self-contained for portability and for the
SAGE invariant that the vault is the system of record. External-path
ingestion that left the source in place would leave dangling references
the moment the external location moved or was cleared.

### TEST-SAGE-BH-054: Imported file source_path records vault-relative path

**Artifact:** `sage/services/ingestion.py` (external file import); commit
5cd10d8 (2026-04-06)
**Category:** ingestion

**Decision:** After import, the document record's `source_path` is the
vault-relative path (`imports/<filename>`), not the original absolute path.
All downstream consumers see the document as if it had always been in the
vault.

**Precondition:** Vault initialized. Source file outside `storage_root`.

**Input:** `ingest(source="<absolute external path>", source_type="markdown")`

**Expected:**
- `doc.source_path == "imports/<filename>"`.

**Rationale:** Storing the absolute external path would couple the document
record to the host filesystem layout at ingestion time and break vault
relocation. The vault-relative path is stable and portable.

### TEST-SAGE-BH-055: Name collision on import appends 8-char content hash

**Artifact:** `sage/services/ingestion.py` (external file import); commit
5cd10d8 (2026-04-06)
**Category:** ingestion

**Decision:** When `imports/` already contains a file with the same name
but different content, the new file is written with an 8-character content
hash inserted before the extension (`<stem>_<8-char-hash>.<ext>`). The
existing file is left untouched.

**Precondition:** `{storage_root}/imports/report.md` already exists with
some content. A second external file named `report.md` with different
content is being ingested.

**Input:** `ingest(source="<external>/report.md", source_type="markdown")`

**Expected:**
- `doc.source_path` matches `imports/report_<8-char-hash>.md`.
- The disambiguated file exists in `imports/` and contains the new content.
- The pre-existing `imports/report.md` is unchanged.

**Rationale:** Filename collisions are a normal occurrence when multiple
external batches contribute documents. Hash-suffixing on content
disambiguates without overwriting prior imports and yields a stable name
for identical content (the pure-dedup case is handled separately by the
ingestion deduplication path).

### TEST-SAGE-BH-056: File already inside storage_root is not copied

**Artifact:** `sage/services/ingestion.py` (in-vault ingestion path);
commit 5cd10d8 (2026-04-06)
**Category:** ingestion

**Decision:** If the source path already lies inside `storage_root`, the
file is ingested in place. No copy is made and the `imports/` directory is
not created or touched.

**Precondition:** A file exists at `{storage_root}/reports/internal.md`.

**Input:** `ingest(source="reports/internal.md", source_type="markdown")`

**Expected:**
- `doc.source_path == "reports/internal.md"` (the original relative path).
- `{storage_root}/imports/` does not exist (or remains untouched).

**Rationale:** The import-on-ingest behavior is specifically for
external-path inputs. Copying in-vault files would duplicate storage and
break the user's organizational layout.

### TEST-SAGE-BH-057: imports/ directory is created on demand

**Artifact:** `sage/services/ingestion.py` (external file import); commit
5cd10d8 (2026-04-06)
**Category:** ingestion

**Decision:** The `imports/` subdirectory under `storage_root` is created
automatically on the first external-file import. It does not need to
pre-exist in the vault layout.

**Precondition:** Vault initialized; `{storage_root}/imports/` does not
exist. External source file ready for ingest.

**Input:** `ingest(source="<external>/fresh.md", source_type="markdown")`

**Expected:**
- `{storage_root}/imports/` exists after ingestion.
- The imported file is present at `imports/fresh.md`.

**Rationale:** Lazy creation keeps fresh vaults clean of empty directories
until they have a reason to exist. Operators do not need to remember to
create `imports/` as part of vault provisioning.


---

## Schema Changes Required

These design decisions require modifications to the Formal Substrate:

1. **Document.indexed_at** -- change from required to nullable (remove from `required` list, add `nullable: true`).
2. **Document.pipeline_error** -- add nullable string field. Populated when `pipeline_status: failed`.
3. **Edge.id** -- add required string field, auto-generated at creation.
4. **TraversalNode.edge_count** -- add integer field (default: 1).
5. **IngestRequest.force** -- add boolean field (default: false).
6. **set_lifecycle 200 response** -- add optional `warnings` array of strings.
7. **Vault config** -- add `retrieval_health.assertions_file` optional string field.
8. **PipelineStatus enum** -- no change needed; `abstraction_skipped` semantics are clarified
   by test assertions but the enum value is unchanged.
9. **Document.source_modified_at** -- add nullable date-time field. Source file mtime extracted by adapter at ingestion.
10. **Document.document_date** -- add nullable string field (YYYY-MM-DD format). Authoritative content date derived from filename or source_modified_at fallback.


---

## Search and Retrieval: Title Indexing and Keyword Mode

### TEST-SAGE-BH-058: Document identity signals indexed in chunk content for search

**Artifact:** Search bug report (2026-04-09): keyword search for "PV07" found
workflow documents referencing the term in body text but missed the actual PV07
report drafts. The PV07 documents had titles like "ClinicalNormalization"
(extracted from first heading) while "PV07" appeared only in the source
filename and tags.

**Category:** ingestion / retrieval

**Decision:** Document-level text lives on a retrieval surface of its own,
indexed for both the vector and the keyword arm and queried alongside the
passage surface (CAS-ADR-049 Decision 2). A document's identity is therefore
discoverable without any passage carrying it, and without a separate metadata
search path.

Which identity signals *admit* a document is governed by provenance
(CAS-ADR-049 Decision 4). The title and the tags are authored and satisfy a
match. The source filename is incidental to how the document arrived: it ranks
and orients, and never admits. That is a deliberate narrowing of this test's
original decision, which built a "search preamble" from the title, filename
stem and tags and prepended it to the first chunk -- an arrangement Decision 1
abolished by confining the passage surface to authored passages.

**Precondition:** A document with title "ClinicalNormalization", source_path
containing "PV07", and tags including "PV07". No passage carries "PV07".

**Input:** `discover(mode="semantic", query="PV07", use_hybrid=True)`

**Expected:**
- The document appears in search results, through its document surface, which
  carries the authored tag.
- The hit is a document-level one: it carries no excerpt and no heading path,
  and reports `matched_chunk_count` of `0`.
- A document whose only carrier of the term is the source filename does **not**
  appear (see TEST-SAGE-BH-058b below).

**Rationale:** Document identity lives in more than one place -- the title
(from content) and the tags/codes (from the filename parser) -- and relying
solely on body content misses documents whose identifying codes appear in
neither. The filename is where identity is *observed* rather than where it is
*authored*, so it informs ranking without making a document match.


### TEST-SAGE-BH-058b: A filename does not admit a document

**Artifact:** `sage/storage/postgres/graph_store.py` (search_metadata),
`sage/services/retrieval.py` (_boost_metadata_matches)
**Category:** retrieval

**Decision:** The provenance rule binds every path into a caller's result set,
not the content store's matching alone (CAS-ADR-049 Decision 4). The
service-layer metadata boost is such a path, so it admits on authored metadata
-- the title and the tags -- and never on the source path.

**Precondition:** Two documents whose title and tags both exclude the code
`QV77`. One carries it in its source_path; the other carries it in its title.
No passage of either carries it.

**Input:** `discover(mode="keyword", query="QV77")`

**Expected:**
- The title-carrying document appears.
- The source-path-carrying document does not.

**Rationale:** Filenames in a large corpus routinely embed the originating
system's identifiers, so admitting on the source path makes a bare identifier
return every record that passed through that system -- results a caller cannot
distinguish from documents that discuss it.


### TEST-SAGE-BH-059: Keyword-only retrieval mode uses BM25 without embedding

**Artifact:** Search bug report (2026-04-09): the frontend offered a "Keyword"
search mode that was never dispatched to the backend.

**Category:** retrieval

**Decision:** A new `keyword` retrieval mode runs BM25-only search. It does
not require a query embedding, making it faster and more predictable for exact
term matches.

**Precondition:** Two indexed documents. One contains the query term; the
other does not.

**Input:** `discover(mode="keyword", query="PV07")`

**Expected:**
- Returns only the document whose chunk content contains the query term.
- No embedding call is made (pure BM25).
- Response mode is `keyword`.

**Rationale:** Users selecting "Keyword" in the UI expect exact term matching.
Routing keyword mode through the semantic pipeline adds latency (embedding)
and noise (vector similarity to unrelated content).


### TEST-SAGE-BH-060: Keyword mode requires query field

**Category:** retrieval

**Precondition:** None.

**Input:** `discover(mode="keyword")` (no query)

**Expected:** Raises `MissingFieldError` for the `query` field.

**Rationale:** Keyword search without a query is meaningless.


### TEST-SAGE-BH-061: Keyword mode excludes failed-pipeline documents

**Category:** retrieval

**Decision:** Pipeline gating (BH-020) applies uniformly to all retrieval
modes, including the new keyword mode.

**Precondition:** A failed-pipeline document with chunk content matching the
query term.

**Input:** `discover(mode="keyword", query="matching term")`

**Expected:** The failed-pipeline document does not appear in results.

**Rationale:** Consistency. Failed-pipeline documents are quarantined from
all retrieval modes, not just semantic.


---

## Document Date Metadata

### TEST-SAGE-BH-062: Ingestion with filename date sets document_date from metadata

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.document_date)
**Category:** ingestion, provenance

**Decision:** When the caller supplies a `date` key in IngestRequest.metadata
(populated by the filename parser from a YYYY-MM-DD pattern in the filename),
the ingestion service stores it as `document_date` on the Document. This is
the authoritative content date, distinct from `source_modified_at` (filesystem
timestamp) and `created_at` (SAGE ingestion timestamp).

**Precondition:** SAGE vault initialized. Source file exists.

**Input:** `ingest(source="test.md", source_type="markdown", metadata={"date": "2026-04-10"})`

**Expected:**
- `doc.document_date == "2026-04-10"`
- `doc.source_modified_at` is set independently from the file's mtime
- `doc.document_date != doc.source_modified_at.date().isoformat()` (unless
  they happen to coincide)

**Rationale:** Filenames often encode the document's authoring or effective
date (e.g., `2026-04-10_EXAMPLE_PV07_checklist_v1.md`). This date is a stronger
provenance signal than the filesystem mtime, which can change from file
copies, restores, or cloud sync operations. Storing it as a dedicated field
preserves both signals without conflation.


### TEST-SAGE-BH-063: Ingestion without filename date falls back to source_modified_at date

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.document_date)
**Category:** ingestion, provenance

**Decision:** When no `date` key is present in IngestRequest.metadata, the
ingestion service derives `document_date` from the date portion of
`source_modified_at` (YYYY-MM-DD). This ensures every file-sourced document
has a document_date.

**Precondition:** SAGE vault initialized. Source file exists with a known
modification time (set via `os.utime` for determinism, e.g., 2025-06-15).

**Input:** `ingest(source="EXAMPLE_PV07_checklist_v1.md", source_type="markdown")`
(no `date` key in metadata)

**Expected:**
- `doc.document_date == "2025-06-15"` (date portion of source_modified_at)
- `doc.source_modified_at` is set to the file's full mtime datetime

**Rationale:** Files without date codes in their filename still have a
meaningful content date: the last time the source file was modified. Using
the date portion of source_modified_at as fallback ensures document_date
is populated for all file-sourced documents, supporting chronological
sorting and display without requiring filename conventions.


### TEST-SAGE-BH-064: Ingestion with no filename date and no source_modified_at leaves document_date null

**Artifact:** `sage/sage_core_api.openapi.yaml` (Document.document_date)
**Category:** ingestion, provenance

**Decision:** When neither a filename date nor source_modified_at is
available, document_date remains null. This covers non-file sources or
adapters that do not provide filesystem metadata.

**Precondition:** SAGE vault initialized. Stub adapter that returns no
`source_modified_at` in ProjectionResult.metadata.

**Input:** `ingest(source="api_content", source_type="markdown")` with no `date`
in metadata and adapter providing no source_modified_at.

**Expected:**
- `doc.document_date is None`
- `doc.source_modified_at is None`

**Rationale:** Null is a valid state. Forcing a synthetic date (e.g.,
created_at) would conflate SAGE operational timestamps with content
provenance. Better to leave it null and let the UI indicate "unknown."


### TEST-SAGE-BH-065: document_date round-trips through graph store

**Artifact:** `sage/storage/postgres/graph_store.py` (insert_document, get_document)
**Category:** graph_store, serialization

**Decision:** `document_date` is stored as a TEXT column in Postgres containing
a YYYY-MM-DD string. Unlike datetime fields (source_modified_at, created_at),
no ISO 8601 datetime parsing is needed -- it is a pure date string.

**Precondition:** SAGE vault initialized.

**Input:** Insert a Document with `document_date="2026-04-10"`. Retrieve it
via `get_document`.

**Expected:**
- Retrieved `doc.document_date == "2026-04-10"`
- The value is a string, not a datetime object

**Rationale:** document_date has no time component. Storing it as a date
string avoids unnecessary datetime parsing and timezone considerations. The
round-trip test guards the Postgres TEXT serialization path for this field,
following the same pattern as BH-051 for source_modified_at.

### TEST-SAGE-BH-066: Hash-only duplicate detection across different paths

**Artifact:** `sage/services/ingestion.py` (ingest method)
**Category:** ingestion, duplicate_detection
**Decision:** Same content hash at a different source_path is also a duplicate.

**Precondition:** Document A ingested from `reports/doc_a.docx` with hash H.

**Input:** Ingest from `reports/subfolder/doc_a_copy.docx` with identical
content (hash H), no force flag.

**Expected:**
- DuplicateContentError raised (HTTP 409)
- `code: "duplicate_content"`
- `detail.existing_document_id: <doc_A_id>`
- `detail.source_content_hash: H`

**Rationale:** Content-identical files at different paths are common in messy
real-world file systems (renamed copies, files moved between folders). Admitting
a second copy creates unwanted duplicates that complicate edge curation and
retrieval. The hash-only check catches these before the path+hash check.

### TEST-SAGE-BH-067: Force re-ingestion reuses existing document at different path

**Artifact:** `sage/services/ingestion.py` (ingest method, force flag)
**Category:** ingestion, duplicate_detection
**Decision:** `force: true` with identical content hash reuses the existing
document record regardless of source path. The content hash is the identity
signal; the path is mutable metadata.

**Precondition:** Document A ingested from `reports/doc_a.docx` with hash H.

**Input:** Ingest from `reports/subfolder/doc_a_copy.docx` with identical
content (hash H), `force: true`.

**Expected:**
- Existing document record reused (same document ID as doc_A_id)
- `source_path` updated to `reports/subfolder/doc_a_copy.docx`
- `is_new` is False
- Pipeline re-runs (semantic_abstract cleared, content store re-indexed)

**Rationale:** The content hash uniquely identifies document content. When a
file moves to a new path, force re-ingestion should update the path on the
existing record rather than creating a duplicate. This keeps edges, metadata,
and document identity stable across file reorganizations.

### TEST-SAGE-BH-068: A waited ingest sets final status before returning

**Artifact:** SAGE ingestion pipeline, sequential execution model
**Category:** ingestion, execution, memory
**Decision:** With `wait_for_pipeline=True`, which bulk ingest uses, `ingest()`
awaits the full pipeline (projection, indexing, abstraction) and re-fetches the
document before returning, so the caller receives the terminal pipeline status
without polling.

**Precondition:** SAGE vault initialized with abstraction enabled.

**Input:** Ingest a document. Inspect the returned `IngestResult.document`
immediately (no sleep, no polling).

**Expected:**
- `pipeline_status` is `"abstraction_complete"`
- `indexed_at` is not null
- `semantic_abstract` is not null
- The graph store document matches the returned document

**Rationale:** Verifies the sequential pipeline contract end-to-end: callers
can trust the returned document reflects completed processing. Eliminates the
race conditions inherent in the background-task model.


---

## Salience Reranking

### TEST-SAGE-BH-069: Displaced-document lifecycle tier sort in retrieval

**Artifact:** `sage/services/retrieval.py` (_rerank_salience)
**Category:** retrieval, salience

**Decision:** Displaced documents rank below every other document in
semantic, hybrid and keyword retrieval, regardless of content relevance score.
A document is displaced when its `lifecycle_status` is a state a `supersede`
transition lands in for its doc_type, or `relocated`, as
`LifecycleConfig.displaced_states` derives from the vault's own lifecycle.
A document with no doc_type is held to the supersessions every doc_type
shares. Salience reranking sorts by (lifecycle_tier, score) where displaced = tier 1
and every other state = tier 0. A completed document is finished, not
displaced, so it competes with active documents on score. Agents that need
superseded versions traverse the supersedes chain from the head rather than
relying on search ranking.

Every step that cuts the candidates before that sort -- each content-store
search and the rank fusion -- also keeps displaced documents last, so they
cannot use up the candidates. A displaced document is returned only when fewer
other documents than `limit` are eligible. These steps resolve displacement per
doc_type, as the final sort does.

**Precondition:** Doc A: `lifecycle_status="active"`, lower content score.
Doc B: `lifecycle_status="archived"`, highest content score. Doc C:
`lifecycle_status="completed"`, higher content score than Doc A. With more
than `limit` active candidates, a completed document whose text is the query.

**Input:** `discover(mode="semantic"|"keyword", query="matching query")`

**Expected:**
- Doc A and Doc C both rank above Doc B despite Doc B having the highest
  content score.
- Doc C ranks above Doc A: no tier separates them, so score decides.
- The completed document whose text is the query ranks first, ahead of the
  active candidates, rather than being cut at `limit`.
- A chain head, active or completed, ranks above its archived predecessor.
- A vault replacing the base vocabulary, or scoping supersession per doc_type,
  gets the same ordering from its own declaration. A document resting in a state
  that displaces only another doc_type is returned on its relevance, however
  many candidates there are.
- Displaced documents that outnumber the candidate limit and outscore every
  current document leave the answer to the current ones, in each mode, with and
  without filters.
- When fewer current documents than `limit` are eligible, displaced ones fill
  the remaining places. A caller filtering to a displaced state receives it.

**Rationale:** For code-based lookups (the dominant retrieval pattern), every
version of a document matches equally on content, metadata, and abstract. A
multiplicative boost was insufficient to guarantee the head ranked first.
Demoting every non-active state also buried finished work -- closed tickets,
paid invoices -- below loosely related active candidates and cut it at
`limit`, so the tier demotes only what something else now stands in for.


### TEST-SAGE-BH-070: Dates do not affect content ranking

**Artifact:** `sage/services/retrieval.py` (_rerank_salience)
**Category:** retrieval, salience

**Decision:** Neither `document_date` nor `source_modified_at` affects a
document's score or its position in hybrid, vector-only or keyword-only search.
One exception remains. When several titles or tags match a query equally well,
the matches are taken newest first, which sets their scores. The same order
decides which title, tag and abstract matches are kept when there are more than
100.

**Precondition:** Two documents with identical content, neither matching the
query by title, tag or abstract.

**Input:** `discover(mode="semantic"|"keyword", query="matching query")`

**Expected:**
- Giving either document a recent date, an old date or no date, in either field,
  leaves both scores and both positions unchanged.
- Repeating a request returns documents with equal scores in the same order.
- A score that no title, tag or abstract match raises is the content score, so
  `min_relevance` set just above it leaves the document out however new it is.
- A replaced document ranks last (BH-069) even when it is the newer one and the
  better match.
- Two documents whose titles, or whose tags, match equally well come back newest
  first.

**Rationale:** An earlier version raised scores by up to 10 percent for recent
documents. Measured against judged queries, the boost moved right answers down
more often than up, and did not reliably put similar documents in date order.


### TEST-SAGE-BH-071: Same-name same-content re-import returns existing path

**Artifact:** `sage/services/ingestion.py` (_ensure_vault_local)
**Category:** ingestion, deduplication

**Decision:** When an external file is imported and a file with the same name
and identical content hash already exists in the vault, return the existing
path without copying. No hash-suffixed duplicate file is created.

**Precondition:** Document previously ingested from an external path; the imported
copy exists in the vault's sources directory.

**Input:** Re-import the same external file (same name, same content).

**Expected:**
- Returns the path to the existing file in the vault.
- No new file is created on disk.

**Rationale:** Prevents orphaned hash-suffixed duplicates that accumulate during
repeated imports of unchanged files.


---

## Catalog Mode and Hard Tag Filtering

### TEST-SAGE-BH-072: Catalog mode returns all documents matching filters

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Catalog mode queries the documents table directly with
filter predicates, bypassing vector/BM25 search entirely. Returns document-level
metadata only. No query string required.

**Precondition:** Vault with 5 documents:
- doc_a: `doc_type="design_spec"`, `lifecycle_status="active"`, `tags=["PV07"]`
- doc_b: `doc_type="design_spec"`, `lifecycle_status="active"`, `tags=["PV08"]`
- doc_c: `doc_type="glossary"`, `lifecycle_status="active"`, `tags=["PV07"]`
- doc_d: `doc_type="design_spec"`, `lifecycle_status="archived"`, `tags=["PV07"]`
- doc_e: `doc_type="checklist"`, `lifecycle_status="active"`, `tags=["PV07"]`

**Input:** `discover(mode="catalog", scope="filtered", filters={"doc_type": "design_spec"})`

**Expected:**
- Results contain exactly doc_a, doc_b, doc_d (all design_spec documents).
- `total_available == 3`
- Response mode is `catalog`.

**Rationale:** Catalog mode provides a deterministic, filter-only retrieval path
that eliminates the need for semantic search workarounds when enumerating
documents by metadata.


### TEST-SAGE-BH-073: Catalog mode pagination (limit + offset)

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Catalog mode supports pagination via `limit` and `offset` parameters.
`total_available` reflects the full unpaged count, enabling callers to compute
page counts and detect whether more results exist.

**Precondition:** Vault with 5 non-failed documents (doc_a through doc_e as above).

**Input:** `discover(mode="catalog", limit=2, offset=0)` then
`discover(mode="catalog", limit=2, offset=2)`

**Expected:**
- First request: 2 results, `total_available == 5`.
- Second request: 2 results, `total_available == 5`.
- No overlap between the two result sets.
- Union of both result sets plus a third request at offset=4 covers all 5 documents.

**Rationale:** Pagination prevents unbounded result sets for large vaults and
enables the Cowork agent pattern of iterating through all documents in fixed-size
pages.


### TEST-SAGE-BH-074: Catalog mode tag filtering is deterministic

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Tags filter in catalog mode is a hard SQL constraint, not a relevance
signal. Every returned document has ALL specified tags. Documents missing any
specified tag are excluded, regardless of other matching criteria.

**Precondition:** Vault with 5 documents (as in BH-072). Tags are JSON arrays
stored in Postgres.

**Input:** `discover(mode="catalog", scope="filtered", filters={"tags": ["PV07"]})`

**Expected:**
- Results contain exactly doc_a, doc_c, doc_d, doc_e (all PV07-tagged documents).
- `total_available == 4`
- doc_b (tagged PV08, not PV07) is excluded.

**Rationale:** The primary motivation for catalog mode. Semantic search cannot
reliably enumerate by tag because tags live in the graph store, not the vector
index. SQL-based tag filtering guarantees completeness.


### TEST-SAGE-BH-075: Catalog mode returns no chunk content or relevance scores

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Catalog mode returns document-level metadata only. DiscoverHit
fields `chunk_content`, `heading_path`, and `relevance_score` are all null.

**Precondition:** Vault with at least 1 indexed document.

**Input:** `discover(mode="catalog")`

**Expected:**
- Every hit has `chunk_content is None`, `heading_path is None`, `relevance_score is None`.
- Every hit has a populated `document` field with id, title, lifecycle_status,
  source_type, version_label, project, doc_type, tags.

**Rationale:** Catalog mode serves enumeration, not content retrieval. Returning
chunk content would be wasteful and misleading (no search was performed to select
relevant chunks).


### TEST-SAGE-BH-076: Catalog mode excludes failed pipeline documents

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Pipeline gating (BH-020) applies uniformly to all retrieval modes,
including catalog. Failed-pipeline documents are excluded from catalog results.

**Precondition:** Vault with 2 documents:
- doc_a: `pipeline_status="abstraction_complete"` (healthy)
- doc_b: `pipeline_status="failed"` (quarantined)

**Input:** `discover(mode="catalog")`

**Expected:**
- Results contain doc_a only.
- `total_available == 1`
- doc_b is excluded.

**Rationale:** Consistency with BH-020 and BH-061. Callers can use
`filters={"pipeline_status": "failed"}` if they explicitly want to find
quarantined documents.


### TEST-SAGE-BH-077: Catalog mode with no filters returns all non-failed documents

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Catalog mode with no filters and default scope ("all") returns
every non-failed document in the vault. This is the "list everything" use case.

**Precondition:** Vault with 5 non-failed documents and 1 failed document.

**Input:** `discover(mode="catalog")`

**Expected:**
- Results contain exactly 5 documents (all non-failed).
- `total_available == 5`

**Rationale:** A filter-free catalog call is the simplest way to get a complete
vault inventory. Combined with pagination, it replaces the `keyword` mode
`query="*"` workaround.


### TEST-SAGE-BH-078: Catalog mode total_available reflects full count, not page size

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** `total_available` is the exact count of all matching documents
(after filter and pipeline exclusion), independent of `limit` and `offset`.

**Precondition:** Vault with 10 non-failed documents.

**Input:** `discover(mode="catalog", limit=3, offset=0)`

**Expected:**
- `len(results) == 3`
- `total_available == 10`

**Rationale:** Callers need the total count to compute page numbers and determine
whether more pages exist. Unlike semantic mode where total_available is an
approximation, catalog mode provides an exact count from SQL COUNT(*).


### TEST-SAGE-BH-079: Catalog mode combined filters (doc_type + tags + lifecycle_status)

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, catalog mode)
**Category:** retrieval

**Decision:** Multiple filter fields are combined with AND semantics. A document
must match ALL specified filters to appear in results.

**Precondition:** Vault with 5 documents (as in BH-072).

**Input:** `discover(mode="catalog", scope="filtered", filters={"doc_type": "design_spec", "tags": ["PV07"], "lifecycle_status": "active"})`

**Expected:**
- Results contain exactly doc_a (the only active design_spec tagged PV07).
- `total_available == 1`

**Rationale:** AND semantics are the natural interpretation for metadata filters.
OR semantics would require explicit combinators and are not needed for the
primary use cases (drill-down from dashboard, tag-based enumeration).


## Catalog Sort

These tests cover the `sort_by` and `sort_order` parameters on
`DiscoverRequest` for catalog-mode retrieval. Sort columns are constrained
to a server-side allowlist (SQL injection prevention) and are silently
ignored by non-catalog modes. Specifications backfilled 2026-04-25 from
the pytest implementations in `tests/sage/test_retrieval.py` (originally
delivered 2026-04-13 as part of the catalog sort + Browse mode + sortable
tables work, project tracker v0.9.4).

### TEST-SAGE-BH-080: Catalog default sort -- lifecycle then document_date desc

**Artifact:** `sage/sage_core_api.openapi.yaml` (DiscoverRequest.sort_by,
sort_order); `sage/storage/postgres/graph_store.py` (query_documents)
**Category:** retrieval

**Decision:** When no `sort_by` is supplied to a catalog-mode discover
request, results are sorted by lifecycle status (active first) and then by
`document_date` descending, with null dates sorted last within each
lifecycle group. This makes "recent active work" the default view for
drill-down and Browse use cases.

**Precondition:** Vault contains 5 documents with a mix of lifecycle
statuses (active, archived) and `document_date` values (some null).

**Input:** `discover(mode="catalog", limit=10)` with no sort parameters.

**Expected:**
- Active documents appear before archived documents.
- Within each lifecycle group, documents are ordered by `document_date`
  descending.
- Documents with `document_date == null` appear last within their group.

**Rationale:** A no-arg catalog request should land on the most useful
default for human browsing. Active-first matches the typical drill-down
intent ("what's currently in play"); date-desc matches recency expectations
from email- and file-browser conventions.

### TEST-SAGE-BH-081: Catalog sort by title ascending

**Artifact:** `sage/sage_core_api.openapi.yaml` (DiscoverRequest.sort_by,
sort_order); `sage/storage/postgres/graph_store.py` (query_documents)
**Category:** retrieval

**Decision:** `sort_by="title"` with `sort_order="asc"` returns documents
sorted alphabetically by title ascending. Sort is performed at the SQL
layer using a column allowlist; no client-side sorting is required.

**Precondition:** Vault with multiple documents whose titles cover the
sort range.

**Input:** `discover(mode="catalog", sort_by="title", sort_order="asc",
limit=10)`

**Expected:**
- Returned `document.title` values are in ascending alphabetical order.

**Rationale:** Title sort is the second-most common navigation order after
recency and is essential for finding a known document by name when
recency-based ordering does not place it on the first page.

### TEST-SAGE-BH-082: Catalog sort by document_date descending, nulls last

**Artifact:** `sage/sage_core_api.openapi.yaml` (DiscoverRequest.sort_by,
sort_order); `sage/storage/postgres/graph_store.py` (query_documents)
**Category:** retrieval

**Decision:** `sort_by="document_date"` with `sort_order="desc"` orders
documents from newest to oldest by `document_date`. Documents with
`document_date == null` appear last regardless of sort direction.

**Precondition:** Vault with 5 documents -- 4 with distinct
`document_date` values and 1 with null.

**Input:** `discover(mode="catalog", sort_by="document_date",
sort_order="desc", limit=10)`

**Expected:**
- Documents are ordered: 2026-04-10, 2026-04-01, 2026-03-15, 2026-02-10,
  null.

**Rationale:** Null-last is the consistent rule across all sortable
nullable columns. It avoids burying populated rows under a wall of
unknown-value rows when the user is sorting to find the most-recent
populated entry.

### TEST-SAGE-BH-083: Sort parameters are silently ignored by non-catalog modes

**Artifact:** `sage/sage_core_api.openapi.yaml` (DiscoverRequest.sort_by,
sort_order); `sage/services/retrieval.py`
**Category:** retrieval

**Decision:** When `sort_by` and `sort_order` are present on a
non-catalog-mode request (semantic, keyword, hybrid), they are silently
ignored. The request does not error. Relevance-based modes have their own
ordering (relevance score) and a sort override would conflict with it.

**Precondition:** Vault has at least one document with indexed chunks
matching the query.

**Input:** `discover(mode="keyword", query="reports",
sort_by="document_date", sort_order="desc", limit=10)`

**Expected:**
- Request succeeds without raising.
- `response.mode == "keyword"`.
- Result ordering reflects keyword relevance, not document_date.

**Rationale:** Silently ignoring rather than rejecting keeps the API
ergonomic for clients (e.g., a UI that always sets sort fields) while
preserving the intuition that mode-specific scoring drives non-catalog
result order.


## Document-Level Response Mode

### TEST-SAGE-BH-084: Semantic search with response_mode=light omits chunk content

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, response_mode)
**Category:** retrieval

**Decision:** When `response_mode="light"`, semantic search returns one
`DiscoverHit` per matched document with `chunk_content=None`. The `heading_path`
of the best-scoring chunk is preserved as cheap "why this matched" context.
The `document` summary, `relevance_score`, and `matched_chunk_count` are preserved.
This reduces payload size for callers that need ranked document lists without
chunk text. (T-0169 retired the legacy `response_level` parameter in favor of
the canonical cross-surface `response_mode`.)

**Precondition:** Vault with 3 indexed documents (doc_a, doc_b, doc_c),
each with at least one chunk containing the word "integration".

**Input:** `discover(mode="semantic", query="integration", response_mode="light")`

**Expected:**
- All returned hits have `chunk_content is None`.
- All returned hits have `heading_path` (not None -- best chunk's heading preserved).
- All returned hits have `relevance_score` > 0.
- All returned hits have `matched_chunk_count >= 1`. Every document in this
  precondition carries a matching chunk; a document reached through its
  document-level text alone reports `0`, because the count names passages and
  a document surface is not one (CAS-ADR-049 Decision 5).
- Each hit's `document` field contains a valid `DocumentSummary` with `id`, `title`, etc.
- Result count matches the number of distinct documents matching the query.

**Rationale:** MCP callers and dashboard drill-downs often need ranked document
lists for navigation. Transmitting chunk text wastes bandwidth and context window
when the caller will fetch document details separately. The heading path provides
a one-line "why this matched" without the text payload.


### TEST-SAGE-BH-085: Keyword search with response_mode=light omits chunk content

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, response_mode)
**Category:** retrieval

**Decision:** `response_mode="light"` applies to keyword mode identically
to semantic mode. BM25 results are deduplicated by document (existing behavior)
and `chunk_content` is suppressed. `heading_path` and `matched_chunk_count`
are preserved. (T-0169 retired the legacy `response_level` parameter.)

**Precondition:** Vault with 3 indexed documents, each containing the word "protocol".

**Input:** `discover(mode="keyword", query="protocol", response_mode="light")`

**Expected:**
- All returned hits have `chunk_content is None`.
- All returned hits have `heading_path` (not None).
- All returned hits have `relevance_score` > 0.
- All returned hits have `matched_chunk_count >= 1`. Every document in this
  precondition carries a matching chunk; a document reached through its
  document-level text alone reports `0`, because the count names passages and
  a document surface is not one (CAS-ADR-049 Decision 5).
- Each hit's `document` field is a valid `DocumentSummary`.

**Rationale:** Keyword mode shares the same `_results_to_hits()` pipeline as
semantic mode; `response_mode` should apply uniformly to both search modes.


### TEST-SAGE-BH-086: response_mode=light preserves relevance scores and ordering

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, response_mode)
**Category:** retrieval

**Decision:** Light responses preserve the same relevance scores, result
ordering, heading paths, and matched chunk counts as full responses. The
only difference is the suppression of `chunk_content`. (T-0169 retired the
legacy `response_level` parameter.)

**Precondition:** Vault with 3 indexed documents with varying relevance to
the query "claim construction methodology".

**Input:**
1. `discover(mode="semantic", query="claim construction methodology", response_mode="full")`
2. `discover(mode="semantic", query="claim construction methodology", response_mode="light")`

**Expected:**
- Both responses return the same documents in the same order.
- Both responses have the same `relevance_score` for each document.
- Response 1 has non-null `chunk_content` on each hit.
- Response 2 has null `chunk_content` on each hit.

**Rationale:** `response_mode` is a presentation concern, not a retrieval
concern. Changing the response shape must not alter scoring or ranking behavior.


### TEST-SAGE-BH-087: response_mode unset preserves chunk content on semantic/keyword

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, response_mode)
**Category:** retrieval

**Decision:** When `response_mode` is unset, semantic and keyword retrieval
default to full-equivalent behavior: chunk content included. (T-0169 retired
the legacy `response_level` parameter; the default-when-unset behavior matches
what `response_level="chunks"` previously produced.)

**Precondition:** Vault with at least 1 indexed document containing searchable content.

**Input:** `discover(mode="semantic", query="integration")` (no response_mode specified)

**Expected:**
- At least one hit has non-null `chunk_content`.
- At least one hit has non-null `heading_path`.
- Behavior is identical to an explicit `response_mode="full"`.

**Rationale:** Backward compatibility for callers that omit the parameter
(frontend Search view, MCP tool). The default produces the same chunk-included
shape that existed before `response_mode` was added.


### TEST-SAGE-BH-088: response_mode=full ignored by catalog mode for chunk content

**Artifact:** `sage/sage_core_api.openapi.yaml` (discover, response_mode)
**Category:** retrieval

**Decision:** Catalog mode never emits chunk content regardless of
`response_mode`. The parameter still selects between full and stripped
`DocumentSummary` shapes on catalog (per T-0158), but chunk-level fields
remain `None` either way. (T-0169 retired the legacy `response_level`
parameter.)

**Precondition:** Vault with 3 non-failed documents.

**Input:** `discover(mode="catalog", response_mode="full")`

**Expected:**
- All returned hits have `chunk_content is None`.
- All returned hits have `heading_path is None`.
- All returned hits have `relevance_score is None`.
- Response is identical (in chunk-content terms) to `discover(mode="catalog")`
  without `response_mode`.

**Rationale:** Catalog mode operates on the documents table and never
touches the content store. `response_mode=full` cannot conjure chunks that
were never retrieved.


---

## Chain Walk

### TEST-SAGE-BH-089: Linear supersedes chain returns ordered version history

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain
**Decision:** `chain` walks to both ends of a linear edge chain from any
starting node via recursive CTE, returning an ordered list with positional
metadata.

**Precondition:** 5 documents forming a linear supersedes chain:
v1 <- v2 <- v3 <- v4 <- v5 (each supersedes its immediate predecessor).

**Input:** `chain(document_id: v3.id, edge_type: "supersedes")`

**Expected:**
- `chain` list has 5 entries ordered by position (0=v1 tail, 4=v5 head).
- `head_id` = v5.id.
- `tail_id` = v1.id.
- `query_position` = 2.
- `length` = 5.
- `is_linear` = true.
- Each entry has `id`, `title`, `version_label`, `lifecycle_status`, `document_date`.

**Rationale:** The primary use case for supersedes chains is "show me the version
history." An ordered list with head/tail/position is the natural response shape.
One recursive CTE round-trip regardless of chain length.


### TEST-SAGE-BH-090: Chain walk from head document

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain

**Decision:** Chain walk produces the same ordered result regardless of which
node the caller starts from.

**Precondition:** Same 5-document supersedes chain as BH-089.

**Input:** `chain(document_id: v5.id, edge_type: "supersedes")`

**Expected:**
- Same 5-entry chain as BH-089 (identical ordering and content).
- `query_position` = 4 (head position).
- `head_id` = v5.id, `tail_id` = v1.id.

**Rationale:** Callers should not need to know whether they hold a head, tail,
or middle document to get the full chain. Any node is a valid entry point.


### TEST-SAGE-BH-091: Chain walk from tail document

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain

**Decision:** Same invariant as BH-090: entry point does not affect result.

**Precondition:** Same 5-document supersedes chain as BH-089.

**Input:** `chain(document_id: v1.id, edge_type: "supersedes")`

**Expected:**
- Same 5-entry chain as BH-089.
- `query_position` = 0 (tail position).

**Rationale:** Confirms both-direction walking from the tail end.


### TEST-SAGE-BH-092: Single-node chain (no edges of requested type)

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain
**Decision:** A document with no edges of the requested type returns a
single-entry chain (the document itself). This is a valid result, not an error.

**Precondition:** doc_a exists with no supersedes edges (may have other edge types).

**Input:** `chain(document_id: doc_a.id, edge_type: "supersedes")`

**Expected:**
- `chain` has 1 entry: doc_a.
- `head_id` = `tail_id` = doc_a.id.
- `query_position` = 0.
- `length` = 1.
- `is_linear` = true.

**Rationale:** Every document is trivially a chain of length 1. Returning an
error for "no chain found" would force callers to handle two code paths
(chain vs standalone). A single-entry chain is the degenerate case.


### TEST-SAGE-BH-093: Fork detection sets is_linear false

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain
**Decision:** When the edge graph has a fork (multiple documents supersede the
same predecessor, or a document has multiple predecessors), `is_linear` is false.
All reachable documents are still returned. This is a data quality signal, not
an error.

**Precondition:** doc_a <- doc_b (supersedes), doc_a <- doc_c (supersedes).
Two documents claim to supersede the same predecessor.

**Input:** `chain(document_id: doc_a.id, edge_type: "supersedes")`

**Expected:**
- `is_linear` = false.
- All 3 reachable documents included in `chain`.
- `length` = 3.

**Rationale:** Forked chains indicate a data quality issue (accidental duplicate
import, conflicting version claims). Reporting the fork via `is_linear` lets
callers surface the problem rather than silently returning a partial chain.
The chain integrity summary (step 34) will add richer fork diagnostics.


### TEST-SAGE-BH-094: Chain ignores other edge types

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain
**Decision:** Chain walk follows only the specified edge type. Other edge types
connecting to chain members are invisible to the walk.

**Precondition:** doc_a supersedes doc_b. doc_a also has a `covers` edge to doc_c.

**Input:** `chain(document_id: doc_a.id, edge_type: "supersedes")`

**Expected:**
- `chain` contains exactly doc_b and doc_a (length 2).
- doc_c is not present.

**Rationale:** Edge-type isolation is fundamental to chain semantics. A version
history must not include documents connected by unrelated relationship types.


### TEST-SAGE-BH-095: Chain with non-existent document returns 404

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain, error
**Decision:** Standard document-not-found error for invalid starting document.

**Input:** `chain(document_id: "nonexistent", edge_type: "supersedes")`

**Expected:**
- HTTP 404.
- `code: "document_not_found"`.

**Rationale:** Consistent with traverse endpoint error handling (BH-037 precondition
validation pattern).


### TEST-SAGE-BH-096: Chain works with non-supersedes edge types

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain
**Decision:** `chain` is edge-type-generic. Any edge type that forms a
linear chain can be walked. The `edge_type` parameter is required (no default).

**Precondition:** doc_a -> doc_b -> doc_c via `references` edges (outbound direction).

**Input:** `chain(document_id: doc_b.id, edge_type: "references")`

**Expected:**
- Ordered chain of 3 documents.
- `is_linear` = true.
- `head_id` = doc_c.id, `tail_id` = doc_a.id.
- `query_position` = 1.

**Rationale:** While the primary motivator is supersedes chains, the operation
is structurally generic. Restricting it to supersedes would be an artificial
limitation that prevents callers from walking other linear structures
(e.g., depends_on chains).


---

## Edge-Type Breakdown on Traverse

### TEST-SAGE-BH-097: edge_counts map with mixed edge types

**Artifact:** `sage/sage_core_api.openapi.yaml` (TraversalNode.edge_counts)
**Category:** graph, traversal
**Decision:** `TraversalNode.edge_counts` is a `dict[str, int]` keyed by edge type,
replacing the scalar `edge_count` field. Each value is the count of edges of
that type connecting to the document from the traversal path. Breaking change
from `edge_count: int`.

**Precondition:** doc_a has 2 `supersedes` edges and 3 `covers` edges to doc_b
(all outbound from doc_a).

**Input:** `traverse(start_id: doc_a.id, direction: "outbound")`

**Expected:**
- doc_b appears once in results (deduplication preserved).
- `edge_counts: {"supersedes": 2, "covers": 3}`.
- No `edge_count` field present.

**Rationale:** The scalar `edge_count` gave a total but forced a second query
to understand the relationship composition. A per-type map answers "what kinds
of relationships exist and how many of each?" in one response. This is the
information the Graph Explorer needs for edge-type breakdown display.


### TEST-SAGE-BH-098: Single edge type produces single-key map

**Artifact:** `sage/sage_core_api.openapi.yaml` (TraversalNode.edge_counts)
**Category:** graph, traversal

**Decision:** When only one edge type connects to a document, `edge_counts`
has a single key. The map shape is consistent regardless of edge diversity.

**Precondition:** doc_a has 1 `references` edge to doc_b.

**Input:** `traverse(start_id: doc_a.id, direction: "outbound")`

**Expected:**
- `edge_counts: {"references": 1}`.

**Rationale:** No special-casing for single-type connections. Callers always
receive a map and can iterate it uniformly.


### TEST-SAGE-BH-099: Traversal with edge_type filter shows only filtered type in counts

**Artifact:** `sage/sage_core_api.openapi.yaml` (TraversalNode.edge_counts)
**Category:** graph, traversal

**Decision:** When `traverse()` is called with an `edge_type` filter,
`edge_counts` contains only the filtered type(s). Edges of other types are
not traversed, so they do not appear in counts.

**Precondition:** doc_a has 2 `supersedes` and 3 `covers` edges to doc_b.

**Input:** `traverse(start_id: doc_a.id, edge_type: "supersedes", direction: "outbound")`

**Expected:**
- doc_b node has `edge_counts: {"supersedes": 2}`.
- No `covers` key present in `edge_counts`.

**Rationale:** The CTE only follows edges matching the type filter. Counts
reflect what the traversal actually walked, not the full edge inventory of
the target document.


### TEST-SAGE-BH-100: Multi-depth traversal accumulates per-node edge_counts independently

**Artifact:** `sage/sage_core_api.openapi.yaml` (TraversalNode.edge_counts)
**Category:** graph, traversal

**Decision:** Each `TraversalNode` carries its own `edge_counts` reflecting the
edges that reached that specific document during traversal. Counts are scoped
to the node, not aggregated across the graph.

**Precondition:** doc_a -> doc_b (1 `supersedes`, 2 `covers` edges),
doc_b -> doc_c (3 `references` edges).

**Input:** `traverse(start_id: doc_a.id, direction: "outbound", depth: 2)`

**Expected:**
- doc_b has `edge_counts: {"supersedes": 1, "covers": 2}`.
- doc_c has `edge_counts: {"references": 3}`.

**Rationale:** Per-node scoping ensures `edge_counts` describes the local
relationship structure at each document. Callers can inspect any node's
connectivity without cross-referencing other nodes.


## Semantic Abstract Consumers (CAS-ADR-011)

These tests verify that semantic abstracts generated during ingestion Stage 3
are surfaced to retrieval consumers: steward agents, vault-steward discovery,
and (in Phase 2) two-pass abstract-boosted retrieval.


### TEST-SAGE-BH-101: Semantic discover returns semantic_abstract on DocumentSummary

**Artifact:** `sage/models/schemas.py` (DocumentSummary), `sage/services/retrieval.py`
**Category:** retrieval, abstraction

**Decision:** When a document has a `semantic_abstract`, the `DocumentSummary`
returned in every `DiscoverHit` must include it. This enables steward agents
and vault-steward discovery to access the abstract without a second
`get_document` call.

**Precondition:** A document with `semantic_abstract` set to a non-empty string
is indexed with at least one chunk.

**Input:** `discover(mode: semantic, query: <matching query>)`

**Expected:**
- The matching `DiscoverHit.document.semantic_abstract` equals the stored abstract.

**Rationale:** CAS-ADR-011 identifies steward orientation and vault-steward
discovery as primary abstract consumers. Both read `DocumentSummary` from
discover results.


### TEST-SAGE-BH-102: Discover returns None abstract for abstraction-skipped documents

**Artifact:** `sage/models/schemas.py` (DocumentSummary), `sage/services/retrieval.py`
**Category:** retrieval, abstraction

**Decision:** Documents with `pipeline_status = abstraction_skipped` (no
abstract generated) must return `semantic_abstract = None` on their
`DocumentSummary`. The field is always present but nullable.

**Precondition:** A document with `pipeline_status = abstraction_skipped` and no
`semantic_abstract` is indexed with at least one chunk.

**Input:** `discover(mode: semantic, query: <matching query>)`

**Expected:**
- The matching `DiscoverHit.document.semantic_abstract` is `None`.

**Rationale:** Consumers must handle the absence of an abstract gracefully.
The nullable field avoids forcing consumers to check pipeline status before
accessing the abstract.


### TEST-SAGE-BH-103: Catalog mode returns semantic_abstract on DocumentSummary

**Artifact:** `sage/models/schemas.py` (DocumentSummary), `sage/services/retrieval.py`
**Category:** retrieval, abstraction, catalog

**Decision:** Catalog mode (filter-only document enumeration) includes
`semantic_abstract` on each `DocumentSummary`, consistent with all other
retrieval modes.

**Precondition:** Two documents exist: one with a `semantic_abstract`, one without.

**Input:** `discover(mode: catalog, limit: 10)`

**Expected:**
- The document with an abstract has `semantic_abstract` equal to its stored value.
- The document without an abstract has `semantic_abstract = None`.

**Rationale:** Catalog mode is the primary discovery surface for the CAS
dashboard. Agents browsing the catalog should see abstracts inline.


### TEST-SAGE-BH-104: response_mode=light preserves semantic_abstract

**Artifact:** `sage/models/schemas.py` (DocumentSummary), `sage/services/retrieval.py`
**Category:** retrieval, abstraction, response_mode

**Decision:** When `response_mode = light` (chunk content suppressed),
`semantic_abstract` is still present on the `DocumentSummary`. The abstract is
document-level metadata, not chunk content, so it is never suppressed.
(T-0169 retired the legacy `response_level` parameter in favor of the
canonical cross-surface `response_mode`.)

**Precondition:** A document with `semantic_abstract` is indexed with chunks.

**Input:** `discover(mode: semantic, query: <matching query>, response_mode: light)`

**Expected:**
- `DiscoverHit.chunk_content` is `None` (suppressed by response_mode=light).
- `DiscoverHit.document.semantic_abstract` equals the stored abstract (preserved).

**Rationale:** The `response_mode=light` mode exists for bandwidth optimization
when callers need only document identity and metadata. The abstract is
metadata, not content, so suppressing it would defeat its purpose as an
orientation aid.


### TEST-SAGE-BH-105: Abstract prefilter boosts documents whose abstract matches query

**Artifact:** `sage/services/retrieval.py`, `sage/storage/postgres/graph_store.py`
**Category:** retrieval, abstraction, two-pass

**Decision:** When `use_abstract_prefilter` is true (default), documents whose
`semantic_abstract` contains query terms receive a score boost above documents
whose abstract does not match. This implements the two-pass retrieval pattern
from CAS-ADR-011.

**Precondition:** Two documents with identical chunk content. Document A has a
`semantic_abstract` containing the query terms. Document B has a
`semantic_abstract` that does not contain the query terms.

**Input:** `discover(mode: semantic, query: <terms matching A's abstract>)`

**Expected:**
- Both documents appear in results.
- Document A ranks above Document B.

**Rationale:** CAS-ADR-011 identifies two-pass retrieval as the primary
architectural consumer: abstract search filters for relevant documents before
chunk search locates specific content. The boost (not hard filter) ensures
documents with poor abstracts but strong chunk matches are not suppressed.


### TEST-SAGE-BH-106: Abstract prefilter does not exclude documents without abstracts

**Artifact:** `sage/services/retrieval.py`
**Category:** retrieval, abstraction, two-pass

**Decision:** Documents with `semantic_abstract = None` (abstraction skipped or
failed) are never excluded by the abstract prefilter. They remain eligible
from chunk search at their natural relevance score.

**Precondition:** Two documents: one with a matching abstract and indexed chunks,
one with `pipeline_status = abstraction_skipped` (no abstract) and indexed
chunks containing query terms.

**Input:** `discover(mode: semantic, query: <terms present in both documents' chunks>)`

**Expected:**
- Both documents appear in results.
- The abstractless document is present (not excluded).

**Rationale:** Graceful degradation. Abstracts are an enrichment, not a gate.
Documents ingested before abstraction was enabled, or where generation failed,
must remain discoverable.


### TEST-SAGE-BH-107: Abstract prefilter respects scope gating

**Artifact:** `sage/services/retrieval.py`
**Category:** retrieval, abstraction, scope

**Decision:** Documents matched by abstract search are still subject to scope
gating. A document whose abstract matches the query but fails the scope
filter does not receive a boost.

**Precondition:** Two documents with abstracts matching the query. Document A
has `authority_scope` set. Document B does not.

**Input:** `discover(mode: semantic, query: <matching>, scope: authoritative)`

**Expected:**
- Document A appears in results (passes authoritative scope).
- Document B does not appear (fails authoritative scope, regardless of abstract match).

**Rationale:** Scope gating is a security and governance boundary. Abstract
relevance must not override access control or scope restrictions.


### TEST-SAGE-BH-108: use_abstract_prefilter=False disables abstract boost

**Artifact:** `sage/services/retrieval.py`, `sage/models/schemas.py`
**Category:** retrieval, abstraction, configuration

**Decision:** Setting `use_abstract_prefilter = False` on `DiscoverRequest`
disables the abstract boost entirely. Documents are ranked by chunk relevance
alone (plus the metadata boosts and the lifecycle order).

**Precondition:** Two documents. Document A has a strongly matching abstract.
Document B has identical chunk content but no matching abstract.

**Input:** `discover(mode: semantic, query: <matching A's abstract>, use_abstract_prefilter: false)`

**Expected:**
- Both documents appear with similar scores (no abstract-derived ordering advantage for A).

**Rationale:** Opt-out is essential for callers who want pure content relevance
or for diagnostic comparison between boosted and unboosted rankings.


### TEST-SAGE-BH-109: Keyword mode benefits from abstract prefilter

**Artifact:** `sage/services/retrieval.py`
**Category:** retrieval, abstraction, keyword

**Decision:** The abstract prefilter applies to keyword (BM25) mode as well as
semantic mode. The boost mechanism is identical.

**Precondition:** Two documents with indexed chunks. Document A has a
`semantic_abstract` containing the query terms. Document B does not.

**Input:** `discover(mode: keyword, query: <terms matching A's abstract>)`

**Expected:**
- Document A ranks above Document B.

**Rationale:** Keyword search is the fallback for queries where embedding
similarity is unreliable. Abstract orientation is equally valuable in both modes.


### TEST-SAGE-BH-110: Abstract prefilter integrates with hybrid RRF

**Artifact:** `sage/services/retrieval.py`
**Category:** retrieval, abstraction, hybrid

**Decision:** When hybrid RRF is active (`use_hybrid=True`), the abstract boost
is applied after RRF fusion, before salience reranking. The abstract boost
and RRF scores compose multiplicatively.

**Precondition:** Two documents with indexed chunks. Document A has a matching
abstract. Document B does not.

**Input:** `discover(mode: semantic, query: <matching>, use_hybrid: true)`

**Expected:**
- Document A ranks above Document B (abstract boost applied after RRF fusion).

**Rationale:** RRF fusion produces a unified ranking from vector and BM25
signals. The abstract boost is an independent signal that should compose with
(not replace) the fused ranking.


### TEST-SAGE-BH-111: Abstract boost composes with lifecycle tier sort

**Artifact:** `sage/services/retrieval.py`
**Category:** retrieval, abstraction, salience

**Decision:** The abstract boost is applied before salience reranking. The
lifecycle tier sort (BH-069) then ensures displaced documents rank below the
rest regardless of abstract-boosted score magnitude.

**Precondition:** Two documents with matching abstracts. Document A has
`lifecycle_status = active`. Document B has `lifecycle_status = archived`.
Both have identical chunk content and abstract text.

**Input:** `discover(mode: semantic, query: <matching both abstracts>)`

**Expected:**
- Both documents receive the abstract boost.
- Document A ranks above Document B due to lifecycle tier sort (BH-069).

**Rationale:** Whether a document has been displaced is orthogonal to abstract
relevance. The tier sort guarantees displaced documents surface last; within
each tier, abstract-boosted scores still differentiate.

### TEST-SAGE-BH-112: document_ids filter constrains keyword search to specified documents

**Decision:** When `filters.document_ids` is provided in keyword mode, only
chunks belonging to those documents are searched. This applies as both a
pre-filter (at the content store level, restricting the BM25 candidate set)
and a post-filter (in `_passes_scope`, as a safety net). Without pre-filtering,
rare terms in large documents are ranked off the candidate list by BM25 scores
from smaller, term-dense documents.

**Precondition:** Vault with three active documents. Document A contains the
target term once across many chunks. Documents B and C contain the target term
many times (higher BM25 scores). All three have completed pipelines.

**Input:** `discover(mode: keyword, query: <target_term>, filters: {document_ids: [A]})`

**Expected:**
- Results contain only Document A.
- Documents B and C are excluded despite having higher BM25 scores.

**Rationale:** The `document_ids` filter is an explicit user constraint. It must
restrict the search space, not merely post-filter an already-truncated result
set. Pre-filtering at the content store ensures the target document's chunks
compete only against each other for ranking.

### TEST-SAGE-BH-113: document_ids filter constrains semantic search to specified documents

**Decision:** Same constraint as BH-112, applied to semantic mode (both pure
vector and hybrid RRF). The `document_ids` filter is passed as a content-store
pre-filter and also enforced in `_passes_scope`.

**Precondition:** Same vault as BH-112.

**Input:** `discover(mode: semantic, query: <target_term>, filters: {document_ids: [A]})`

**Expected:**
- Results contain only Document A.
- Documents B and C are excluded.

**Rationale:** Semantic search has the same ranking dilution problem as keyword
search. Pre-filtering ensures the target document's chunks are not displaced
by closer matches from unrelated documents.

### TEST-SAGE-BH-114: document_ids filter works with scope ALL (post-filter)

**Decision:** The `document_ids` filter in `_passes_scope` applies to all scopes,
not just SPECIFIC. Previously, `document_ids` was only checked when
`scope == SPECIFIC`, causing the filter to be silently ignored for the default
`scope == ALL`.

**Precondition:** Two active documents with completed pipelines and shared
content terms.

**Input:** `discover(mode: keyword, query: <shared_term>, scope: all, filters: {document_ids: [A]})`

**Expected:**
- Only Document A appears in results.
- Document B is excluded by the post-filter even though it matches the query.

**Rationale:** Users pass `document_ids` to constrain results regardless of scope.
The scope controls lifecycle/authority gating; `document_ids` is an orthogonal
content constraint that must apply independently.

### TEST-SAGE-BH-115: document_ids filter with multiple IDs returns all matching documents

**Decision:** When `document_ids` contains multiple IDs, all matching documents
are returned. The content-store pre-filter uses an `IN` clause; the post-filter
checks set membership.

**Precondition:** Three active documents. All contain the query term.

**Input:** `discover(mode: keyword, query: <shared_term>, filters: {document_ids: [A, B]})`

**Expected:**
- Results contain Documents A and B.
- Document C is excluded.

**Rationale:** Multi-document filtering is the common case for cross-document
comparison queries (e.g., "search for MLPAO in PV07 and PV13").

---

## Agentic Round-Trip: Fetch and Supersede

These tests cover the agentic read-modify-reingest pattern. An agent retrieves
the original source file bytes from the vault (`get_document` with
`include_content=true`), edits the file locally, then ingests the modified file
as a new version that supersedes its predecessor (`ingest` with
`predecessor_id`). The vault's internal copy at
`storage_root/source_path` is the authoritative file; the agent's temporary
path is irrelevant after ingestion.

### TEST-SAGE-BH-116: get_document without include_content omits file content

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** File content is opt-in. Default response shape is unchanged.

**Precondition:** Document A ingested from a small markdown file.

**Input:** `get_document(document_id: A)` with no `include_content` parameter
(or `include_content=false`).

**Expected:**
- Response contains the full Document record (id, title, metadata, lifecycle).
- Response does not contain `content` or `content_size` fields.

**Rationale:** Callers that only need metadata (lifecycle polling, tracker
dashboards) must not pay the transport cost of shipping file bytes. Backward
compatibility with existing callers is preserved.

### TEST-SAGE-BH-117: get_document with include_content returns base64 bytes and size

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** `include_content=true` adds `content` (base64-encoded bytes) and
`content_size` (byte count) to the response. Bytes are read from the vault's
internal copy at `storage_root/source_path`.

**Precondition:** Document A ingested from a file with known bytes.

**Input:** `get_document(document_id: A, include_content: true)`

**Expected:**
- Response contains `content` field (base64 string) that decodes to the exact
  bytes of the file at `storage_root/source_path`.
- Response contains `content_size` field equal to the decoded byte length.
- Response still contains the full Document record.

**Rationale:** Agents need authoritative file bytes to edit, not a projection
reconstructed from chunks. The vault's internal copy is canonical; the original
ingest path is not retained and not needed.

### TEST-SAGE-BH-118: get_document with include_content rejects files above size ceiling

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** Returning very large files as base64 in a JSON response bloats
transport and memory. A configurable size ceiling (default 100 MB) bounds
response size. Requests for files above the ceiling return 413 (Payload Too
Large) with the actual size in the error detail.

**Precondition:** Document A ingested; its file size exceeds the configured
`max_inline_content_bytes` ceiling.

**Input:** `get_document(document_id: A, include_content: true)`

**Expected:**
- Response is an error with status 413.
- Error detail names the actual size and the configured ceiling.
- The document metadata-only response (without `include_content`) still
  succeeds for the same document.

**Rationale:** Agents working with very large files should use a
filesystem-based flow outside this endpoint; the MCP/JSON path is optimized
for the common case of small-to-moderate documents.

### TEST-SAGE-BH-119: get_document with include_content returns 404 when vault file missing

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** When a document record exists but the file at
`storage_root/source_path` is absent (manual deletion, disk corruption),
`include_content=true` must fail loudly rather than silently returning empty
bytes.

**Precondition:** Document A ingested, then the file at
`storage_root/source_path` is removed out-of-band.

**Input:** `get_document(document_id: A, include_content: true)`

**Expected:**
- Response is an error with status 404.
- Error detail names the missing file path.
- `get_document(document_id: A)` without `include_content` still returns the
  record (the graph record is intact).

**Rationale:** Silent empty bytes would let agents believe they are editing a
valid file. A loud failure surfaces the underlying vault inconsistency.

### TEST-SAGE-BH-120: ingest with predecessor_id links new version and supersedes predecessor

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint)
**Category:** ingestion
**Decision:** When `predecessor_id` is provided and ingestion succeeds,
SAGE atomically applies the `supersede` lifecycle transition on the
predecessor: creates a `supersedes` edge from new to old and moves the
predecessor to the state the vault's transition table lands `supersede`
in (`archived` under the base lifecycle).

**Precondition:** Document A active, pipeline terminal.

**Input:** Ingest modified file as Document B with
`predecessor_id: A`.

**Expected:**
- Response is 201 with Document B, `lifecycle_status=active`.
- `get_document(A)` shows `lifecycle_status=archived`.
- A `supersedes` edge exists with `source_id=B`, `target_id=A`.
- `chain(document_id: A, edge_type: supersedes)` returns [A, B] in version
  order.

**Rationale:** The agentic round-trip produces a linked version history with
one call rather than requiring separate `ingest` + `set_lifecycle` calls. The
supersedes chain is the audit trail.

### TEST-SAGE-BH-121: ingest with predecessor_id rejects nonexistent predecessor

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint)
**Category:** ingestion
**Decision:** Validation of `predecessor_id` happens before projection.
A bogus predecessor ID must not result in a new document with no supersedes
link (which would be worse than no-op).

**Precondition:** Vault initialized. No document with id `nonexistent_id`.

**Input:** Ingest a new file with
`predecessor_id: "nonexistent_id"`.

**Expected:**
- Response is an error with status 404.
- No new document is created.
- No edge is created.

**Rationale:** Fail-fast on invalid supersede targets. Leaving an orphan new
version without the supersedes link would corrupt the version chain
invariants.

### TEST-SAGE-BH-122: ingest with predecessor_id rejects non-active predecessor

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint)
**Category:** ingestion
**Decision:** The `supersede` lifecycle transition is only valid from the
`active` state. If the predecessor is already `archived` or `completed`,
ingesting a new supersessor produces an inconsistent state and is rejected.

**Precondition:** Document A with `lifecycle_status=archived` (already
superseded, or archived via other path).

**Input:** Ingest a new file with `predecessor_id: A`.

**Expected:**
- Response is an error with status 409.
- Error detail names A's current lifecycle state and the required state
  (`active`).
- No new document is created.
- No edge is created.

**Rationale:** Consistent with `set_lifecycle` semantics: the `supersede`
transition is invalid outside the `active` state. The agent must either
reactivate the predecessor or target the current head of the chain.

### TEST-SAGE-BH-123: ingest with predecessor_id rejects identical content

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint)
**Category:** ingestion
**Decision:** A "supersession" whose content hash equals the predecessor's is
a no-op edit and must be rejected. Creating a superseding record with
identical content would pollute the version chain with duplicates.

**Precondition:** Document A active. Caller attempts to ingest a file with
bytes identical to A's file.

**Input:** Ingest the identical-content file with
`predecessor_id: A`.

**Expected:**
- Response is an error with status 409.
- Error detail identifies the content-hash match against the predecessor.
- No new document is created.
- No edge is created.
- A's lifecycle and content remain unchanged.

**Rationale:** Distinct from the generic `DuplicateContentError` (any vault
document): this error targets the specific case of supersede-with-no-changes.
The agent should detect no change before ingesting, but SAGE must catch the
mistake.

### TEST-SAGE-BH-124: ingest validates predecessor before projection

**Artifact:** `sage/sage_core_api.openapi.yaml` (ingest endpoint)
**Category:** ingestion
**Decision:** Predecessor validation (exists + active) happens before the
adapter runs Stage 1 (projection). A bogus or non-active predecessor must
not cause wasted projection work, wasted content-store writes, or partial
graph state. The common failure modes (404 predecessor, 409 non-active) are
detected before any new document record is created.

**Precondition:** No document exists with id `bogus_predecessor`. Document B
exists with `lifecycle_status=archived`.

**Input (two cases):**
- Ingest a file with `predecessor_id: "bogus_predecessor"`.
- Ingest a file with `predecessor_id: B`.

**Expected (both cases):**
- Response is an error (404 for case 1, 409 for case 2).
- No new document record is created.
- No projection, embeddings, or abstract are generated.
- No edge is created.

**Rationale:** Fail-fast keeps costly pipeline work behind validation. Strict
ingest+supersede atomicity against concurrent predecessor state changes is
deferred: the SAGE architecture has no document-deletion primitive (documents
are never deleted per ADR), so rolling back a successfully-ingested document
after a supersede failure is not possible. Pre-validation plus a narrow race
window between validation and supersede is the accepted posture. Agents that
observe a post-ingest supersede failure can reconcile by calling
`set_lifecycle(supersede)` explicitly on the new document.

---

## Agentic Round-Trip: Write-to-Path Delivery

Base64-in-JSON delivery (`include_content=true`) bloats by 33% and consumes
the agent's tool-result context. For moderately-sized documents this hits
MCP transport ceilings (Claude Desktop rolls large tool results into
synthetic attachments that the agent must read back chunk-by-chunk). These
tests cover the `write_to_path` alternative: SAGE writes the vault-local
file bytes to a caller-specified filesystem path, returning only metadata
and a verification hash. The caller reads, edits, and re-ingests via the
filesystem rather than through the tool-result channel.

### TEST-SAGE-BH-125: get_document write_to_path writes file and returns metadata only

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** When `write_to_path` is provided, SAGE writes the
authoritative file bytes from `storage_root/source_path` to the target
path. The response contains the Document record plus `written_to`,
`content_size`, and `content_hash` for verification. No `content` field
(no base64 bytes in the response).

**Precondition:** Document A ingested from a file with known bytes. The
caller-chosen target path (e.g. `/tmp/agent_workspace/A.md`) does not
exist; its parent directory exists and is writable.

**Input:** `get_document(document_id: A, write_to_path:
"/tmp/agent_workspace/A.md")`

**Expected:**
- Response contains the full Document record.
- Response contains `written_to` equal to the caller-supplied path.
- Response contains `content_size` equal to the byte count of the written
  file.
- Response contains `content_hash` (hex digest) matching the document's
  `source_content_hash`.
- Response does not contain a `content` field.
- The file at the target path exists and its bytes exactly match the
  vault-local file at `storage_root/source_path`.

**Rationale:** The agentic round-trip works without moving bytes through
the tool-result channel. Metadata is small and cheap; the caller verifies
delivery via hash and size.

### TEST-SAGE-BH-126: get_document write_to_path refuses existing target

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** SAGE refuses to overwrite an existing file at the target
path. Accidental overwrite of agent working state is a silent-corruption
class failure; callers must supply a fresh target or delete the prior
file first.

**Precondition:** Document A ingested. A file already exists at the
caller-chosen target path (any contents, even zero bytes).

**Input:** `get_document(document_id: A, write_to_path: <existing path>)`

**Expected:**
- Response is an error with status 409.
- Error detail names the target path.
- The existing file at the target path is unchanged (bytes match its
  pre-call state).

**Rationale:** Explicit is better than implicit. Agents that want to
replace a file can delete it first; SAGE does not make that decision on
the caller's behalf.

### TEST-SAGE-BH-127: get_document write_to_path requires existing writable parent directory

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** SAGE does not create parent directories for the target
path. Missing or unwritable parent directories return a clear error
before any file operation is attempted.

**Precondition:** Document A ingested.

**Input (two cases):**
- Target path whose parent directory does not exist.
- Target path whose parent directory exists but is read-only.

**Expected (both cases):**
- Response is an error with status 400.
- Error detail names the offending parent directory and the reason
  (missing vs. unwritable).
- No file is created or modified.

**Rationale:** Silent mkdir behavior hides caller mistakes and risks
creating directories in unexpected places. A loud 400 surfaces the
problem at the interface.

### TEST-SAGE-BH-128: get_document rejects both include_content and write_to_path

**Artifact:** `sage/sage_core_api.openapi.yaml` (get_document endpoint)
**Category:** document_access
**Decision:** The two content-delivery modes are mutually exclusive.
Supplying both in a single request is an interface error (the caller
cannot want bytes in the response AND bytes on disk in one call).

**Precondition:** Document A ingested.

**Input:** `get_document(document_id: A, include_content: true,
write_to_path: "/tmp/A.md")`

**Expected:**
- Response is an error with status 400.
- Error detail names the conflict.
- No file is written.

**Rationale:** Clear mutual exclusion keeps the response shape
predictable. A caller that wants both can make two calls.

---

## Fast-Ack Ingest with Deferred Abstraction

`IngestionService.ingest()` runs a three-stage pipeline (projection,
indexing, abstraction). Abstraction via a local LLM can exceed the 60s
MCP client timeout on non-trivial documents, which both breaks the
client RPC and (pre-fix) prevented the supersede lifecycle transition
from firing. These tests cover the fix: supersede transitions run
synchronously with record insertion (before the slow stages), and
Stages 2-3 dispatch as a background task when `wait_for_pipeline=False`.

### TEST-SAGE-BH-129: ingest supersede transition commits before pipeline completes

**Artifact:** `sage/services/ingestion.py` (supersede ordering)
**Category:** ingestion
**Decision:** When `predecessor_id` is provided, the supersede
lifecycle transition fires immediately after the new document record is
inserted and before Stages 2-3 (embedding, abstraction) run. The version
chain is complete when `ingest` returns regardless of pipeline state.
This eliminates the class of failures where a client-side RPC timeout
during abstraction left the predecessor active and the supersedes edge
unrecorded.

**Precondition:** Document A active, pipeline terminal. Ingestion service
configured to dispatch Stages 2-3 as a background task
(`wait_for_pipeline=False`).

**Input:** Ingest modified file as Document B with
`predecessor_id: A` and `wait_for_pipeline=False`.

**Expected (immediately after `ingest` returns, without polling):**
- Document B exists, `lifecycle_status=active`.
- Document A exists, `lifecycle_status=archived`.
- A `supersedes` edge exists with `source_id=B`, `target_id=A`.
- Document B's `pipeline_status` may be any non-terminal value
  (projection_complete, indexing_in_progress, indexing_complete,
  abstraction_in_progress) or terminal — both are acceptable depending
  on scheduler timing.

**Expected (after polling until B reaches a terminal pipeline state):**
- Document B's `pipeline_status` is `abstraction_complete` (or
  `abstraction_skipped` if abstraction is disabled).
- No additional edge changes (the supersedes edge is unchanged).
- Document A's lifecycle_status remains `archived`.

**Rationale:** Supersede is cheap (one row insert, one column update)
and must be atomic with the RPC response so the client never observes
a partial version chain. Slow steps (embedding, abstraction) are
decoupled from the response path.

### TEST-SAGE-BH-130: a single-document ingest returns once the document is stored

**Artifact:** `sage/services/ingestion.py` (`ingest_from_caller`)
**Category:** ingestion
**Decision:** The service decides when a single-document ingest returns, beneath
every request surface (CAS-ADR-052). The call returns after Stage 1 (projection)
and the record, metadata and supersede writes, and hands Stages 2-3 to the
vault's single abstraction worker. No surface can ask it to wait. Only
`ingest()` itself, which bulk ingest calls, takes `wait_for_pipeline`.

**Precondition:** An abstraction provider held open until the test releases it.
One vault served over both the Core API and MCP.

**Input:** On each surface, ingest a document by `source` and by
`transfer_token`.

**Expected:**
- Every call returns while abstraction is held, and both surfaces report the
  same non-terminal `pipeline_status`.
- While it is held, the document can be read with its content, patched, linked
  and superseded; a superseded predecessor is already `archived`.
- Bytes the vault already holds are refused as `duplicate_content` in the
  answer, and no second document exists.
- After release, both documents reach `abstraction_complete`. A provider that
  keeps failing leaves both `failed` with the same `pipeline_error`.
- Work a stopped worker left behind completes after recovery, whichever surface
  stored it.
- A burst of concurrent ingests never runs two abstractions at once.
- `ingest(wait_for_pipeline=True)` still returns only after abstraction.

**Rationale:** Processing can outlast the timeout a caller's transport imposes,
and no caller that only needs the stored document should pay for it. Comparing
the surfaces keeps the choice from moving back into one of them.

### TEST-SAGE-BH-131: Adapter-emitted tags merge into document.tags on new ingest

**Artifact:** `sage/services/ingestion.py` (new-document record creation)
**Category:** ingestion
**Decision:** When a source adapter returns
`projection.metadata["adapter_tags"]` as a list of strings, the
ingestion service merges those tags into the new document's `tags`
field (union with any caller-supplied or filename-parsed tags,
deduplicated, order preserved as adapter-first then caller/parsed).
The `adapter_tags` channel is how an adapter contributes to the
document's discoverable tag surface without being coupled to the
caller or to filename conventions.

**Precondition:** A source adapter (e.g., `DocxAdapter` on a `.dotx`
file) whose projection emits `adapter_tags = ["template:style:A",
"template:style:B"]`.

**Input:** Ingest the file with `tags=["caller-tag"]` supplied by the
caller.

**Expected:**
- The resulting document's `tags` contains all three:
  `"template:style:A"`, `"template:style:B"`, `"caller-tag"`.
- No duplicates; ordering is deterministic (adapter tags first, caller
  tags second).

**Negative input:** Ingest a file whose adapter projection has no
`adapter_tags` key (e.g., a `.docx`) with caller-supplied
`tags=["caller-tag"]`.

**Negative expected:**
- The resulting document's `tags` is exactly `["caller-tag"]`.
- No error raised; absence of the key is the common case.

**Rationale:** The adapter knows things about a source file (a
template's style inventory, in the first use case) that the caller
may not. Exposing a named channel for the adapter to contribute tags
lets the adapter surface those facts without the caller having to
know the adapter's internal details. Deduplication prevents a
self-describing caller from double-tagging when the adapter also
produces the same tag.

### TEST-SAGE-BH-132: Adapter-emitted tags re-apply on force re-ingest

**Artifact:** `sage/services/ingestion.py` (force re-ingest path)
**Category:** ingestion
**Decision:** On force re-ingest of an existing document, the
ingestion service replaces the `tags` field with the freshly computed
merged set (adapter_tags ∪ caller tags ∪ filename-parsed tags). Stale
tags from a prior adapter version that emitted different tags must
not persist.

**Precondition:** Document A has been ingested from a `.dotx` whose
adapter previously emitted `adapter_tags = ["template:style:Old"]`.
The adapter has been updated (or the `.dotx` edited) so the next
projection emits `adapter_tags = ["template:style:New"]`. Byte-level
content has changed (new `content_hash`), so force is not required --
but this test covers the force path for the case where content is
unchanged.

**Input:** Force-reingest the same file path; the updated adapter
emits `adapter_tags = ["template:style:New"]`.

**Expected:**
- Document A's `tags` contains `"template:style:New"`.
- Document A's `tags` does NOT contain `"template:style:Old"`.

**Rationale:** Tags are derived from current projection state, not
history. A stale tag surviving re-ingest would misroute
template-selection queries to a template whose actual style surface
has changed.

### TEST-SAGE-BH-133: Byte-identical .dotx re-ingest still triggers DuplicateContentError

**Artifact:** `sage/services/ingestion.py` (duplicate content gate)
**Category:** ingestion, idempotency
**Decision:** The adapter_tags channel does not bypass the
content-hash duplicate gate. A byte-identical re-ingest of a `.dotx`
file (same `content_hash` as an existing document, `force=False`)
raises `DuplicateContentError` as it would for any other source
type.

**Precondition:** A `.dotx` file has been successfully ingested as
Document A.

**Input:** Ingest the same file again with `force=False`.

**Expected:**
- Raises `DuplicateContentError` referencing Document A's id and
  `content_hash`.
- No second document is created.
- Document A's `tags`, `adapter_version`, and timestamps are
  unchanged.

**Rationale:** Cowork flagged a specific failure mode: a template
lightly re-ingested, inventory recomputed to the same value,
secondary audit dates drift without cause. The existing SHA-256 gate
already blocks this, but the `adapter_tags` feature must not
accidentally route around it. Confirming the gate still fires on
the new path prevents a silent regression.

### TEST-SAGE-BH-134: Empty projection text transitions to abstraction_skipped

**Artifact:** `sage/services/ingestion.py` (_run_background_pipeline)
**Category:** ingestion, defensive
**Decision:** When `projection.text.strip()` is empty, the ingestion
pipeline skips the abstraction stage and sets `pipeline_status` to
`abstraction_skipped` (the same terminal state used when
`abstraction.enabled=False`). The abstraction provider is not invoked;
its strict-quality edge guard that raises on empty input is therefore
not reached.

**Precondition:** An adapter whose projection returns an empty
`text` field (simulating a template with no body, a stub file, or a
corrupt source). A real abstraction provider is wired in so the test
would fail if the guard were absent.

**Input:** Ingest such a source with `wait_for_pipeline=True`.

**Expected:**
- `ingest()` returns without raising.
- The resulting document's `pipeline_status` is
  `abstraction_skipped`.
- The document's `semantic_abstract` is `None`.
- The document's `pipeline_error` is `None` (this is a clean skip,
  not a failure).
- Indexing (stage 2) still completed, so tags, chunks (possibly zero),
  and metadata are persisted normally.

**Rationale:** An empty projection is a legitimate outcome for some
source types -- most notably Word templates, whose value is their
style surface rather than body content. Treating empty-text as a hard
failure would mean every template ingest lands in a quarantined
state, even though the document's tags, style inventory, and metadata
are correctly indexed. The defensive skip keeps the pipeline moving
to a clean terminal state while preserving the abstraction
provider's strict-quality contract for non-empty inputs.

### TEST-SAGE-BH-135: Lifecycle supersede transition is atomic on edge-insert failure

**Artifact:** `sage/services/lifecycle.py` (set_lifecycle, supersede branch)
**Category:** lifecycle, atomicity
**Decision:** The predecessor lifecycle-status flip and the supersedes-edge
insert run inside a single database transaction. If the edge insert raises,
the lifecycle flip is rolled back; the predecessor remains `active` and
no `supersedes` edge exists. The caller can retry without leaving partial
state behind.

**Precondition:** Document A active, pipeline terminal. Document B active,
pipeline terminal. (B is the would-be successor; in this test it already
exists so we exercise set_lifecycle directly.)

**Input:** Monkeypatch `SqliteGraphStore.insert_edge` to raise
`RuntimeError("simulated lock contention")`. Then call
`set_lifecycle(A.id, action="supersede", successor_id=B.id)`.

**Expected:**
- The call raises (the underlying RuntimeError or a wrapped equivalent).
- `get_document(A.id).lifecycle_status` is still `active`.
- `get_edges_by_target(A.id, edge_type="supersedes")` returns an empty list.
- After removing the monkeypatch, calling set_lifecycle again succeeds and
  produces the expected end state (A archived, edge present).

**Rationale:** The pre-fix behavior was two non-transactional writes: the
lifecycle flip committed first, the edge insert committed second.
Lock-contention or any other mid-operation failure left A archived with
no supersedes edge -- a corrupt version chain that no client could repair
through normal API calls. Wrapping both writes in one transaction
eliminates the half-applied state by construction.

### TEST-SAGE-BH-136: Ingest rolls back the new document when supersede fails

**Artifact:** `sage/services/ingestion.py` (ingest, supersede block)
**Category:** ingestion, atomicity
**Decision:** The new document record insert and the supersede transition
run inside a single database transaction. If the supersede transition fails
(for example, because the predecessor was concurrently archived between
pre-validation and the supersede call), the new document record is not
persisted. Callers either see a complete version chain or no new document
at all -- never an orphan successor with an active predecessor.

**Precondition:** Document A active, pipeline terminal. A second source
file present in the vault (would-be successor).

**Input:** Monkeypatch the graph store's `insert_with_supersede_atomic` to raise
`RuntimeError` mid-transaction (simulating a lock / constraint
failure during the commit). Then call
`ingest(source=successor_file, predecessor_id=A.id)`.

**Expected:**
- The call raises (the underlying RuntimeError or wrapped equivalent).
- `list_all_documents()` still contains exactly one document (A).
- A's `lifecycle_status` is unchanged.
- No `supersedes` edges exist anywhere.
- After removing the monkeypatch, retrying the ingest call succeeds and
  produces the expected end state.

**Rationale:** This is the Cowork-PV02 failure mode at the ingestion-service
boundary. Pre-fix: the new document record was already inserted and
metadata applied before the supersede call ran, so a supersede failure
left an orphan record (no edge, predecessor still active). The
transactional fix collapses the doc-insert / metadata / supersede sequence
into a single all-or-nothing commit, eliminating the orphan class.


### TEST-SAGE-BH-138: an oversize catalog response degrades to the light shape

**Artifact:** `sage/services/retrieval.py` (`_apply_catalog_budget_policy`),
`sage/models/schemas.py` (`DocumentSummaryLight.from_summary`)
**Category:** retrieval, catalog, response_mode, inline budget

**Decision:** The inline budget is a switch, not only an advisory line. A
documents-target catalog request that leaves `response_mode` unset and whose
serialized full shape exceeds the budget is returned in the light shape when
that shape fits, and says so. The alternative is not a fuller answer: it is a
response the client stops delivering inline and writes to disk, which costs
the caller every field rather than the eight the light shape drops.

Three outcomes, and a response reaches exactly one:

1. Under budget: delivered as built, no hint.
2. Over budget, light fits: delivered light, carrying
   `reason="catalog_response_degraded_to_light"`,
   `full_response_size_bytes`, `budget_bytes`, `response_mode="light"` and
   `carried_shape`. No `recommended_limit` — the response fits.
3. Over budget, light does not fit: delivered full with
   `reason="response_exceeds_inline_budget"` and `recommended_limit`,
   unchanged from before this behavior existed.

An explicit `response_mode` suppresses the degrade in both directions:
`full` is a caller's instruction honored even at the cost of inline
delivery, and `light` has nothing left to degrade and must not be reported
as degraded. The edges and facets targets are untouched; edges resolves its
own light default by result count.

**Precondition:** A catalog-enumerable portfolio whose full-shape response
exceeds the budget in force and whose light-shape response does not.

**Input:** `discover(mode: catalog, target: documents, filters: …, limit: N)`
with `response_mode` unset.

**Expected:**
- Every `DiscoverHit.document` is a `DocumentSummaryLight`.
- `hints["reason"] == "catalog_response_degraded_to_light"`, with
  `carried_shape == "DocumentSummaryLight"` and `response_mode == "light"`.
- `recommended_limit` is absent.
- The response as delivered, hint included, measures at or under the budget.

**Rationale:** The decision is taken on the assembled response rather than in
the mode handler, because the abstract null-out and the vocabulary warnings
both move the byte count and the measurement has to reflect what the wire
carries. The degrade candidate is therefore built with its hint already
attached and measured whole: the sibling budget hint can lean on the budget's
margin to absorb its own bytes because it annotates a response already over
the line, and that is unsound here, where the measurement is what decides
whether the response is under it. The comparison is inclusive, so a candidate
exactly at budget is delivered.


### TEST-SAGE-BH-139: an oversize scored response is excerpted rather than spilled

**Artifact:** `sage/services/retrieval.py` (`_apply_scored_budget_policy`)
**Category:** retrieval, semantic, keyword, inline budget

**Decision:** Semantic and keyword responses switch on the inline budget too,
with a remedy of their own. The catalog remedy of dropping document fields does
not transfer: a scored caller searched for passages, so the remedy shortens
passages rather than removing any.

Three outcomes, and a response reaches exactly one:

1. Under budget: delivered as built, no hint.
2. Over budget, excerpt fits: every `chunk_content` longer than one shared cap
   is cut to its first `cap` characters, where the cap is the largest whose
   delivered response fits and is never below 200. Shorter passages, scores,
   order, heading paths and document summaries (abstracts included, when
   requested) are unchanged. `hints` carries
   `reason="scored_response_excerpted"`, `full_response_size_bytes`,
   `budget_bytes`, `excerpt_chars` and `excerpted_count`. No
   `recommended_limit`.
3. Over budget, no cap of at least 200 fits (or no passage is longer than 200):
   delivered unchanged with `reason="response_exceeds_inline_budget"` and
   `recommended_limit`.

An explicit `response_mode` suppresses the excerpt, as it suppresses the
catalog degrade. Deterministic mode is untouched.

**Precondition:** Indexed passages matching a query, one of them far longer
than the rest, with the response over the budget in force.

**Input:** `discover(mode: semantic | keyword, query: …)` with `response_mode`
unset.

**Expected:**
- `hints["reason"] == "scored_response_excerpted"`.
- The long passage equals its original's first `excerpt_chars` characters; every
  other passage is byte-identical.
- The response as delivered, hint included, measures at or under the budget.
- Exactly at budget, no hint is attached.

**Rationale:** A single passage can be larger than the whole budget — a log
under one heading — so a limit re-page alone cannot bring such a response
inline, while per-hit metadata alone can exceed the budget at a large limit,
so an excerpt alone cannot either. The fallback covers the second case. A
scored re-page is not a prefix of the same rows, since candidate fetch scales
with the limit, so the fallback's `recommended_limit` is advisory.


### TEST-SAGE-BH-140: a catalog request with limit=0 returns the count without rows

**Artifact:** `sage/models/schemas.py` (`DiscoverRequest.limit`), `sage/services/retrieval.py` (`_catalog`)
**Category:** retrieval, catalog, count

**Decision:** `limit=0` is the count-only spelling of a catalog request. The
response carries `total_available` and an empty `results`. The count is the one
the same request reports at any other limit: the filtered `COUNT(*)` is
independent of the page, so a zero-row page changes nothing about it.

**Precondition:** Vault with the five catalog seed documents.

**Input:** `discover(mode="catalog", limit=0)`

**Expected:**
- `results == []`
- `total_available` equals the `total_available` of the same request at
  `limit=100`, and is greater than zero.

**Rationale:** An existence or count question should not cost a page of rows.


### TEST-SAGE-BH-141: a count-only catalog request matching nothing reports zero

**Artifact:** `sage/services/retrieval.py` (`_catalog`)
**Category:** retrieval, catalog, count

**Decision:** A count-only request whose filters match no document is a
successful response with `total_available == 0`, not an absent total.

**Precondition:** Vault with the five catalog seed documents.

**Input:** `discover(mode="catalog", limit=0, filters={"doc_type": "<unused type>"})`

**Expected:**
- `results == []`
- `total_available == 0`

**Rationale:** The zero is the answer to an existence check; a null total would
leave the caller unable to tell "none" from "not reported".


### TEST-SAGE-BH-142: filters constrain a count-only catalog request

**Artifact:** `sage/services/retrieval.py` (`_catalog`)
**Category:** retrieval, catalog, count

**Decision:** A count-only request applies every filter the row-returning
request applies, so its count is the size of the filtered set.

**Precondition:** Vault with the five catalog seed documents, which differ by
`doc_type` and by tag.

**Input:** `discover(mode="catalog", limit=0)` unfiltered, then filtered by
`doc_type`, then filtered by `tags`.

**Expected:**
- Each filtered count is smaller than the unfiltered count.
- Each count equals the `total_available`, and the row count, of the same
  filtered request at `limit=100`.

**Rationale:** A count that ignored filters would answer every existence check
with the vault's size.


### TEST-SAGE-BH-143: min_relevance does not rewrite a catalog total

**Artifact:** `sage/services/retrieval.py` (`_dispatch`)
**Category:** retrieval, catalog, count

**Decision:** The relevance threshold drops scored results below it and, for
scored modes, reports the surviving count. Catalog results carry no score, so
the threshold removes none of them, and the catalog total stays the filtered
`COUNT(*)` rather than being replaced by the size of the page.

**Precondition:** Vault with the five catalog seed documents.

**Input:** `discover(mode="catalog", min_relevance=0.5, limit=L)` for `L` in
`{0, 2}`.

**Expected:**
- `len(results) == L`
- `total_available` equals the total of the same request without
  `min_relevance`.

**Rationale:** Replacing the total with the page size reports zero for a
count-only request and breaks pagination for a paged one.


### TEST-SAGE-BH-144: an edge enumeration with limit=0 returns the count without rows

**Artifact:** `sage/models/schemas.py` (`DiscoverRequest.limit`), `sage/services/retrieval.py` (`_catalog_edges`)
**Category:** retrieval, catalog, edges, count

**Decision:** `limit=0` on the edges target is count-only, as on documents, and
the edge filters constrain the count. `limit=0` in any mode other than catalog
is refused with `mode_parameter_mismatch` naming catalog as the allowed mode;
on the facets target it is refused on the target axis, which rejects any limit.

**Precondition:** Twenty edges from one source document and one edge from
another.

**Input:** `discover(mode="catalog", target="edges", limit=0)` with and without
`filters={"source_id": <first source>}`.

**Expected:**
- `results == []` in both.
- `total_available == 20` filtered and `21` unfiltered.

**Rationale:** Edge enumeration reports its total from the same kind of
separate count, so the count-only spelling costs nothing to extend to it, and a
caller counting edges has the same reason to avoid a page of rows.


### TEST-SAGE-BH-145: deterministic retrieval with an empty heading path returns the text under no heading

**Artifact:** `sage/services/retrieval.py` (`_deterministic`)
**Category:** retrieval, deterministic

**Decision:** The empty heading path addresses text under no heading -- the text
before a document's first heading, or the whole body of a document with no
headings -- and deterministic retrieval admits it as it admits any other path.
An omitted `heading_path` is still refused as missing; only an explicit empty
string is admitted. A hit for that text carries a null `heading_path`, as the
scored arms render it.

**Precondition:** A markdown document ingested with a sentence before its first
heading and a `Guide` section after it.

**Input:** `discover(mode="deterministic", document_id=doc.id, heading_path="")`,
and the same request with `heading_path` omitted.

**Expected:**
- The empty path returns one hit whose `chunk_content` is the sentence before the
  heading and nothing under `Guide`; its `heading_path` and `relevance_score` are
  null.
- The omitted path is refused with `missing_heading_path`.

**Rationale:** A scored hit with a null `heading_path` can otherwise be read whole
only through `read_section`, while every other hit is read through the
deterministic request the hit guidance recommends.


### TEST-SAGE-BH-146: an empty heading path on a document with no text under no heading is heading_not_found

**Artifact:** `sage/services/retrieval.py` (`_deterministic`)
**Category:** retrieval, error_semantics

**Decision:** A document whose passages all sit under headings has nothing at the
empty path, and the request reports it as any other absent heading.

**Precondition:** A document with a `Guide` section and no text before it.

**Input:** `discover(mode="deterministic", document_id=doc.id, heading_path="")`

**Expected:**
- HTTP 404, `code: "heading_not_found"`
- The detail names `heading_path: ""`, and `available_headings` lists the
  document's headings without the empty path.

**Rationale:** Admitting the empty string must not turn an absent section into a
missing-parameter refusal or an empty success.


### TEST-SAGE-BH-147: an empty heading path reads a divided headingless body whole

**Artifact:** `sage/services/retrieval.py` (`_deterministic`)
**Category:** retrieval, deterministic, passages

**Decision:** A headingless body longer than the embedder's input bound is stored
as several passages of one section; the empty-path request returns that section
as one hit, whole and in order.

**Precondition:** One headingless document's passages written twice -- once under
a bound nothing exceeds, once under a bound that divides the body.

**Input:** `discover(mode="deterministic", document_id=doc.id, heading_path="")`
after each write.

**Expected:**
- One hit after each write, whose `chunk_content` equals
  `read_section(doc.id, "").section_text`.
- The divided write produced more passages than the undivided one.

**Rationale:** A read that returned the first passage of a divided section would
pass against an undivided one.

### TEST-SAGE-BH-148: chain defaults edge_type to supersedes

**Artifact:** `sage/sage_core_api.openapi.yaml` (chain endpoint)
**Category:** graph, chain

**Decision:** A chain request that names no `edge_type` walks `supersedes`, the
document's version history. An explicit `edge_type` still selects the walk.

**Precondition:** A three-document supersedes chain whose middle member also
carries a `references` edge to a document outside it.

**Input:** `chain(document_id: middle.id)` with no `edge_type`.

**Expected:**
- `ChainRequest(document_id=...)` resolves `edge_type` to `supersedes`.
- The chain holds exactly the three versions, oldest first, with the newest
  as `head_id`.

**Rationale:** The outside document is reachable only by `references`, so a
default that walked any other type would admit it, and a one-document chain
would pass whatever the default was.

## Ingest Containment, Reserved Schemas and Prompt-Surface Hardening

### TEST-SAGE-BH-149: A relative source escaping the storage root is refused

**Artifact:** `ingest_document`
**Category:** source containment
**Precondition:** `../outside.md` naming a real readable file, local and cloud profiles, both bindings.

**Expected:** `vault_source_path_refused`; nothing retained.

### TEST-SAGE-BH-150: The escape refusal does not depend on existence

**Artifact:** `ingest_document (real and dry run)`
**Category:** source containment
**Precondition:** `../outside.md` (present) and `../not-there.md` (absent).

**Expected:** Both refused with `vault_source_path_refused`; no hash in the response.

### TEST-SAGE-BH-151: A link inside the tree resolving outside is refused

**Artifact:** `ingest_document`
**Category:** source containment
**Precondition:** A symlink under `storage_root` to a file outside it (filesystem binding).

**Expected:** `vault_source_path_refused`.

### TEST-SAGE-BH-152: A relative source inside the tree still ingests

**Artifact:** `ingest_document`
**Category:** source containment (control)
**Precondition:** `docs/inside.md` under the storage root (planted in the store on the document-store binding).

**Expected:** Ingested with `source_path` `docs/inside.md`.

### TEST-SAGE-BH-153: A binding without a local tree ignores local disk

**Artifact:** `ingest_document`
**Category:** source containment
**Precondition:** A file present only at `storage_root` on local disk.

**Expected:** Document-store binding: `source_file_not_found`; filesystem binding: ingested.

### TEST-SAGE-BH-154: create_vault refuses a root outside the bound vault root

**Artifact:** `VaultRegistryService.create_vault`
**Category:** vault roots
**Precondition:** `storage_root` or `brain_root` set outside the bound root.

**Expected:** `VaultConfigValidationError`; no directory, declaration or registration.

### TEST-SAGE-BH-155: A root that walks out of the bound root, or is the root, is refused

**Artifact:** `VaultRegistryService.create_vault`
**Category:** vault roots
**Precondition:** `<root>/x/../../escaped` and `<root>` itself.

**Expected:** `VaultConfigValidationError` for both.

### TEST-SAGE-BH-156: Roots under the bound root create the vault

**Artifact:** `VaultRegistryService.create_vault`
**Category:** vault roots (control)
**Precondition:** Both roots under `<root>/<id>/`.

**Expected:** Registered; the sources directory exists.

### TEST-SAGE-BH-157: update_config refuses moving a root outside

**Artifact:** `VaultConfigService.update_config`
**Category:** vault roots
**Precondition:** A vault section moving `storage_root` outside the bound root, dry run and real.

**Expected:** `VaultConfigValidationError` both times.

### TEST-SAGE-BH-158: An unchanged legacy root is tolerated

**Artifact:** `VaultConfigService.update_config`
**Category:** vault roots (control)
**Precondition:** A vault declared with a root outside the bound root; an edit to its name only.

**Expected:** Accepted.

### TEST-SAGE-BH-159: Reserved schema names are refused

**Artifact:** `refuse_reserved_schema, drop_schema_statement, schema_statements`
**Category:** reserved schemas
**Precondition:** `public`, `information_schema`, `pg_*`, `cas_bff`, `_cas_migration`.

**Expected:** `ValueError` from each.

### TEST-SAGE-BH-160: Ordinary names resembling reserved ones are accepted

**Artifact:** `refuse_reserved_schema, drop_schema_statement`
**Category:** reserved schemas (control)
**Precondition:** `cas`, `test_vault`, `pgx`, `public_notes`, `cas_bff2`.

**Expected:** Accepted.

### TEST-SAGE-BH-161: The BFF session schema is reserved

**Artifact:** `refuse_reserved_schema`
**Category:** reserved schemas
**Precondition:** The default `schema` of `PostgresSessionStore`.

**Expected:** `ValueError`.

### TEST-SAGE-BH-162: create_vault refuses a reserved id

**Artifact:** `VaultRegistryService.create_vault`
**Category:** reserved schemas
**Precondition:** Ids `public`, `information_schema`, `pg_temp`, `cas_bff`.

**Expected:** `VaultConfigValidationError`; nothing initialized or created.

### TEST-SAGE-BH-163: delete_vault refuses a reserved id

**Artifact:** `delete_vault`
**Category:** reserved schemas
**Precondition:** `vault_id="public"` with a spy provisioner.

**Expected:** `ValueError`; no schema dropped.

### TEST-SAGE-BH-164: Identifier guards refuse a trailing newline

**Artifact:** `schema, extension, role, doc_type and tier3-key guards`
**Category:** identifier shape
**Precondition:** `abc` and `abc\n`.

**Expected:** The first accepted, the second refused, by each guard.

### TEST-SAGE-BH-165: An agent name with a trailing newline names no agent

**Artifact:** `agent_from_user_agent`
**Category:** identifier shape
**Precondition:** `claude-code/1.0` and `claude-code\n/1.0`.

**Expected:** `claude-code` and `None`.

### TEST-SAGE-BH-166: Frame markers and chat control literals are neutralized

**Artifact:** `wrap_source_document`
**Category:** abstraction frame
**Precondition:** Each frame marker and tokenizer added-token literal between ordinary words.

**Expected:** The literal is absent from the framed body; the surrounding words survive.

### TEST-SAGE-BH-167: Frame marker spelling variants are neutralized

**Artifact:** `wrap_source_document`
**Category:** abstraction frame
**Precondition:** Case and whitespace variants of both markers.

**Expected:** No marker variant survives in the body.

### TEST-SAGE-BH-168: Ordinary markup passes through unaltered

**Artifact:** `wrap_source_document`
**Category:** abstraction frame (control)
**Precondition:** HTML, comparison operators, a `<source>` tag and an unterminated `<|`.

**Expected:** The body equals the input.

### TEST-SAGE-BH-169: The framed source holds exactly one of each marker

**Artifact:** `wrap_source_document`
**Category:** abstraction frame
**Precondition:** Any text built from control literals and arbitrary text (property test).

**Expected:** Exactly one opening marker at the start and one closing marker at the end.

### TEST-SAGE-BH-170: Neutralization is idempotent

**Artifact:** `neutralize_source_text`
**Category:** abstraction frame
**Precondition:** Every control literal, neutralized once.

**Expected:** Neutralizing again changes nothing.

### TEST-SAGE-BH-171: A malformed doc_type is left out of the system prompt

**Artifact:** `_format_system_prompt`
**Category:** abstraction prompt
**Precondition:** doc_types with quotes and newlines, spaces, capitals, hyphens; empty; none.

**Expected:** The prompt equals the one rendered with no doc_type.

### TEST-SAGE-BH-172: A well-formed doc_type is substituted

**Artifact:** `_format_system_prompt`
**Category:** abstraction prompt (control)
**Precondition:** `steering_document`.

**Expected:** Substituted.

### TEST-SAGE-BH-173: The pinned literals cover the tokenizer

**Artifact:** `neutralize_source_text`
**Category:** abstraction frame
**Precondition:** Every added token of the cached local model tokenizer (skipped where not cached).

**Expected:** None survives neutralization.

### TEST-SAGE-BH-174: The encoded prompt holds only the template's control tokens

**Artifact:** `Qwen3AbstractionProvider._build_prompt`
**Category:** abstraction frame
**Precondition:** A document holding every added token, encoded with the cached tokenizer (skipped where not cached).

**Expected:** The multiset of added-token ids equals the one for an empty document.

### TEST-SAGE-BH-175: An external source is retained under a restricted name

**Artifact:** `ingest_document (both bindings)`
**Category:** retained names
**Precondition:** Names with a leading dash, backticks, `$`, `;`, a newline, and one of only unsafe characters.

**Expected:** Retained as the restricted form; `source` where no letter or digit remains.

### TEST-SAGE-BH-176: Ordinary names are retained unchanged

**Artifact:** `ingest_document`
**Category:** retained names (control)
**Precondition:** `Quarterly notes (draft) v2.md`.

**Expected:** Retained under the same name.

### TEST-SAGE-BH-177: The restricted name is safe and stable

**Artifact:** `safe_retained_name`
**Category:** retained names
**Precondition:** Arbitrary text (property test).

**Expected:** Non-empty, no unsafe character, no leading dash or dot, idempotent.

### TEST-SAGE-BH-178: Disposition headers carry no control characters

**Artifact:** `attachment_disposition`
**Category:** delivery headers
**Precondition:** Names holding CR LF, a tab and a NUL.

**Expected:** No control character in the header.

### TEST-SAGE-BH-179: An ordinary name is carried in the disposition as before

**Artifact:** `attachment_disposition`
**Category:** delivery headers (control)
**Precondition:** `sample.md`.

**Expected:** `attachment; filename="sample.md"`.

### TEST-SAGE-BH-180: Every content route builds its delivery headers through the helper

**Artifact:** `documents and transfer routers`
**Category:** delivery headers
**Precondition:** Each router module's source, and the helper's.

**Expected:** Each router calls `delivery_headers`, which calls `attachment_disposition`; no router hand-builds a disposition.

### TEST-SAGE-BH-181: A download recipe names the restricted form

**Artifact:** `recipe_filename`
**Category:** retained names
**Precondition:** `imports/-x `y`.md` and `imports/plain.md`.

**Expected:** `x _y_.md` and `plain.md`.

### TEST-SAGE-BH-182: Server instructions state the standing of document content

**Artifact:** `served MCP instructions`
**Category:** untrusted content
**Precondition:** The instructions the server is built with.

**Expected:** Contain the untrusted-content notice.

### TEST-SAGE-BH-183: Content-returning tools carry the notice

**Artifact:** `published tool descriptions`
**Category:** untrusted content
**Precondition:** search, get_document, read_projection, read_section, list_headings, traverse, chain.

**Expected:** Each description holds the notice within its first 2,048 characters.

### TEST-SAGE-BH-184: The local provider budgets the neutralized text

**Artifact:** `Qwen3AbstractionProvider.generate_abstract`
**Category:** abstraction frame
**Precondition:** A source holding `<|im_end|>`, with the truncation step recorded.

**Expected:** The text truncation measures holds no control literal and keeps the rest.

### TEST-SAGE-BH-185: create_vault refuses a timing log outside the bound vault root

**Artifact:** `VaultRegistryService.create_vault`
**Category:** vault roots
**Precondition:** `timing.log_path` outside the bound root, then under it.

**Expected:** The first refused with `VaultConfigValidationError`, the second created.


### TEST-SAGE-BH-186: create_vault refuses an id no schema can carry

**Artifact:** `VaultRegistryService.create_vault`
**Category:** reserved schemas
**Precondition:** Ids `my-vault` and `1vault`.

**Expected:** `VaultConfigValidationError`; no directory or declaration created.


### TEST-SAGE-BH-187: A failed create removes only the directories it created

**Artifact:** `VaultRegistryService.create_vault`
**Category:** vault roots
**Precondition:** A pre-existing storage root holding a file; initialization fails.

**Expected:** The pre-existing root and its file remain; the created brain root is removed.

### TEST-SAGE-BH-188: Neutralization is linear on whitespace runs

**Artifact:** `neutralize_source_text`
**Category:** abstraction frame
**Precondition:** A bracket followed by 40,000 spaces, newlines, or tab-space pairs.

**Expected:** Completes in under 0.5 s.


### TEST-SAGE-BH-189: Projection reads the store, not local disk, without a local tree

**Artifact:** `IngestionService._project_source`
**Category:** source containment
**Precondition:** A store-resident source and a different file at the same path on local disk.

**Expected:** Document-store binding projects the store copy; filesystem binding projects its tree.

### TEST-SAGE-BH-190: The provisioner refuses a reserved name before connecting

**Artifact:** `PostgresVaultStorageProvisioner`
**Category:** reserved schemas
**Precondition:** Vault id `public` on provision and on drop, with a connection class that fails if used.

**Expected:** `ValueError` naming the name reserved; no connection attempted.


### TEST-SAGE-BH-191: The evaluation tool's schema guard refuses a trailing newline

**Artifact:** `keyword_fidelity_eval._validate_schema`
**Category:** identifier shape
**Precondition:** `abc` and `abc\n`.

**Expected:** The first accepted, the second refused.


### TEST-SAGE-BH-192: A date segment with a trailing newline is not a date

**Artifact:** `FilenameParser.parse`
**Category:** identifier shape
**Precondition:** `Proj_2026-01-02_Title` and the same with a newline after the date.

**Expected:** The first yields the date; the second yields none.


### TEST-SAGE-BH-193: A colliding unsafe name is restricted too

**Artifact:** `ingest_document (both bindings)`
**Category:** retained names
**Precondition:** Two external files with different bytes under the same unsafe name.

**Expected:** The first is retained under the restricted name; the second under the restricted stem with a disambiguating suffix, with no unsafe character.

### TEST-SAGE-BH-194: The raw content route forbids sniffing and sandboxes the bytes

**Artifact:** `GET /sage_vaults/{vault_id}/documents/{document_id}/content`
**Category:** delivery headers
**Precondition:** An ingested Markdown source.

**Expected:** `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox`, alongside the existing derived `Content-Type`, `attachment` disposition and length. Control: the bytes still round-trip exactly.

### TEST-SAGE-BH-195: The transfer download route forbids sniffing and sandboxes the bytes

**Artifact:** `GET /download/{transfer_id}`
**Category:** delivery headers
**Precondition:** A source download recipe and a projection download recipe, each redeemed.

**Expected:** Both responses carry `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox`, alongside the `attachment` disposition. Control: the bytes still equal the recipe's promise.

### TEST-SAGE-BH-196: Declared date formats are enforced on every write

**Artifact:** `ingest_document`, `bulk_ingest_document`, `update_metadata` (both surfaces)
**Category:** typed metadata validation
**Precondition:** A doc_type declaring one nullable field `format: date-time`, one `format: date`, and one `format: uri`.

**Expected:** `yesterday`, a date-time without a timezone, and `2026-02-30` are refused with `tier3_schema_violation`, naming the field's path and what the format requires, on ingest, dry run, bulk ingest (that file only) and a metadata patch. Conforming values and null are accepted and read back exactly as written. The `uri` field takes any string. The refusal holds in an interpreter where no format library can be imported.

### TEST-SAGE-BH-197: One grammar decides in Python and in SQL

**Artifact:** `sage.temporal.conforms`, `tier3_temporal_key_sql`
**Category:** typed metadata validation
**Precondition:** A table of conforming and nonconforming dates and date-times, including the longest admitted fraction and a trailing newline.

**Expected:** The store yields a comparison key for exactly the values the grammar admits and NULL, never an error, for the rest. Date-time verdicts agree with the reference validator.

### TEST-SAGE-BH-198: Sorting on a date field is chronological

**Artifact:** `search` (catalog)
**Category:** typed metadata ordering
**Precondition:** Date-times mixing `Z`, offsets, whole seconds, milliseconds and microseconds, so text order differs from time order; documents lacking the field, holding null, and holding legacy values outside the format.

**Expected:** Values order by instant in both directions. Equal instants tie by document id, and paging returns each document once. Absent, null and legacy values sort last in both directions. A sort over doc_types declaring the field in different formats is refused with `invalid_parameter`. Control: a plain string field keeps text order.

### TEST-SAGE-BH-199: A date-time literal matches its instant

**Artifact:** `search` (typed metadata filter)
**Category:** typed metadata filtering
**Precondition:** One instant stored as `Z`, and another doc_type declaring the same field as a plain string.

**Expected:** Every spelling of the instant matches the document whose doc_type declares the format; the plain string matches only its identical text. A literal outside the format finds a legacy value by its text. Null and facets are unchanged.

### TEST-SAGE-BH-200: Range filters bound a declared date field

**Artifact:** `search` (typed metadata filter, every mode taking one)
**Category:** typed metadata filtering
**Precondition:** The BH-198 timeline, plus a doc_type storing the field without declaring it.

**Expected:** `gt`, `gte`, `lt` and `lte`, alone or combined, select by moment. Documents of a non-declaring doc_type and legacy values match no range. Catalog, keyword, semantic and facet slices agree. A malformed bound, an empty or mixed operator object, a range on a field not declared a date, and a range over differing declarations are each refused with `invalid_filter_shape`. Control: a dict on an object-typed field stays a literal.

### TEST-SAGE-BH-201: Document summaries carry the stored version token

**Artifact:** `DocumentSummary`, `DocumentSummaryLight`, `GraphStore.traverse`
**Category:** optimistic concurrency, catalog
**Precondition:** Documents whose token has advanced past the first version by different counts, so neither a default nor another document's token can match.

**Expected:** Full and light catalog rows equal `get_document` over MCP and REST. Scored, section, traversal and pending-metadata results, and a page degraded to light, equal it too. Two listings differ for exactly the document a metadata patch, lifecycle transition, supersession or content replacement touched, and are equal after pipeline work alone. A row's token is accepted as `expected_version` and `expected_head_version`, and refused as stale after an intervening change. A summary built without a token is refused. A page of three costs the store the same queries as a page of one.

### TEST-SAGE-BH-202: A recorded name is not given to other bytes

**Artifact:** `ingest_document`, `VaultSourceStore.retain_source` (both source bindings)
**Category:** source retention
**Precondition:** A document whose stored copy is missing, or was edited inside the vault.

**Expected:** Other bytes delivered under its filename, in any letter case, are stored under another name, whether the ingest is ordinary, superseding or a pinned forced re-ingest. A file edited inside the tree is copied under another name and left as it was. The document can then be restored at its recorded path and the audit is clean. A document's own missing copy returns to its own name, and an identical file is reused. A forced re-ingest that would move an unnamed document, and an unforced duplicate whose stored copy is missing, are refused with nothing stored.

### TEST-SAGE-BH-203: Overlapping writes cannot record one name for different bytes

**Artifact:** `GraphStore.insert_document`, `insert_with_supersede_atomic`, `update_document`
**Category:** source retention, concurrency
**Precondition:** Two writes naming one path for different bytes, each unaware of the other.

**Expected:** The second waits for the first, then is refused with `source_path_shared` and writes nothing. Control: writes naming different paths do not wait.

### TEST-SAGE-BH-204: Documents sharing a file are reported and can be separated

**Artifact:** `verify_vault_source_files`, `restore_vault_source_file`
**Category:** source integrity, repair
**Precondition:** Two documents made from different bytes whose records name one file.

**Expected:** The audit names each one's partner under `path_shared_with`. A restore that would overwrite the file is refused with `source_path_shared`, changing no file and no record. A pinned forced re-ingest gives one document its own file, and a restore of the other then leaves both sources intact and the audit clean. An archived document stays archived. A forced re-ingest that names no document is refused with `source_path_shared` for either one, and stores nothing. Control: documents made from the same bytes are not reported, and are restored together.

### TEST-SAGE-BH-205: A document type can store each paragraph as its own passage

**Artifact:** `document_types.doc_types[].split_paragraphs`, `divide_sections`
**Category:** passage division
**Precondition:** Sections whose paragraphs are short, blank, surrounded by blank lines, longer than the embedder takes, and separated by LF, CR LF or CR; a heading path that crowds out its text.

**Expected:** With the setting on, every paragraph that is not blank is a passage, however short. A blank line may hold spaces or tabs. In Word and PowerPoint each paragraph of the source is one, in an image each that recognition finds, and a table is one. Each row of a CSV file is one, and a PDF is cut where a page ends. Blank text stays with a neighbouring paragraph and the heading line is a paragraph of its own. A paragraph over the input limit is divided as it is without the setting. A section under a crowded heading stays whole. Passages keep their section's heading path and rejoin to its exact text. With the setting off or absent, passages and the identity they are recorded under equal fixed values taken before the setting existed.

### TEST-SAGE-BH-206: The type a document ends up with decides how it is split

**Artifact:** `ingest_document`
**Category:** passage division, document type resolution
**Precondition:** One doc_type has the setting on and another has it off.

**Expected:** A type supplied by the caller, read from the filename, inherited from a predecessor or defaulted to `misc` each decides the split. Control: the same routes to a type with the setting off store whole sections.

### TEST-SAGE-BH-207: Splitting paragraphs does not change what is read

**Artifact:** `read_projection`, `read_section`, `list_headings`, `search` (deterministic)
**Category:** passage division, reads
**Precondition:** The same source stored with the setting on and off, and a spreadsheet.

**Expected:** Projection text, headings and every section read are equal. A spreadsheet's passages and recorded identity are equal with the setting on or off.

### TEST-SAGE-BH-208: Stored passages change only when a document is processed again

**Artifact:** `update_metadata`, `recompute_pipeline`, `ingest_document` (`force`)
**Category:** passage division, processing allowance
**Precondition:** A processed document whose type's setting is then changed, or which is given a type with the other setting. Each case runs in both directions.

**Expected:** The change alone leaves passages as they were. `recompute_pipeline` without a decision is refused with `processing_allowance_unavailable` and changes nothing; with one it applies the current type's setting. A forced re-ingest that changes to a type splitting differently proceeds. One that meets only a changed setting is refused. A type given to the document while a forced re-ingest or a recompute reads the source is the one judged, also when the recompute runs only if something changed. An edit to the document does not wait while its recompute waits for the worker that makes every document's passages. A change made while work is queued does not alter that work.

### TEST-SAGE-BH-209: Maintenance keeps the way a document was split

**Artifact:** `migrate_vault`, `scripts/reindex_chunks_with_heading_context.py`, `scripts/reproject_active_documents.py`, startup recovery
**Category:** passage division, migration, recovery
**Precondition:** One document stored split and one stored whole, after which the setting is changed for both.

**Expected:** Dividing passages over the input limit, storing text before the first heading, the reindex and reprojection scripts, restoring lost vectors and comparing passages with a new projection all use the way each document was split. Interrupted indexing resumes under the split its allowance was opened for.

### TEST-SAGE-BH-210: Paragraphs left without vectors are reported

**Artifact:** `processing_coverage.passage_embeddings`
**Category:** passage division, processing coverage
**Precondition:** A split document with more paragraphs than its embedding allowance covers.

**Expected:** Coverage is `limited`, counts the paragraphs with and without vectors, and carries `selection_budget`. Every paragraph is still stored and searchable by keyword. A paragraph that is only a number or a date is embedded like any other. Control: the same document stored whole is completely embedded.

### TEST-SAGE-BH-211: A configuration's metadata schema refers only to what it may resolve

**Artifact:** `create_vault`, `update_vault_config`
**Category:** vault configuration, typed metadata
**Precondition:** A `metadata_schema` carrying one reference: outside the schema, absolute, relative or against its own `$id`; dynamic; inside a definition; behind a keyword that holds no subschema; naming nothing; to something that is not a valid schema; or back to itself. Some schemas declare an older dialect, at the root or inside.

**Expected:** Each is refused with `vault_config_validation_error`, naming the doc_type and the reference. Nothing is retrieved and the served configuration is unchanged. Controls: a pointer, an anchor, a bundled resource, a published dialect, a recursive reference, an anchor beside an older `$schema`, a property named `$ref` and a `$ref` inside `const` are accepted.

### TEST-SAGE-BH-212: A stored reference that cannot be followed refuses what needs it

**Artifact:** `ingest_document`, `update_metadata`, `search`
**Category:** typed metadata
**Precondition:** A vault stored with a `metadata_schema` whose reference leads outside it, to nothing, to something that is not a schema, or back to itself.

**Expected:** The vault loads and serves. An ingest or a metadata update whose payload needs the reference is refused with `tier3_schema_violation` naming it, and nothing is retrieved. A list operator on the field is refused with `invalid_filter_shape`. An ingest without typed metadata succeeds.

### TEST-SAGE-BH-213: Filters and configuration reads follow the references a schema may use

**Artifact:** `search`, `update_vault_config`
**Category:** typed metadata
**Precondition:** A field declared as a list through a published dialect; a schema with thousands of anchors and references.

**Expected:** `contains` works on the field. The large configuration is accepted within seconds.
