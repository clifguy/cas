# SAGE Adapter Tests

Tier 2 behavioral tests for production adapter implementations across the
adapter surface: nomic-embed-text EmbeddingProvider, Qwen3 AbstractionProvider
(eager and lazy loading paths), and the source adapters (Markdown, Docx,
Xlsx, Word template `.dotx`, PDF). Content-store adapter tests (formerly
Sections 2 and 10, embedded LanceDB) are retired along with the embedded
storage backend (CAS-ADR-042); the Postgres content-store adapter's
behavioral coverage lives in `tests/sage/test_content_store_postgres.py`.

These tests validate that the concrete adapter implementations satisfy the
abstract interfaces defined in `sage/adapters/interfaces.py` (for retrieval
and abstraction adapters) and `sage/source_adapters/base.py` (for source
adapters) with real storage and real artifacts. Distinct from the SAGE
behavioral tests (TEST-SAGE-BH-*), which validate service-layer logic
against these same interfaces using stubs.

Each test encodes a design decision made during adapter specification.
Tests are grouped by adapter in implementation dependency order: embedding
provider first, then abstraction, then source adapters in the order they
were added to the codebase.

Test environment: source adapter tests construct artifacts in `tmp_path` and
exercise the adapter directly without going through the ingestion pipeline.

---

## 1. nomic-embed-text EmbeddingProvider

### TEST-SAGE-AD-001: Embedding dimension is 768

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider)
**Category:** shape
**Decision:** nomic-embed-text produces 768-dimensional vectors. The provider validates this at init by embedding a probe text.

**Precondition:** nomic-embed-text model available via sentence-transformers.

**Input:** `embed(["The report claims a novel method for data synchronization."])`

**Expected:**
- Returns a list containing one vector
- The vector has exactly 768 elements
- All elements are floats

**Rationale:** The LanceDB content store schema defines a fixed-size vector column
of 768 dimensions. A dimension mismatch between embedding provider and content
store would cause silent index corruption or runtime errors. Fail-fast validation
at init prevents this.

### TEST-SAGE-AD-002: Batch embedding preserves input order

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider.embed)
**Category:** batch
**Decision:** N input texts produce N output vectors in the same order.

**Precondition:** Provider initialized.

**Input:** `embed(["alpha", "beta", "gamma"])`

**Expected:**
- Returns exactly 3 vectors
- Each vector has 768 dimensions
- The vector for "alpha" is at index 0, "beta" at index 1, "gamma" at index 2

**Rationale:** The ingestion pipeline zips chunks with their embeddings by index
position (`sage/services/ingestion.py`). Order mismatch would assign wrong
embeddings to chunks, degrading retrieval quality silently.

### TEST-SAGE-AD-003: Same text produces identical embeddings

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider.embed)
**Category:** determinism
**Decision:** Embedding is deterministic for the same input text.

**Precondition:** Provider initialized.

**Input:** Call `embed(["reproducibility test"])` twice.

**Expected:**
- Both calls return vectors that are element-wise identical (within floating-point tolerance of 1e-6)

**Rationale:** Deterministic embeddings ensure that re-indexing a document produces
the same vectors, and that query embeddings are stable across identical queries.
Non-determinism would cause retrieval inconsistency.

### TEST-SAGE-AD-004: Output vectors are L2-normalized

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider.embed)
**Category:** normalization
**Decision:** All output vectors have L2 norm approximately equal to 1.0. Enforced via `normalize_embeddings=True` in sentence-transformers.

**Precondition:** Provider initialized.

**Input:** `embed(["Short text.", "A significantly longer passage with multiple sentences about various topics including report law, data management, and retrieval systems."])`

**Expected:**
- For each output vector, `sqrt(sum(v_i^2))` is within 1e-4 of 1.0

**Rationale:** The LanceDB content store uses cosine distance for vector search.
With L2-normalized vectors, cosine similarity reduces to dot product, which is
both faster and numerically stable. Non-normalized vectors would produce incorrect
similarity rankings.

### TEST-SAGE-AD-005: Similar texts have higher cosine similarity than dissimilar texts

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider.embed)
**Category:** similarity
**Decision:** The embedding model captures semantic similarity.

**Precondition:** Provider initialized.

**Input:** Embed three texts:
- A: "The document describes a method for synchronizing health records."
- B: "A technique for keeping medical data in sync across systems."
- C: "The basketball team scored 47 points in the first half."

**Expected:**
- `cosine_similarity(A, B) > cosine_similarity(A, C)`
- `cosine_similarity(A, B) > cosine_similarity(B, C)`

**Rationale:** Semantic similarity is the foundation of the retrieval subsystem.
If the embedding model fails to distinguish semantically related from unrelated
texts, vector search produces meaningless results. This is a smoke test, not a
comprehensive quality evaluation (that is the role of verify_vault_retrieval).

### TEST-SAGE-AD-006: Empty input returns empty output

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider.embed)
**Category:** edge_case
**Decision:** `embed([])` returns `[]` immediately with no model invocation.

**Precondition:** Provider initialized.

**Input:** `embed([])`

**Expected:**
- Returns an empty list `[]`
- No model inference occurs (completes in under 1ms)

**Rationale:** The ingestion pipeline could encounter a document with no content
chunks (e.g., a file with only metadata and no body text). The embedding provider
should handle this gracefully rather than passing an empty batch to the model,
which could raise an error or return unexpected shapes.

### TEST-SAGE-AD-007: Single text input works correctly

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider.embed)
**Category:** edge_case
**Decision:** A batch of one text is a valid input.

**Precondition:** Provider initialized.

**Input:** `embed(["single input"])`

**Expected:**
- Returns a list containing exactly one vector
- The vector has 768 dimensions and is L2-normalized

**Rationale:** Query embedding in the retrieval service always passes a single
text (`sage/services/retrieval.py`). This must work correctly as a batch of one.

### TEST-SAGE-AD-008: Provider init fails fast if model unavailable

**Artifact:** `sage/adapters/interfaces.py` (EmbeddingProvider)
**Category:** initialization
**Decision:** The provider loads the model eagerly at `__init__` and raises an error if the model cannot be loaded.

**Precondition:** Attempt to initialize with a non-existent model name.

**Input:** Construct provider with `model_name="nonexistent-model-xyz"`.

**Expected:**
- Raises an exception during `__init__` (not deferred to first `embed` call)
- Error message includes the model name

**Rationale:** Deferred loading would allow the vault to initialize successfully
but fail on the first ingestion or query, which is harder to diagnose. Eager
loading surfaces configuration errors at startup.

---

## 2. LanceDB ContentStore (RETIRED)

Covered the embedded LanceDB content-store binding (AD-009..AD-025,
AD-098..AD-106), retired along with the embedded storage backend
(CAS-ADR-042). The Postgres content-store adapter's behavioral coverage
lives in `tests/sage/test_content_store_postgres.py`; the has_chunks
existence-probe contract (formerly AD-098/AD-099, see Section 10 below)
is covered there by `test_has_chunks`.

---


## 3. Qwen3 AbstractionProvider

Tests for the production abstraction provider: the committed default
abstraction model in `sage/config.yaml` via MLX on Apple Silicon. The provider implements the single-method
`AbstractionProvider` interface (`generate_abstract(text, max_tokens) -> str`).

These tests validate local LLM inference behavior. They are slower than the
embedding and content store tests (model load + generation latency) and should
be marked accordingly in the test runner.

Test environment: requires MLX and the weights of the committed default
abstraction model (`sage/config.yaml`) available locally. Tests that validate model output quality use
conservative assertions (non-empty, bounded length, semantic relevance smoke
test) rather than exact string matching, since LLM output is inherently
variable across model versions.

### TEST-SAGE-AD-026: Provider init succeeds without loading model (lazy loading)

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider)
**Category:** initialization
**Decision:** The provider defers MLX model loading to first use. Construction
stores configuration only; no weights are loaded. The model loads on the first
`generate_abstract()` call, with a probe validation at that point. This caps
baseline memory when abstraction has not yet been needed.

**Precondition:** the committed default abstraction model's weights (`sage/config.yaml`) available locally.

**Input:** Construct a Qwen3AbstractionProvider with valid model ID.

**Expected:**
- Construction completes without error
- No MLX model is loaded into memory at construction time
- First `generate_abstract()` call triggers model load and succeeds

**Negative input:** Construct with `model_id="nonexistent-model-xyz"`.

**Negative expected:**
- Construction completes without error (no load yet)
- First `generate_abstract()` call raises RuntimeError
- Error message includes the model ID

**Rationale:** Lazy loading reduces baseline memory by ~16-20 GB when abstraction
is enabled but has not yet been invoked. Fail-fast still occurs, just on first
use rather than at startup. For bulk ingest, the first document triggers the
load; subsequent documents reuse the loaded model.

### TEST-SAGE-AD-027: Generated abstract is a non-empty string

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** output_shape
**Decision:** `generate_abstract` always returns a non-empty string on success.

**Precondition:** Provider initialized with valid model.

**Input:** `generate_abstract("The document describes a method for synchronizing
patient health records across distributed clinical systems using a
conflict-free replicated data type (CRDT). The approach ensures eventual
consistency while preserving the causal ordering of clinical events.", 200)`

**Expected:**
- Returns a `str`
- Length is greater than 0 after stripping whitespace
- Contains no leading/trailing whitespace

**Rationale:** The document record stores `semantic_abstract` as a nullable
string. A null value means "not yet generated" (pipeline in progress or
abstraction skipped). An empty string would be ambiguous -- indistinguishable
from a generation failure that returned empty output. The provider must return
substantive content or raise an exception.

### TEST-SAGE-AD-028: Output respects max_tokens upper bound

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** output_constraint
**Decision:** The returned abstract does not exceed `max_tokens` in token count.
The provider passes `max_tokens` as the generation limit to the MLX inference
call.

**Precondition:** Provider initialized with valid model.

**Input:** `generate_abstract(long_document_text, 100)` where
`long_document_text` is a multi-paragraph technical passage (500+ words).

**Expected:**
- The returned abstract, when tokenized by the model's tokenizer, contains
  at most 100 tokens
- The abstract is still coherent (not truncated mid-word or mid-sentence)

**Rationale:** The vault schema defines `max_abstract_tokens` with a minimum of
50. The Example Portfolio vault sets this to 500. The provider must honor this bound
to ensure abstracts are consistently sized for retrieval and display. The
model's generation parameters (not post-hoc truncation) should enforce this,
so output remains coherent at the boundary.

### TEST-SAGE-AD-029: Same input produces identical output (deterministic)

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** determinism
**Decision:** Same text + same max_tokens produces the same abstract.
Achieved by setting temperature=0 (or equivalent greedy decoding) in the MLX
inference configuration.

**Precondition:** Provider initialized with valid model.

**Input:** Call `generate_abstract(sample_text, 200)` twice with the same input.

**Expected:**
- Both calls return identical strings

**Rationale:** Deterministic output ensures that re-ingesting the same document
(force re-ingestion, BH-019) produces the same abstract. Non-determinism would
cause the semantic_abstract field to change on re-ingestion even when the
source content has not changed, creating spurious update noise.

### TEST-SAGE-AD-030: Short input produces a valid abstract

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** edge_case
**Decision:** Very short input text (a few words or a single sentence) produces
a valid non-empty abstract without error.

**Precondition:** Provider initialized with valid model.

**Input:** `generate_abstract("Brief note about record linkage.", 200)`

**Expected:**
- Returns a non-empty string
- No exception raised

**Rationale:** Some documents may have minimal content after projection (e.g.,
a short note or a stub document). The provider must handle this gracefully.
The abstract may be shorter than max_tokens -- that is correct behavior for
low-density input.

### TEST-SAGE-AD-031: Long input does not crash

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** edge_case
**Decision:** Input text exceeding the model's context window is handled without
raising an unrecoverable error. The provider truncates input to fit the context
window before generation.

**Precondition:** Provider initialized with valid model.

**Input:** `generate_abstract(very_long_text, 200)` where `very_long_text` is
50,000+ characters of repeated technical prose.

**Expected:**
- Returns a non-empty string (abstract of the truncated input)
- No exception raised
- The abstract reflects content from the beginning of the input (truncation
  preserves leading content, not trailing)

**Rationale:** EXAMPLE report documents can be lengthy. While the pipeline-level
existing-abstract bypass (planned for step 20) will reduce how often long
documents reach the LLM, the provider must not crash when they do. Truncation
is preferred over failure because the leading content of a well-structured
document (title, abstract, introduction) typically carries the highest
information density.

### TEST-SAGE-AD-032: Abstract is semantically related to input

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** quality
**Decision:** The generated abstract contains concepts present in the source
text. This is a smoke test, not a comprehensive quality evaluation.

**Precondition:** Provider initialized with valid model. Embedding provider
initialized (for similarity measurement).

**Input:** `generate_abstract(technical_passage_about_health_records, 200)`

**Expected:**
- Embed both the input text and the generated abstract using the embedding
  provider
- `cosine_similarity(input_embedding, abstract_embedding) > 0.5`
- The abstract mentions at least one key concept from the input (verified by
  keyword overlap, not exact substring matching)

**Rationale:** Analogous to AD-005 (semantic similarity smoke test for
embeddings). If the abstraction provider generates text unrelated to the input,
the semantic_abstract field becomes noise rather than a useful retrieval signal.
This test catches catastrophic model failures (wrong prompt template,
garbled output) without asserting specific wording.

### TEST-SAGE-AD-033: LLM runtime error propagates as exception

**Artifact:** `sage/adapters/interfaces.py` (AbstractionProvider.generate_abstract)
**Category:** error_handling
**Decision:** If the MLX inference fails mid-generation (out of memory, model
corruption, hardware error), the exception propagates to the caller. The
provider does not catch and swallow LLM errors.

**Precondition:** Provider initialized with valid model, then model state
corrupted or inference forced to fail (e.g., via monkey-patching the MLX
generate call to raise RuntimeError).

**Input:** `generate_abstract("any text", 200)` with inference rigged to fail.

**Expected:**
- Raises an exception (RuntimeError or subclass)
- Exception message describes the failure
- No partial or empty string is returned

**Rationale:** The ingestion pipeline (BH-024) depends on the exception to set
`pipeline_status: "failed"` and record `pipeline_error`. If the provider
swallows the error and returns empty or partial output, the pipeline would
incorrectly mark the document as `abstraction_complete` with a degraded
abstract, violating the strict quality gate.

---

## 4. Markdown Adapter -- Source Provenance

### TEST-SAGE-AD-034: Markdown adapter extracts source_modified_at from file mtime

**Artifact:** `sage/source_adapters/markdown_adapter.py` (MarkdownAdapter.project)
**Category:** provenance, metadata
**Decision:** The markdown adapter calls `source_path.stat()` to extract the
file's `st_mtime` and includes it in `ProjectionResult.metadata` as an
ISO 8601 string keyed as `"source_modified_at"`.

**Precondition:** Temporary markdown file created with a known modification
time (set via `os.utime` for determinism).

**Input:** `adapter.project(source_path)`

**Expected:**
- `result.metadata["source_modified_at"]` is a string
- Parsing it with `datetime.fromisoformat()` succeeds
- The parsed datetime is timezone-aware (UTC)
- The parsed datetime matches the file's `st_mtime` (within 1-second tolerance)

**Rationale:** File-based adapters are the natural point to extract filesystem
metadata. Centralizing this in the ingestion service would couple it to
filesystem assumptions that don't apply to all adapter types (e.g., future
API-based adapters). The ISO 8601 string format keeps `ProjectionResult.metadata`
serializable without importing datetime into the base adapter module.

---

## 5. Docx Source Adapter

Tier 2 behavioral tests for `sage/source_adapters/docx_adapter.py`
(DocxAdapter). The adapter parses Word document structure via python-docx:
heading extraction from paragraph styles via configurable
`heading_style_map`, table extraction as pipe-delimited text rows, body
paragraphs attached to the nearest preceding heading, content hashing of
raw `.docx` bytes, source-modified provenance via file mtime, and a
`_NumberingEngine` that computes rendered heading number prefixes from
Word numbering definitions (decimal, upperRoman, lowerRoman, upperLetter,
lowerLetter) with counter reset on parent level increment.

These tests exercise the `.docx` branch only. Template (`.dotx`) handling
is specified separately in section 7.

### TEST-SAGE-AD-035: Basic projection returns valid ProjectionResult

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, shape
**Decision:** A `.docx` with one `Heading 1` and one body paragraph
projects to a non-empty `ProjectionResult` with non-empty `text`, exactly
one heading, a 64-character SHA-256 `content_hash`, `title` resolved
from the filename stem (no `Title`-styled paragraph present), and
`adapter_version == DocxAdapter.VERSION`.

**Precondition:** A `.docx` constructed with one paragraph styled
`Heading 1` ("Introduction") and one plain paragraph.

**Input:** `adapter.project(path)`.

**Expected:**
- `result.text` is a non-empty `str`.
- `len(result.headings) == 1` and `result.headings[0].text == "Introduction"`.
- `result.content_hash` is a 64-char hex string.
- `result.title == "basic"` (the filename stem).
- `result.adapter_version == DocxAdapter.VERSION`.

**Rationale:** The basic-shape test guarantees that the simplest
non-trivial input produces a fully-populated projection. Failures here
indicate a broken adapter contract rather than a feature-specific bug.

### TEST-SAGE-AD-036: Heading extraction uses heading_style_map config

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** configuration, headings
**Decision:** Callers can map any paragraph style to any heading level by
passing `config={"heading_style_map": {<style_name>: <level>, ...}}`.
The adapter does not hard-code which paragraph styles count as headings.

**Precondition:** A `.docx` with one paragraph styled `Title` and one
plain body paragraph.

**Input:** `adapter.project(path, config={"heading_style_map": {"Title": 1}})`.

**Expected:**
- `len(result.headings) == 1`.
- `result.headings[0].level == 1` and `result.headings[0].text == "My Title"`.

**Rationale:** Report and contract templates use `Title` as the
top-level heading; clinical templates use custom styles like
`USPTO Section`. A configurable map is the only way to handle this
without per-vault adapter forks.

### TEST-SAGE-AD-037: Default heading styles work without explicit config

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** configuration, defaults
**Decision:** When `config` omits `heading_style_map`, the adapter
falls back to `Heading 1` through `Heading 9` mapped to levels 1-9 (the
standard Word style identifiers).

**Precondition:** A `.docx` with paragraphs styled `Heading 1`,
`Heading 2`, `Heading 3` ("Level One", "Level Two", "Level Three").

**Input:** `adapter.project(path)` (no config).

**Expected:**
- `len(result.headings) == 3`.
- Levels are 1, 2, 3 in order.

**Rationale:** Most Word documents use the stock heading styles. The
default keeps the simple case zero-config and surfaces typed levels for
the heading hierarchy logic in subsequent tests.

### TEST-SAGE-AD-038: Heading hierarchy paths use ' > ' separator

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** headings, hierarchy
**Decision:** `HeadingNode.path` for a heading is the breadcrumb of all
its ancestors plus its own text, joined by `" > "`. The root heading's
path is just its own text.

**Precondition:** A `.docx` with `Chapter` (H1), `Section` (H2),
`Subsection` (H3) in order.

**Input:** `adapter.project(path)`.

**Expected:**
- `result.headings[0].path == "Chapter"`.
- `result.headings[1].path == "Chapter > Section"`.
- `result.headings[2].path == "Chapter > Section > Subsection"`.

**Rationale:** Path strings are the durable cross-adapter identifier
used by `read_section`, `read_projection`, and the heading-
prefix retrieval contract (AD-020 through AD-022). The separator must
be stable; downstream consumers split on `" > "`.

### TEST-SAGE-AD-039: Title priority: Title style > filename > key terms

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** title_extraction
**Decision:** Title resolution follows a three-step priority chain:
1. The first paragraph styled `Title` (Word's stock title style).
2. The filename stem, if non-empty after stripping the extension.
3. Stop-word-filtered key terms (up to 6) from the first body paragraph
   when neither of the above produces a usable title (filename is
   degenerate, e.g., `.docx` with no stem).

**Precondition:** Three fixture cases:
- Case 1: `.docx` named `AuthoritativeAccumulator.docx` containing a
  `Title`-styled paragraph "Formal Document Title" and an `H1`
  "System Architecture".
- Case 2: `.docx` named `AuthoritativeAccumulator.docx` with `H1`
  "Introduction" and a body paragraph (no `Title` style).
- Case 3: `.docx` named `.docx` (degenerate filename) with `H1`
  "Abstract" and a body paragraph mentioning "authoritative
  accumulator", "clinical normalization", and stop words.

**Input:** `adapter.project(path)` for each case.

**Expected:**
- Case 1: `result.title == "Formal Document Title"`.
- Case 2: `result.title == "AuthoritativeAccumulator"`.
- Case 3: `"authoritative" in result.title.lower()` and `"the"` is not
  among the lower-cased title's whitespace-split tokens.

**Rationale:** Report documents use the `Title` paragraph style for
their actual title; `H1` is typically a generic section heading
("System Architecture", "Introduction") that misleads search. The
key-terms fallback is the last-resort path for the rare case where
neither a `Title` style nor a meaningful filename stem is available.

### TEST-SAGE-AD-040: content_hash is SHA-256 of raw .docx bytes

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** identity, provenance
**Decision:** `result.content_hash` is the SHA-256 hex digest of the
raw `.docx` file bytes (the OPC ZIP package), not of the extracted
text or any normalized form.

**Precondition:** A `.docx` with arbitrary content saved to disk.

**Input:** Compute `hashlib.sha256(path.read_bytes()).hexdigest()`,
then call `adapter.project(path)`.

**Expected:** `result.content_hash` equals the expected hash.

**Rationale:** Content-hash equality drives the duplicate-ingest gate
(BH-133). Hashing raw bytes makes two ingests of the same physical
file equivalent; hashing extracted text would treat reformatted
duplicates as distinct, which is the wrong answer for change
detection.

### TEST-SAGE-AD-041: source_modified_at extracted from file mtime

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** provenance
**Decision:** `result.metadata["source_modified_at"]` is an ISO 8601
timezone-aware string derived from `path.stat().st_mtime`, parsed via
`datetime.fromisoformat`.

**Precondition:** A `.docx` whose mtime is set to a known UTC datetime
(e.g., 2023-06-15 12:00:00 UTC) via `os.utime`.

**Input:** `adapter.project(path)`.

**Expected:**
- `"source_modified_at"` is a key in `result.metadata`.
- `datetime.fromisoformat(result.metadata["source_modified_at"])`
  parses successfully and has a non-None `tzinfo`.
- The parsed datetime is within one second of the known mtime.

**Rationale:** Source-modified provenance is set by every file-based
adapter so the ingestion service can populate
`Document.source_modified_at` (BH-049 through BH-052). The ISO 8601
string keeps `ProjectionResult.metadata` JSON-serializable.

### TEST-SAGE-AD-042: Table content extracted as pipe-delimited text rows

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, tables
**Decision:** Word tables are rendered as Markdown-style pipe-delimited
rows in the projected text: `"| cell | cell | ... |"` per row, header
row included.

**Precondition:** A `.docx` with one `H1` "Data Section" and one table
with rows `[["Name", "Value"], ["alpha", "1"], ["beta", "2"]]`.

**Input:** `adapter.project(path)`.

**Expected:**
- `"| Name | Value |"` is in `result.text`.
- `"| alpha | 1 |"` is in `result.text`.
- `"| beta | 2 |"` is in `result.text`.

**Rationale:** Pipe-delimited rows are readable by both BM25 keyword
search (token-level) and the abstraction provider (the format reads as
intentional structure, not as garbled text). Skipping tables would
silently drop the most information-dense parts of report claim charts
and clinical reference tables.

### TEST-SAGE-AD-043: Mixed headings, paragraphs, tables in correct order

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, ordering
**Decision:** Body paragraphs and tables that appear between two
headings attach to the preceding heading's `content`. The text emerges
in document order, not in any reordered or grouped layout.

**Precondition:** A `.docx` with: `H1` "Overview", body "Intro
paragraph.", a 2x2 table, `H2` "Details", body "Detail paragraph."

**Input:** `adapter.project(path)`.

**Expected:**
- `len(result.headings) == 2`; texts are `"Overview"` then `"Details"`.
- `result.headings[0].content` contains both `"| A | B |"` and
  `"Intro paragraph."` (the table and paragraph between H1 and H2
  attach to "Overview").

**Rationale:** Section-level retrieval (`read_section`) and
heading-prefix queries (AD-020) depend on body content being attached
to the right heading. Mis-attribution would surface the wrong
neighborhood to an agent trying to read a specific section.

### TEST-SAGE-AD-044: Empty document produces valid result with filename title

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** edge_case
**Decision:** A `.docx` containing no paragraphs at all projects
successfully: empty headings list, valid content hash, filename-stem
title.

**Precondition:** A `.docx` with no paragraphs, saved to a path whose
stem is `empty_doc`.

**Input:** `adapter.project(path)`.

**Expected:**
- `result.title == "empty_doc"`.
- `result.headings == []`.
- `result.text` is a `str` (may be empty or whitespace).
- `result.content_hash` is a non-empty `str`.

**Rationale:** Empty Word documents are uncommon but real (e.g., a
freshly-saved file that has not been written to). The adapter must
not crash; the empty-text consequence is handled by BH-134
(abstraction_skipped) one stage downstream.

### TEST-SAGE-AD-045: Custom heading_style_map overrides defaults

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** configuration
**Decision:** When `config["heading_style_map"]` is supplied, custom
entries are added to (not replacing) the default mapping. A document
using both `Title` (mapped via config to level 1) and `Heading 1`
(level 1 via default) produces both as level-1 headings.

**Precondition:** A `.docx` with `Title`-styled "Custom Top" and
`Heading 1`-styled "Standard H1".

**Input:** `adapter.project(path, config={"heading_style_map": {"Title": 1}})`.

**Expected:**
- One heading with text "Custom Top" at level 1.
- One heading with text "Standard H1" at level 1.

**Rationale:** Replacing the default map would force callers to repeat
the standard `Heading 1`..`Heading 9` entries every time they wanted
to add one extra style. Additive merge keeps the common case terse.

### TEST-SAGE-AD-046: Non-heading paragraphs appear as content under nearest heading

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, content_attachment
**Decision:** Each body paragraph attaches to the most recently seen
heading. Paragraphs preceding any heading would be unattached (this
fixture exercises only the post-heading case).

**Precondition:** A `.docx` with: `H1` "Section A", body "First body
paragraph.", body "Second body paragraph.", `H1` "Section B", body
"Third body paragraph."

**Input:** `adapter.project(path)`.

**Expected:**
- Both "First body paragraph." and "Second body paragraph." appear in
  `result.headings[0].content`.
- "Third body paragraph." appears in `result.headings[1].content`.
- "First body paragraph." does NOT appear in
  `result.headings[1].content`.

**Rationale:** The "nearest preceding heading" rule is the canonical
attachment rule for Markdown and DocBook; matching it here keeps
section semantics consistent across source formats.

### TEST-SAGE-AD-047: adapter_version matches DocxAdapter.VERSION

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.VERSION)
**Category:** versioning
**Decision:** Every `ProjectionResult` carries
`adapter_version == DocxAdapter.VERSION` (the class constant). The
adapter does not synthesize the version per call.

**Precondition:** Any `.docx`.

**Input:** `adapter.project(path)`.

**Expected:** `result.adapter_version == DocxAdapter.VERSION`.

**Rationale:** Adapter version is recorded on each `Document` so a
later projection-format change can be detected and re-projected
documents identified. Sourcing the value from the class constant
guarantees the adapter cannot lie about its own version.

### TEST-SAGE-AD-048: Decimal heading numbering prepended to heading text

**Artifact:** `sage/source_adapters/docx_adapter.py` (_NumberingEngine)
**Category:** numbering, projection
**Decision:** When a heading paragraph carries a `numPr` referencing
an abstract numbering definition with `numFmt="decimal"`, the rendered
number ("1", "1.1", "2.1.3") is prepended to the heading text with a
single space.

**Precondition:** A `.docx` with a decimal numbering definition (`numId
100`, abstract num with `numFmt=decimal` at ilvls 0..2) and three
headings: `H1` "Introduction" (ilvl 0), `H1` "Background" (ilvl 0),
`H2` "Definitions" (ilvl 1), all referencing `numId 100`.

**Input:** `adapter.project(path)`.

**Expected:**
- `result.headings[0].text == "1 Introduction"`.
- `result.headings[1].text == "2 Background"`.
- `result.headings[2].text == "2.1 Definitions"`.

**Rationale:** Word renders numbered headings with the prefix visible
to the human reader; without it, the projected text loses the
heading's rendered identity. Report claims and clinical procedures
routinely cross-reference "Section 2.1", and the prefix must be
present in the text for those references to resolve via search.

### TEST-SAGE-AD-049: Child counters reset when parent level increments

**Artifact:** `sage/source_adapters/docx_adapter.py` (_NumberingEngine)
**Category:** numbering, counter_state
**Decision:** When the engine sees a heading at a parent level after
having emitted children at a deeper level, the deeper-level counter
resets to zero so the next child starts at `.1` rather than continuing.

**Precondition:** A `.docx` using `numId 100` (decimal numFmt) with
heading sequence: H1 "Part A", H2 "Sub One", H2 "Sub Two", H1 "Part B",
H2 "Sub One Again".

**Input:** `adapter.project(path)`.

**Expected:**
- "1 Part A", "1.1 Sub One", "1.2 Sub Two", "2 Part B", "2.1 Sub One
  Again" (counter reset on the second H1).

**Rationale:** Without reset, "Sub One Again" would render as "2.3"
and break the numbering invariant Word users expect. The reset rule
also makes the projected numbers match what the human reader sees in
the rendered Word document.

### TEST-SAGE-AD-050: upperRoman and lowerLetter numbering formats

**Artifact:** `sage/source_adapters/docx_adapter.py` (_NumberingEngine)
**Category:** numbering, formats
**Decision:** The engine renders `numFmt` values `upperRoman` (I, II,
III, ...) and `lowerLetter` (a, b, c, ...) in addition to `decimal`.
Mixed-format prefixes are joined left-to-right by `.`.

**Precondition:** A `.docx` using `numId 200` whose abstract numbering
has `upperRoman` at ilvl 0, `decimal` at ilvl 1, `lowerLetter` at
ilvl 2. Three headings: `H1` "First Chapter" (ilvl 0), `H2` "First
Section" (ilvl 1), `H3` "First Item" (ilvl 2).

**Input:** `adapter.project(path)`.

**Expected:**
- "I First Chapter", "I.1 First Section", "I.1.a First Item".

**Rationale:** Report applications and legal briefs use Roman/letter
numbering mixed with decimals (the canonical "I.A.1.a" form). The
engine must render every supported format correctly; falling back
to decimal silently would mis-name half the report corpus.

### TEST-SAGE-AD-051: Cross-ref field cached results in text, instructions excluded

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, fields
**Decision:** Cross-reference fields (REF, PAGEREF, etc.) project as
their cached display value (`w:t` element inside the field) and
exclude the field instruction (`w:instrText` element). Inline runs
adjacent to the field appear in the projected text in their original
order.

**Precondition:** A `.docx` paragraph containing: text "See Section ",
a REF field with instruction `" REF _Ref12345 \\r \\h "` and cached
result "1.1", text " for details."

**Input:** `adapter.project(path)`.

**Expected:**
- "See Section 1.1 for details." appears in `result.text`.
- "REF _Ref12345" does NOT appear in `result.text`.
- "instrText" does NOT appear in `result.text`.

**Rationale:** Field instructions are markup, not content; including
them would pollute the projected text with strings like
"REF _Ref12345 \\r \\h" that mean nothing to a reader and degrade
both BM25 search and abstraction quality. The cached display value is
what the human sees when the document is open in Word.

### TEST-SAGE-AD-052: Multi-level numbering with mixed formats (I.2.a)

**Artifact:** `sage/source_adapters/docx_adapter.py` (_NumberingEngine)
**Category:** numbering, integration
**Decision:** A multi-level numbering scheme with multiple chapters,
each with subsections and items, produces correct prefixes throughout
including counter resets across chapter boundaries.

**Precondition:** A `.docx` using `numId 200` (Roman/decimal/letter
mix) with sequence: H1 "Alpha", H2 "Sub Alpha", H3 "Detail A", H3
"Detail B", H1 "Beta", H2 "Sub Beta".

**Input:** `adapter.project(path)`.

**Expected:**
- "I Alpha", "I.1 Sub Alpha", "I.1.a Detail A", "I.1.b Detail B",
  "II Beta", "II.1 Sub Beta".

**Rationale:** Integration test that combines multi-format rendering
(AD-050) with counter reset (AD-049). A regression in either would
produce an incorrect prefix here without necessarily breaking the
narrower individual tests.

---

## 6. Xlsx Source Adapter

Tier 2 behavioral tests for `sage/source_adapters/xlsx_adapter.py`
(XlsxAdapter). The adapter is a lightweight structural-digest projector
for Excel workbooks via openpyxl in read-only mode. Each worksheet
becomes a level-1 `HeadingNode`; heading paths are flat sheet names with
no hierarchy. Per-sheet content is the column header row (pipe-delimited),
a configurable preview of data rows (default 5), and a dimensions line
(`"<n> rows" / "<m> columns"`). Title resolves from the first sheet's
name with fallback to the filename stem when the sheet is named with
the openpyxl default ("Sheet"/"Sheet1").

The adapter is designed for discovery, not full-content search; an agent
that needs full data retrieves the source `.xlsx` programmatically.

### TEST-SAGE-AD-053: Basic projection returns valid ProjectionResult

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** projection, shape
**Decision:** A single-sheet workbook ("Sales") with header row and two
data rows projects to a non-empty result with one level-1 heading,
non-empty text, a 64-character SHA-256 content hash, and
`adapter_version == XlsxAdapter.VERSION`.

**Precondition:** A `.xlsx` with one sheet "Sales" containing rows
`[["Product", "Revenue"], ["Widget", 100], ["Gadget", 200]]`.

**Input:** `adapter.project(path)`.

**Expected:**
- `result.text` is a non-empty `str`.
- `len(result.headings) == 1` with `text == "Sales"` and `level == 1`.
- `result.content_hash` is a 64-char hex string.
- `result.adapter_version == XlsxAdapter.VERSION`.

**Rationale:** Mirrors AD-035 (docx) for the xlsx adapter: the basic
shape contract must hold for the simplest non-trivial input.

### TEST-SAGE-AD-054: Multiple sheets produce one level-1 HeadingNode each

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** projection, multisheet
**Decision:** A workbook with N sheets produces N `HeadingNode`s in
sheet order, each at level 1.

**Precondition:** A `.xlsx` with three sheets ("Revenue", "Expenses",
"Summary"), each non-empty.

**Input:** `adapter.project(path)`.

**Expected:**
- `len(result.headings) == 3`.
- Heading texts in order: `["Revenue", "Expenses", "Summary"]`.
- Every heading has `level == 1`.

**Rationale:** Sheets are siblings, not nested. A spreadsheet's
organizational structure is laid out across tabs, and the projected
heading tree must reflect that flat layout for downstream
heading-prefix retrieval to work.

### TEST-SAGE-AD-055: Heading paths are sheet names only (no hierarchy)

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** headings, hierarchy
**Decision:** `HeadingNode.path` for an xlsx heading equals the sheet
name verbatim. The `" > "` separator (used by the docx adapter for
nested headings) does not appear in xlsx heading paths.

**Precondition:** A `.xlsx` with sheets "Alpha" and "Beta", each
non-empty.

**Input:** `adapter.project(path)`.

**Expected:**
- `result.headings[0].path == "Alpha"`.
- `result.headings[1].path == "Beta"`.
- `" > "` is not a substring of either path.

**Rationale:** Heading paths are the durable retrieval-side identifier
(see AD-038). For xlsx, the absence of nesting in the path is itself
a signal: agents reading sheet content via `read_section` know
the path is the sheet name.

### TEST-SAGE-AD-056: First row rendered as pipe-delimited header row

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** projection, headers
**Decision:** The first row of every sheet is treated as a header row
and rendered as a pipe-delimited Markdown-style row in the heading's
content.

**Precondition:** A `.xlsx` with one sheet "Data" whose first row is
`["Name", "Age", "City"]`.

**Input:** `adapter.project(path)`.

**Expected:** `"| Name | Age | City |"` is in `result.headings[0].content`.

**Rationale:** Header-row text carries the schema signal that a
discovery query needs ("which sheet has a `City` column?"). Rendering
it as a Markdown row matches the docx table format (AD-042) so a
single retrieval consumer handles both.

### TEST-SAGE-AD-057: Default config includes first 5 data rows, omits row 6+

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** projection, preview
**Decision:** With no config, the adapter projects the first 5 data
rows (rows 2-6) as preview content and omits subsequent rows. The
default of 5 balances signal against projection size.

**Precondition:** A `.xlsx` with one sheet "Data" containing 8 data
rows after the header (`val_1` through `val_8`).

**Input:** `adapter.project(path)`.

**Expected:**
- `val_1` through `val_5` appear in the heading content.
- `val_6`, `val_7`, `val_8` do not appear.

**Rationale:** Spreadsheets can have tens of thousands of rows.
Projecting them all defeats the digest goal and overwhelms BM25 with
data noise. The preview captures schema and a representative sample;
agents who need full data retrieve the source file.

### TEST-SAGE-AD-058: preview_rows config limits data rows per sheet

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** configuration, preview
**Decision:** `config={"preview_rows": N}` overrides the default of 5,
projecting exactly N data rows per sheet.

**Precondition:** Same fixture as AD-057.

**Input:** `adapter.project(path, config={"preview_rows": 2})`.

**Expected:**
- `val_1` and `val_2` appear in the heading content.
- `val_3` does not.

**Rationale:** Vault operators can tune preview depth per workbook
type — clinical reference tables that fit in 20 rows might warrant
the full content; transaction logs warrant a tight preview.

### TEST-SAGE-AD-059: Content includes dimensions line for each sheet

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** projection, metadata
**Decision:** Each sheet's projected content includes a dimensions
line listing the row count (header included) and column count, in
the form `"<N> rows"` / `"<M> columns"`.

**Precondition:** A `.xlsx` with one sheet "Big" containing 1 header
row + 20 data rows × 3 columns (21 rows total, 3 columns).

**Input:** `adapter.project(path)`.

**Expected:** `"21 rows"` and `"3 columns"` both appear in
`result.headings[0].content`.

**Rationale:** Dimensions tell the retrieval consumer "how big is this
sheet?" without forcing a full re-read. An agent making a routing
decision (preview vs. fetch the file) can act on the digest alone.

### TEST-SAGE-AD-060: Title extracted from first sheet name

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** title_extraction
**Decision:** When the first sheet has a non-default name, that name
becomes the projection's `title`.

**Precondition:** A `.xlsx` named `report.xlsx` with first sheet
"Quarterly Report" and second sheet "Details".

**Input:** `adapter.project(path)`.

**Expected:** `result.title == "Quarterly Report"`.

**Rationale:** Sheet names in real workbooks usually carry the
spreadsheet's purpose ("Quarterly Report", "Patient Roster") more
directly than the filename. Preferring the first sheet name as title
matches what a human opening the file would call it.

### TEST-SAGE-AD-061: Default sheet name falls back to filename stem

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** title_extraction, fallback
**Decision:** When the first sheet has openpyxl's default name
("Sheet" or "Sheet1"), the adapter falls back to the filename stem.
A default sheet name is taken as a signal that the author did not
choose a name, not as a meaningful title.

**Precondition:** A `.xlsx` named `my_data.xlsx` whose only sheet has
the default name "Sheet".

**Input:** `adapter.project(path)`.

**Expected:** `result.title == "my_data"`.

**Rationale:** "Sheet" is a placeholder, not a title. Using it would
flood the title field with the same noise word for every freshly-saved
workbook. The filename stem is the next-best signal.

### TEST-SAGE-AD-062: content_hash is SHA-256 of raw .xlsx file bytes

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** identity, provenance
**Decision:** `result.content_hash` is the SHA-256 hex digest of the
raw `.xlsx` bytes (the OPC ZIP package), not of the projected text or
any normalized form.

**Precondition:** A `.xlsx` with arbitrary content saved to disk.

**Input:** Compute `hashlib.sha256(path.read_bytes()).hexdigest()`,
then call `adapter.project(path)`.

**Expected:** `result.content_hash` equals the expected hash.

**Rationale:** Mirrors AD-040 (docx) and AD-078 (pdf). Hashing raw
bytes is the cross-adapter convention; reformatted re-saves produce
new hashes (reflecting actual content change), and identical files
produce identical hashes regardless of when they were ingested.

### TEST-SAGE-AD-063: source_modified_at extracted from file mtime, timezone-aware

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** provenance
**Decision:** `result.metadata["source_modified_at"]` is an ISO 8601
timezone-aware string derived from `path.stat().st_mtime`.

**Precondition:** A `.xlsx` whose mtime is set to a known UTC datetime
(e.g., 2023-09-01 14:00:00 UTC).

**Input:** `adapter.project(path)`.

**Expected:**
- `"source_modified_at"` is a key in `result.metadata`.
- The string parses via `datetime.fromisoformat` to a tz-aware
  datetime within one second of the known mtime.

**Rationale:** Mirrors AD-041 (docx). All file-based adapters share
the same provenance contract.

### TEST-SAGE-AD-064: Empty workbook produces valid result with filename-stem title

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** edge_case
**Decision:** A workbook with no data (only the default empty "Sheet")
projects successfully: filename-stem title, valid content hash, no
crash.

**Precondition:** A `.xlsx` named `empty_book.xlsx` containing only
the default empty "Sheet".

**Input:** `adapter.project(path)`.

**Expected:**
- `result.title == "empty_book"`.
- `result.text` is a `str` (may be empty).
- `result.content_hash` is a 64-char hex string.

**Rationale:** Mirrors AD-044 (docx empty document). The empty-text
abstraction path is the same (BH-134 covers
`abstraction_skipped` transition).

### TEST-SAGE-AD-065: max_sheets config limits number of sheets projected

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** configuration, projection
**Decision:** `config={"max_sheets": N}` truncates projection to the
first N sheets in workbook order.

**Precondition:** A `.xlsx` with 5 sheets named `Sheet_1`..`Sheet_5`.

**Input:** `adapter.project(path, config={"max_sheets": 2})`.

**Expected:**
- `len(result.headings) == 2`.
- `result.headings[0].text == "Sheet_1"`.
- `result.headings[1].text == "Sheet_2"`.

**Rationale:** Some workbooks aggregate hundreds of sheets (one per
day, per patient, per case). The default ingests all sheets, but
operators can cap the projection if those workbooks would otherwise
dominate the index without adding distinct retrieval signal.

### TEST-SAGE-AD-066: metadata includes sheet_names, total_sheets, dimensions

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** metadata
**Decision:** `result.metadata` contains:
- `sheet_names`: list of sheet names in workbook order
- `total_sheets`: integer count
- `dimensions`: dict mapping each sheet name to its dimensions
  (rows × columns)

**Precondition:** A `.xlsx` with two sheets: "Alpha" (3 rows × 2
columns), "Beta" (2 rows × 1 column).

**Input:** `adapter.project(path)`.

**Expected:**
- `result.metadata["sheet_names"] == ["Alpha", "Beta"]`.
- `result.metadata["total_sheets"] == 2`.
- `"Alpha"` and `"Beta"` are keys in `result.metadata["dimensions"]`.

**Rationale:** Sheet inventory is the workbook's structural fingerprint.
A consumer that does not need full content can filter or route on the
sheet names alone (e.g., "all workbooks containing a `Demographics`
sheet").

### TEST-SAGE-AD-067: result.text concatenates all sheet projections with markdown headings

**Artifact:** `sage/source_adapters/xlsx_adapter.py` (XlsxAdapter.project)
**Category:** projection, full_text
**Decision:** `result.text` is the concatenation of all sheet
projections, each prefixed by a Markdown level-1 heading
(`# <sheet_name>`). This is the input for the abstraction stage.

**Precondition:** A `.xlsx` with sheets "Revenue" and "Costs", each
with header and one data row.

**Input:** `adapter.project(path)`.

**Expected:**
- `"# Revenue"` is in `result.text`.
- `"# Costs"` is in `result.text`.
- Cell values from both sheets (`100`, `50`) are in `result.text`.

**Rationale:** Markdown headings give the abstraction provider
sheet-level structure to anchor on, and BM25 search picks up sheet
names as tokenizable content. A flat concatenation without separators
would erase the multi-sheet identity of the workbook.

---

## 7. Docx Adapter -- Template (.dotx) Support

Tests for the Word template branch of `DocxAdapter`. Templates share the
WordprocessingML body structure with documents but are stored as `.dotx`
files with a distinct OPC content type. A template's value is its style
surface (which named styles are defined, their types, inheritance chain,
and whether they carry active numbering), not its body text. These tests
validate that the adapter (a) accepts `.dotx` files without error,
(b) emits a structured style inventory on the `.dotx` branch only, and
(c) emits namespaced tags via the `adapter_tags` channel so existing
`search` tag filters can locate templates by defined style.

### TEST-SAGE-AD-068: DocxAdapter registers .dotx as a supported extension

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.EXTENSIONS)
**Category:** registration
**Decision:** `DocxAdapter.EXTENSIONS` contains both `.docx` and `.dotx`.
A single adapter handles both formats because `.dotx` is structurally
identical WordprocessingML -- only the main part's OPC content type
differs. Duplicating the adapter for a 1-3-file use case is not justified.

**Precondition:** None.

**Input:** Inspect `DocxAdapter.EXTENSIONS`.

**Expected:**
- The list contains `".docx"` and `".dotx"` (order not significant).

**Rationale:** Extension registration is how the ingestion pipeline selects
the adapter for a file. A missing `.dotx` entry would route template
files to no adapter or to a generic fallback, either of which defeats
the feature.

### TEST-SAGE-AD-069: .dotx file is parsed successfully

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** format_compatibility
**Decision:** `adapter.project(path_to_dotx)` completes without error and
returns a valid `ProjectionResult`. The adapter handles the OPC
content-type difference internally (e.g., by opening the package via a
temp copy renamed to `.docx`, or by directly invoking the OPC layer).

**Precondition:** A fixture `.dotx` file exists. Construction: create a
`docx.Document` with one `Heading 1`, save to a `.docx` path, then
rewrite the ZIP so the main part's `[Content_Types].xml` entry uses
the template content type
(`application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml`)
and rename the file to `.dotx`.

**Input:** `adapter.project(path_to_dotx)`.

**Expected:**
- Returns a `ProjectionResult` with non-empty `text`.
- `content_hash` is a 64-char hex string (SHA-256 of raw `.dotx` bytes).
- `headings` contains the heading present in the template.
- No exception raised.

**Rationale:** python-docx validates the main part's content type at
`Document()` load time and historically rejected `.dotx`. If the
adapter's workaround is correct, loading succeeds. If it regresses,
every template ingest fails at stage 1.

### TEST-SAGE-AD-070: .dotx projection populates template_style_inventory; .docx does not

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** metadata, template_surface
**Decision:** When the source extension is `.dotx`, the adapter emits
`projection.metadata["template_style_inventory"]` as a list of
structured style entries. When the source extension is `.docx`, this
key is absent (not present-but-empty) so callers can distinguish
"template surface intentionally exposed" from "document with no
templates". Inventory computation is gated on extension, not on
heuristic detection of a template-like document.

**Precondition:** A fixture `.dotx` and a fixture `.docx` with
identical body content (one `Heading 1`, one body paragraph).

**Input:**
1. `adapter.project(path_to_dotx)`
2. `adapter.project(path_to_docx)`

**Expected:**
- Case 1: `result.metadata["template_style_inventory"]` is a non-empty list.
- Case 2: `"template_style_inventory"` is not a key in `result.metadata`.

**Rationale:** Scoping the inventory to `.dotx` keeps document metadata
lean and avoids implying style-surface intent for incidentally
style-rich documents. The inventory becomes promotable to `.docx`
later behind an opt-in flag if the need arises.

### TEST-SAGE-AD-071: Each inventory entry carries required fields

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** metadata, schema_shape
**Decision:** Every entry in `template_style_inventory` is a dict with
exactly these keys: `id` (str, XML style ID), `name` (str, human style
name), `type` (str, one of `paragraph`, `character`, `table`,
`numbering`), `based_on` (str or None, the style ID this inherits
from), `has_numbering` (bool), `is_custom` (bool, True iff the style
element carries `w:customStyle="1"`), `numbering_detail` (dict or
None; see AD-075 for its shape). Additional keys MAY be present only
if introduced by a later spec revision.

**Precondition:** A `.dotx` fixture with at least one style from each
type (paragraph, character, table, numbering), at least one style
whose `basedOn` points to another style, and a mix of built-in and
user-authored (custom) styles.

**Input:** `adapter.project(path_to_dotx)`

**Expected:**
- Every entry is a dict and contains exactly the required keys
  (no extras, no omissions).
- `id` and `name` are non-empty strings.
- `type` is one of the four allowed values.
- `based_on` is a string when inheritance exists, otherwise `None`.
- `has_numbering` is a `bool` (not truthy/falsy non-bool).
- `is_custom` is `True` for user-authored styles and `False` for
  built-in styles the template merely carries without modification.
- `numbering_detail` is a dict when `has_numbering` is True, otherwise
  `None`. The two flags are required to be consistent.

**Rationale:** The inventory is the primary durable query surface for
template selection. A loose shape (keys that vary across entries,
values of unexpected types) would force every downstream consumer to
re-validate, defeating the point of a structured representation.
Locking the shape now prevents silent drift. `is_custom` distinguishes
styles the template author deliberately introduced from the ~20 stock
Word styles that ride along in every template; downstream selection
logic needs this to compare templates meaningfully.

### TEST-SAGE-AD-072: has_numbering reflects active numbering reference

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** metadata, numbering_semantics
**Decision:** For a paragraph style, `has_numbering` is `True` if and
only if the style's `w:pPr > w:numPr > w:numId` resolves (via the
document's numbering part) to an active abstract numbering definition.
A `numId` of `0` or a missing numbering part yields `False`. For
non-paragraph styles, `has_numbering` is always `False`.

**Precondition:** A `.dotx` fixture with three styles:
- `HeadingAutoNum` -- paragraph style with a valid `numPr` pointing at
  an abstract numbering definition.
- `HeadingPlain` -- paragraph style with no `numPr`.
- `AnnotationChar` -- character style.

**Input:** `adapter.project(path_to_dotx)`

**Expected:**
- Entry for `HeadingAutoNum` has `has_numbering == True`.
- Entry for `HeadingPlain` has `has_numbering == False`.
- Entry for `AnnotationChar` has `has_numbering == False`.

**Rationale:** `has_numbering` is the semantic signal that distinguishes
"this heading style auto-numbers" from "this heading style relies on
hand-typed numbers". Templates that mix the two confuse agentic
document construction. The bool must be grounded in XML truth, not in
style name heuristics.

### TEST-SAGE-AD-073: .dotx projection emits adapter_tags; .docx does not

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** metadata, discoverability
**Decision:** When the source extension is `.dotx`, the adapter emits
`projection.metadata["adapter_tags"]` as a list of strings. The list
contains:
- `template:style:<style_name>` for every entry whose
  `is_custom == True`. Built-in styles are excluded here to prevent
  every template from answering yes to queries about stock Word
  styles (`Normal`, `Header`, `Footer`, etc.).
- `template:has_numbering:<style_name>` for every entry whose
  `has_numbering == True`, regardless of `is_custom`. Built-in
  heading styles frequently carry template-local auto-numbering
  wiring, and that wiring is a meaningful discriminator between
  templates; restricting this tag to custom styles would hide it.

When the source extension is `.docx`, `adapter_tags` is absent from
`result.metadata`.

**Precondition:** A `.dotx` fixture with:
- custom paragraph style `AppendixHeading` with no numbering
- custom paragraph style `DefinitionsHeader` with active numbering
- built-in style `Heading 1` with active numbering (template-local
  modification of the stock style)
- built-in style `Normal` unmodified

A `.docx` fixture with equivalent body content.

**Input:**
1. `adapter.project(path_to_dotx)`
2. `adapter.project(path_to_docx)`

**Expected:**
- Case 1: `"adapter_tags"` is present; contains
  `template:style:AppendixHeading`,
  `template:style:DefinitionsHeader`,
  `template:has_numbering:DefinitionsHeader`, and
  `template:has_numbering:Heading 1`. Does NOT contain
  `template:style:Heading 1` or `template:style:Normal` (built-in
  styles excluded from the style-presence namespace).
- Case 2: `"adapter_tags"` is not a key in `result.metadata`.

**Rationale:** `adapter_tags` is the channel by which the adapter
contributes to `document.tags` (see BH-131). The `template:` namespace
prefix prevents collision with caller-supplied or filename-parsed tags
and lets `search` queries filter cleanly. The asymmetry between
the style-presence and has-numbering tag sets (custom-only vs.
all-styles) reflects empirical observation: stock Word styles carry
little selection signal by presence alone, but any style carrying
template-local numbering wiring is a signal worth exposing.

### TEST-SAGE-AD-074: .dotx projection produces non-empty text derived from style inventory

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, template_surface
**Decision:** When the source extension is `.dotx`, the adapter
synthesizes a descriptive prose projection from the style inventory so
that:
- The projection is not empty (abstraction does not crash; BH-134
  covers the defensive fallback for other empty-text cases).
- The template is findable via BM25 keyword search on its custom style
  names.
- The template's semantic embedding reflects what the template is for
  rather than the near-zero body content that a raw parse produces.

The synthesized text lists the custom-authored styles with their type,
calls out built-in styles carrying template-local auto-numbering, and
opens with a line identifying the file as a Word template with the
document's title. `.docx` projections are unchanged.

**Precondition:** A `.dotx` fixture containing:
- Several custom paragraph styles (e.g., `USPTO Section`, `Definition`)
- One custom character style (e.g., `Annotation Char`)
- Built-in `Heading 1` wired to active numbering
- No body content (simulating a real template).

**Input:** `adapter.project(path_to_dotx)`

**Expected:**
- `result.text.strip()` is non-empty.
- The first line identifies the artifact as a Word template and
  includes the title (filename stem or Title-styled paragraph).
- The text contains every custom style's human name.
- The text mentions that `Heading 1` carries template-local
  auto-numbering (or an equivalent phrasing).
- The text does NOT contain style IDs from built-in styles that the
  template does not modify (e.g., `Normal`, `Header`, `Footer`) --
  mentioning them would flood every template's text with identical
  keyword noise.

**Negative:** For a `.docx` fixture with identical body content as
the projection function would otherwise extract, `result.text` is
unchanged from v0.1.0 behavior (no template-style-surface synthesis).

**Rationale:** A template's value to an agentic workflow is its style
surface, not its body. If the projected text is empty or near-empty,
vector and BM25 retrieval cannot surface the template, and the
abstraction provider's strict-quality gate blocks the pipeline. A
synthesized description of the style surface gives retrieval
something meaningful to index on and gives the abstraction provider
a substantive input.

### TEST-SAGE-AD-075: numbering_detail carries the resolved numbering definition

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** metadata, numbering_semantics
**Decision:** For every inventory entry where `has_numbering` is True,
the `numbering_detail` field is a dict with exactly these keys:
- `num_id` (int): the `w:numId` the style's `numPr` references.
- `abstract_num_id` (int): the `w:abstractNumId` that `num_id` resolves
  to via the document's numbering part.
- `ilvl` (int): the `w:ilvl` the style's `numPr` references (typically
  0 for a heading-style reference).
- `num_fmt` (str): the `w:numFmt` value at that `ilvl` in the resolved
  abstract (e.g., `"decimal"`, `"upperRoman"`, `"lowerLetter"`,
  `"none"`).
- `lvl_text` (str): the `w:lvlText` template at that `ilvl`, exactly as
  authored (e.g., `"%1."`, `"%1.%2"`, `"Section %1:"`).
- `suppressed` (bool): True when a `<w:lvlOverride>` inside the
  `<w:num>` sets `numFmt` to `"none"` at the matching `ilvl` (i.e.,
  the style carries numbering wiring but the rendered output will have
  no number). False otherwise.

When `has_numbering` is False, `numbering_detail` is `None`. The two
keys are required to be internally consistent.

**Precondition:** A `.dotx` fixture with:
- `DecimalHeading`: custom paragraph, numId→abstractNum with
  `numFmt=decimal` and `lvlText="%1."` at ilvl 0.
- `RomanSubheading`: custom paragraph, numId→abstractNum with
  `numFmt=upperRoman` and `lvlText="%1.%2"` at ilvl 1.
- `SuppressedHeading`: custom paragraph whose num carries a
  `<w:lvlOverride w:ilvl="0"><w:lvl><w:numFmt w:val="none"/></w:lvl></w:lvlOverride>`.
- `PlainBody`: custom paragraph with no numbering.

**Input:** `adapter.project(path_to_dotx)`

**Expected:**
- `DecimalHeading`: `numbering_detail == {"num_id": N, "abstract_num_id": M, "ilvl": 0, "num_fmt": "decimal", "lvl_text": "%1.", "suppressed": False}` for some concrete integer IDs.
- `RomanSubheading`: `num_fmt == "upperRoman"`, `lvl_text == "%1.%2"`, `ilvl == 1`, `suppressed == False`.
- `SuppressedHeading`: `has_numbering == True`, `suppressed == True`.
- `PlainBody`: `has_numbering == False`, `numbering_detail is None`.

**Rationale:** A boolean `has_numbering` answers *whether* a style is
numbered but not *how*. An agentic preflight step that generates
a document from a selected template needs to verify not just that
`AppendixHeading` exists but that it is wired to produce the expected
format — e.g., that Appendix A/B/C comes out as "A" rather than "1" or
that an intentionally-suppressed style will not render a visible
number. The concrete `num_fmt`, `lvl_text`, and `suppressed` fields
carry that verification signal. Keeping `has_numbering` alongside as
a fast-path bool means filter queries do not need to check
`numbering_detail is not None` on every entry.

---

## 8. PDF Source Adapter

Tier 2 behavioral tests for `sage/source_adapters/pdf_adapter.py`
(PdfAdapter v0.1). Native-text-only scope: PDFs with a real text layer
are projected directly via `pdfplumber`; image-only ("scanned") PDFs are
detected and surfaced via an `adapter_tags` signal so the user can
re-OCR them externally and re-ingest. OCR inside SAGE is out of scope
for v0.1.

Programmatic test fixtures generated via `reportlab` (text + outlined
PDFs) and `Pillow` (image-only "scanned" PDFs); `reportlab` and
`Pillow` are test-only dependencies.

### Section 8.1 — Registration & basic projection

### TEST-SAGE-AD-076: PdfAdapter registers `.pdf` as a supported extension

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter)
**Category:** registration
**Decision:** `PdfAdapter.EXTENSIONS == [".pdf"]`. The scan service derives
its file-extension-to-adapter map from each adapter's `EXTENSIONS`
class attribute, so a missing or misspelled value silently disables the
adapter for the scan UI.

**Precondition:** None (pure attribute check).

**Input:** Inspect `PdfAdapter.EXTENSIONS`.

**Expected:**
- `PdfAdapter.EXTENSIONS == [".pdf"]`
- `PdfAdapter.VERSION` is a non-empty string matching `r"^\d+\.\d+\.\d+$"`

**Rationale:** Mirrors AD-068 for the docx adapter's `.dotx` registration.
Encodes the contract between adapter and the scan service's auto-derived
extension map.

### TEST-SAGE-AD-077: Native-text projection extracts text and produces a flat single-section heading when no outline is present

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** projection, headings
**Decision:** A PDF with a real text layer and no `/Outlines` produces a
`ProjectionResult` whose `text` carries the full extracted body, and
whose `headings` list contains exactly one `HeadingNode` at level 1
covering the whole document.

**Precondition:** A programmatic single-page PDF generated via
`reportlab`, containing one paragraph of recognizable English text and
no outline entries.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.text` contains the paragraph's recognizable substring.
- `len(result.headings) == 1`
- `result.headings[0].level == 1`
- `result.headings[0].path == result.title`
- `result.headings[0].content` equals `result.text` (modulo whitespace).

**Rationale:** v0.1 deliberately defers font-size heuristics. When the
PDF carries no outline, the adapter does not invent structure; it
exposes the document as a single flat section so that retrieval still
gets indexable chunks under a coherent `heading_path`. Most
machine-generated PDFs (legal reports, exported letters, single-section
memos) fall into this case.

### TEST-SAGE-AD-078: `content_hash` is SHA-256 of raw source bytes

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** provenance, dedup
**Decision:** `result.content_hash` is the lowercase hex SHA-256 of the
source file's raw bytes, identical to other adapters.

**Precondition:** Any readable PDF fixture.

**Input:** `await adapter.project(source_path)`; independently compute
`hashlib.sha256(source_path.read_bytes()).hexdigest()`.

**Expected:**
- `result.content_hash == hashlib.sha256(source_path.read_bytes()).hexdigest()`
- All-lowercase, 64 hex characters.

**Rationale:** The ingestion service uses `content_hash` for the dedup
gate. A divergent hashing scheme (e.g., hashing the projected text
instead of the source bytes) would break dedup across re-ingest and
break the contract with other adapters. Mirrors AD-067 (xlsx) and the
markdown adapter's hashing.

### Section 8.2 — Provenance & metadata

### TEST-SAGE-AD-079: `source_modified_at` extracted from file mtime

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** provenance, metadata
**Decision:** The PDF adapter calls `source_path.stat()` to extract the
file's `st_mtime` and includes it in `ProjectionResult.metadata` as an
ISO 8601 UTC string keyed `"source_modified_at"`.

**Precondition:** Programmatic PDF written to a tmp path; `os.utime` set
to a known instant for determinism.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.metadata["source_modified_at"]` is a string.
- `datetime.fromisoformat(...)` parses it successfully.
- Parsed datetime is timezone-aware (UTC).
- Parsed datetime matches the set mtime within 1-second tolerance.

**Rationale:** Mirrors AD-034 (markdown). File-based adapters are the
natural extraction point for filesystem provenance; the document's
`source_modified_at` column is populated by the ingestion service from
this metadata key.

### TEST-SAGE-AD-080: `page_count` metadata reflects the actual page count of the source

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** metadata
**Decision:** `result.metadata["page_count"]` is the integer page count
of the source PDF, regardless of how many pages were projected. When
truncation occurs (see AD-094) `page_count` continues to report the
source's actual count; `pages_extracted` reports what was projected.

**Precondition:** Programmatic 7-page PDF.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.metadata["page_count"] == 7`
- `result.metadata["pages_extracted"] == 7` (no truncation here).
- `"pdf:truncated"` not in `result.metadata.get("adapter_tags", [])`.

**Rationale:** `page_count` describes the source artifact; truncation is
a separate signal (AD-094). Overloading one field would lose the delta
between "what's in the file" and "what the adapter chose to project,"
which becomes valuable when re-ingesting after raising the
`max_pages` config.

### Section 8.3 — Title priority chain

### TEST-SAGE-AD-081: Title resolves from `/Info /Title` when present (priority 1)

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** title, metadata
**Decision:** When the PDF's `/Info` dictionary contains a non-empty
`/Title` entry, the adapter returns that string as `result.title`,
overriding all lower-priority sources.

**Precondition:** Programmatic PDF with `/Info /Title = "Set Via Info"`,
a different first outline entry "Outline Heading 1", a different first
body line "First Line Title", and a non-trivial filename stem.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.title == "Set Via Info"`

**Rationale:** Authors can set `/Info /Title` deliberately (Word's
Document Properties, LaTeX `\title{}`, PDF export dialogs). When set,
it represents the most authoritative title intent. Mirrors the
DocxAdapter pattern of preferring the most-explicit title source.

### TEST-SAGE-AD-082: Title falls back to first outline entry when `/Info /Title` absent (priority 2)

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** title, metadata
**Decision:** When `/Info /Title` is absent or empty and the PDF has an
outline, the first outline entry's text becomes `result.title`.

**Precondition:** Programmatic PDF with empty `/Info` and an outline
whose first entry is "Outline Heading 1".

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.title == "Outline Heading 1"`

**Rationale:** Outline entries are author-curated structural markers,
more reliable than body-line guessing. When `/Info` is silent, the
outline is the next-best author intent.

### TEST-SAGE-AD-083: Title falls back to first body line ≤120 chars when no `/Info` and no outline (priority 3)

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** title, heuristic
**Decision:** When `/Info /Title` is absent and the PDF has no outline,
the adapter scans the projected body text and returns the first
non-empty line whose length is ≤120 characters as `result.title`. Empty
or whitespace-only leading lines are skipped.

**Precondition:** Programmatic PDF with empty `/Info`, no outline, and
body text whose first non-empty line is "First Line Title" (well under
120 chars), followed by additional content.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.title == "First Line Title"`

**Rationale:** A short leading line is overwhelmingly likely to be a
human-readable title. The 120-char cap rejects accidental title
detection on cover pages where the first line is a paragraph of
boilerplate. Mirrors the DocxAdapter `_extract_key_terms` fallback
intent.

### TEST-SAGE-AD-084: Title falls back to filename stem as last resort (priority 4)

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** title, fallback
**Decision:** When `/Info /Title` is absent, no outline exists, and no
body line ≤120 chars is found, `result.title` is `source_path.stem`.

**Precondition:** Programmatic PDF with empty `/Info`, no outline, and
a body whose first line exceeds 120 characters; saved as
`tmp/long-leading-line.pdf`.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.title == "long-leading-line"`

**Rationale:** Filename is the last resort signal. It will at least be
human-typed (not adapter-guessed) and consistent with how the user
already organizes the file. Empty-string titles are not acceptable
because downstream code uses `title` as the root `heading_path`.

### Section 8.4 — Outline handling

### TEST-SAGE-AD-085: Outlined PDF produces HeadingNodes mirroring outline structure

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** projection, headings
**Decision:** When the PDF has an outline, each outline entry becomes a
`HeadingNode` whose `level` matches the outline depth (root = 1),
`text` is the outline label, `path` is `" > ".join(ancestors + [text])`,
and `content` is the text from the place this entry's destination names,
or the top of its page where it names none, up to the place of the next
entry in the text. An entry that names no place and follows another on its
page has no text. AD-330 and AD-331 cover places within a page.

**Precondition:** Programmatic PDF with an outline:
- Level 1: "Intro" (page 1)
  - Level 2: "Background" (page 2)
    - Level 3: "Prior Art" (page 3)

Each section contains a paragraph whose text uniquely identifies it
(e.g., "INTRO_BODY", "BACKGROUND_BODY", "PRIOR_ART_BODY").

**Input:** `await adapter.project(source_path)`

**Expected:**
- `len(result.headings) == 3`
- `result.headings[0] == HeadingNode(level=1, text="Intro", path="Intro", content=...)` where content contains "INTRO_BODY".
- `result.headings[1].path == "Intro > Background"`; content contains "BACKGROUND_BODY".
- `result.headings[2].path == "Intro > Background > Prior Art"`; content contains "PRIOR_ART_BODY".

**Rationale:** Outline-derived headings give retrieval the same
structural anchoring that docx and markdown adapters provide via their
native heading constructs. The `path` construction matches the
HeadingNode docstring's example (`"Section 3 > Definitions >
Normalization"`) so downstream chunk metadata is consistent across
adapters.

### TEST-SAGE-AD-086: `has_outline=True` and `pdf:has_outline` adapter tag emitted when outline present

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** metadata, tags
**Decision:** When the PDF has a non-empty outline, the adapter sets
`metadata["has_outline"] = True` and includes `"pdf:has_outline"` in
`metadata["adapter_tags"]`. When no outline is present,
`metadata["has_outline"] = False` and no `pdf:has_outline` tag is
emitted.

**Precondition:** Two fixtures — one with an outline, one without.

**Input:** `await adapter.project(source_path)` for each.

**Expected:**
- Outlined fixture: `result.metadata["has_outline"] is True`;
  `"pdf:has_outline" in result.metadata["adapter_tags"]`.
- No-outline fixture: `result.metadata["has_outline"] is False`;
  `"pdf:has_outline"` not in `result.metadata.get("adapter_tags", [])`.

**Rationale:** Both the boolean and the tag carry the same signal in
two channels. The boolean is structured and queryable; the tag flows
into `document.tags` (via `adapter_tags` plumbing — BH-131) and is
filterable in the discover/search UI without joining metadata. Mirrors
AD-073's tag-emission contract for the docx adapter.

### TEST-SAGE-AD-087: Outline depth cap (10) drops deeper entries; their text remains accessible via the level-10 ancestor's content

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** safety, headings
**Decision:** Outline entries whose depth exceeds 10 are dropped from
`result.headings`. Their underlying body text is still projected: a
dropped entry ends no other entry's text, so its body text appears in
the `content` of the kept entry before it.

**Precondition:** Programmatic PDF with a synthetic 12-level deep
outline. Each level's heading text is unique
(`"Level1"`..`"Level12"`); each level's body contains a unique marker
(`"BODY_L1"`..`"BODY_L12"`).

**Input:** `await adapter.project(source_path)`

**Expected:**
- `max(node.level for node in result.headings) == 10`
- No `HeadingNode` exists with `text == "Level11"` or
  `text == "Level12"`.
- The level-10 `HeadingNode`'s `content` contains `"BODY_L11"` and
  `"BODY_L12"` (their text is preserved as the ancestor's).

**Rationale:** Real-world outlines are rarely deeper than four levels;
the cap exists purely as a safety bound against pathological or
adversarial PDFs. Dropping (rather than collapsing into ancestors as
explicit subheadings) preserves structural fidelity at the visible
levels. Text loss is not a concern because the kept entries divide the
whole text between them.

### Section 8.5 — Scanned-PDF detection

### TEST-SAGE-AD-088: Scanned-only PDF produces empty projection with `pdf:scanned` tag

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** detection, tags
**Decision:** A PDF whose pages collectively yield zero non-whitespace
extracted characters (`total_chars == 0` after stripping each page) is
treated as scanned. The adapter returns `result.text == ""`,
`result.headings == []`, `metadata["adapter_tags"]` containing
`"pdf:scanned"`, and `metadata["adapter_tag_prefixes"]` containing
`"pdf:"`. The title is still resolved via the priority chain
(typically falling through to filename stem since `/Info /Title`,
outline, and body lines are all absent in image-only PDFs).

The simpler "any text at all" threshold (vs. the originally-considered
"chars/page < 50 AND total < 200") trades sensitivity for predictability:
real-world scanned PDFs that happen to contain a few stray text-layer
artifacts (page numbers, headers rendered as text alongside images) are
not flagged, but neither are tiny native-text PDFs ever falsely flagged
as scanned. False negatives are recoverable (the user notices an empty
abstract and re-OCRs externally); false positives are not (the document
gets indexed empty and silently disappears from search).

**Precondition:** Programmatic single-page PDF generated by rendering
the string "This image carries no text layer." into a PNG via Pillow,
then embedding the PNG into a PDF page with no text drawing
operations. The resulting PDF has zero extractable text.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.text == ""`
- `result.headings == []`
- `"pdf:scanned" in result.metadata["adapter_tags"]`
- `"pdf:" in result.metadata["adapter_tag_prefixes"]`
- `result.title == source_path.stem` (filename fallback applies).
- No exception is raised.

**Rationale:** Rather than failing or attempting in-process OCR, v0.1
flags scanned PDFs and routes them through the empty-projection
pathway, which the ingestion service transitions to
`abstraction_skipped` (consistent with BH-134's empty-docx behavior).
The user sees `pdf:scanned` in the scan UI and can re-OCR via Acrobat
externally, then re-ingest. Defers OCR-quality and OCR-dependency
debates to a Phase 2 decision.

### TEST-SAGE-AD-089: `adapter_tag_prefixes` declares `["pdf:"]` whenever a `pdf:` tag is contributed

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** tags, re-ingest
**Decision:** Whenever the adapter contributes any `pdf:`-prefixed
tag in `metadata["adapter_tags"]` (e.g., `pdf:has_outline`,
`pdf:scanned`, `pdf:truncated`), it must also set
`metadata["adapter_tag_prefixes"] = ["pdf:"]` so that on force
re-ingest, stale `pdf:`-prefixed tags are stripped from the
document before fresh ones are applied. When no `pdf:` tag is
contributed, `adapter_tag_prefixes` may be omitted or set to `[]`.

**Precondition:** Two fixtures: an outlined PDF (emits
`pdf:has_outline`) and a scanned PDF (emits `pdf:scanned`).

**Input:** `await adapter.project(source_path)` for each.

**Expected:**
- Outlined fixture: `result.metadata["adapter_tag_prefixes"] == ["pdf:"]`.
- Scanned fixture: `result.metadata["adapter_tag_prefixes"] == ["pdf:"]`.

**Rationale:** Mirrors AD-073 / BH-132's `adapter_tag_prefixes`
contract for the docx adapter. Without this declaration, the ingestion
service has no way to know which `document.tags` are adapter-owned
versus caller-owned, and stale tags accumulate across re-ingests.

### Section 8.6 — Failure modes

### TEST-SAGE-AD-090: Encrypted PDF raises `ValueError`

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** error_handling
**Decision:** When the source PDF is encrypted (owner or user password
set) and the adapter has no decryption credentials, `project()`
raises `ValueError` whose message mentions "encrypted". The adapter
does not attempt to silently produce an empty projection, because the
file genuinely could be readable to a credentialed user; the failure
must be loud.

**Precondition:** Programmatic PDF generated with an owner password
(via `reportlab.pdfgen.canvas` encryption arguments).

**Input:** `await adapter.project(source_path)`

**Expected:**
- `pytest.raises(ValueError)` with message matching `r"encrypted"i`.

**Rationale:** Distinguishes "PDF format we can't currently read" from
"PDF with no text layer." The first is a credential problem the user
might solve; the second is OCR-deferred to Phase 2. Conflating them
would hide encrypted files behind the `pdf:scanned` flag and confuse
diagnosis.

### TEST-SAGE-AD-091: Corrupt PDF raises `ValueError`

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** error_handling
**Decision:** When the source file is not a valid PDF (e.g., truncated,
not a PDF at all, or has unrecoverable structural damage),
`project()` raises `ValueError`.

**Precondition:** Two fixtures:
- A file containing `b"%PDF-1.7\nnot real content"` (bad header
  followed by garbage).
- A file that is genuinely empty (0 bytes).

**Input:** `await adapter.project(source_path)` for each.

**Expected:**
- Both raise `ValueError`.

**Rationale:** The ingestion service catches adapter exceptions and
records them as ingestion failures. Raising rather than returning an
empty projection ensures the failure is surfaced and the document is
not silently indexed with no content.

### TEST-SAGE-AD-092: Malformed-but-readable PDF projects successfully without stderr leakage

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** error_handling, log_hygiene
**Decision:** PDFs with mildly malformed xref tables (the class that
`pdfminer.six` and `pypdf` print "Ignoring wrong pointing object N M
(offset 0)" warnings for) project successfully. The adapter suppresses
these stderr warnings inside `project()` (via a stderr redirect or
`warnings`/`logging` filter scoped to the call) so the SAGE server log
is not flooded.

**Precondition:** A real-world malformed-xref PDF fixture. Either
checked-in (small, license-clean) or generated by a fixture builder
that constructs a PDF with intentionally-broken xref offsets but
still-extractable content streams.

**Input:**
1. Capture pypdf/pdfminer log records via pytest's `caplog.at_level(logging.WARNING, ...)`.
2. `await adapter.project(source_path)`.

**Expected:**
- `result.text` is non-empty (extraction succeeded).
- The captured log records contain no occurrence of "Ignoring
  wrong pointing object" (or the related pypdf malformed-xref messages
  "incorrect startxref" / "parsing for Object Streams"). The adapter's
  suppression sets the relevant loggers to ERROR so WARN records never
  propagate; `caplog` observes the level filter directly, which
  `contextlib.redirect_stderr` cannot do under pytest's logging plugin.

**Rationale:** A real fraction of PDFs in the wild (the PV01
feasibility search report is one) parse cleanly content-wise but
emit a flurry of object-pointer warnings during parsing. Letting these
leak into the SAGE log creates noise that drowns real diagnostic
signal. The adapter is the right place to scope the suppression so
that other PDF tooling outside SAGE remains verbose by default.

### TEST-SAGE-AD-093: Empty (zero-page) PDF produces empty projection without error

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** edge_case
**Decision:** A structurally valid PDF with `/Pages /Count 0` (or
otherwise containing no page objects) produces
`result.text == ""`, `result.headings == []`, and
`result.metadata["page_count"] == 0`. No exception is raised. The
title falls through to filename stem.

**Precondition:** Programmatic zero-page PDF.

**Input:** `await adapter.project(source_path)`

**Expected:**
- `result.text == ""`
- `result.headings == []`
- `result.metadata["page_count"] == 0`
- `result.metadata["pages_extracted"] == 0`
- `result.title == source_path.stem`
- No exception.

**Rationale:** Treats zero-page PDFs the same as empty docx (BH-134):
empty projection routes ingestion to `abstraction_skipped` rather than
crashing the abstraction quality guard. Distinct from the scanned case
(AD-088) because no `pdf:scanned` tag applies — there's no content to
OCR.

### Section 8.7 — Configuration

### TEST-SAGE-AD-094: `max_pages` config: `pages_extracted` and `pdf:truncated` tag distinguish truncation from actual page count

**Artifact:** `sage/source_adapters/pdf_adapter.py` (PdfAdapter.project)
**Category:** config, truncation
**Decision:** When the adapter receives `config={"max_pages": N}` and
the source PDF has more than N pages, only the first N pages
contribute to `result.text` and to outline-derived `HeadingNode`
content. `metadata["page_count"]` continues to report the source's
actual page count; `metadata["pages_extracted"]` reports N; and
`metadata["adapter_tags"]` includes `"pdf:truncated"`. When the PDF
has ≤N pages, `pages_extracted == page_count` and no `pdf:truncated`
tag is emitted.

**Precondition:** Programmatic 10-page PDF with each page containing a
unique marker (`"PAGE_1_BODY"`..`"PAGE_10_BODY"`).

**Input:**
1. `await adapter.project(source_path, config={"max_pages": 3})`
   (truncation case).
2. `await adapter.project(source_path, config={"max_pages": 10})`
   (no-truncation case).
3. `await adapter.project(source_path, config={"max_pages": 100})`
   (limit above actual count).

**Expected:**
- Truncation case (max_pages=3):
  - `result.metadata["page_count"] == 10`
  - `result.metadata["pages_extracted"] == 3`
  - `"pdf:truncated" in result.metadata["adapter_tags"]`
  - `result.text` contains `"PAGE_1_BODY"`, `"PAGE_2_BODY"`,
    `"PAGE_3_BODY"`; does not contain `"PAGE_4_BODY"` or
    `"PAGE_10_BODY"`.
- No-truncation case (max_pages=10):
  - `pages_extracted == page_count == 10`
  - `"pdf:truncated"` not in `adapter_tags`.
- Limit-above case (max_pages=100):
  - `pages_extracted == page_count == 10`
  - `"pdf:truncated"` not in `adapter_tags`.

**Rationale:** Two-field design separates the artifact's ground truth
(`page_count`) from the adapter's behavior (`pages_extracted`). The
`pdf:truncated` tag surfaces the event in `document.tags` so it is
filterable in the discover/search UI. If `max_pages` is later raised
and the document re-ingested, the delta between the two fields makes
the change visible without re-reading the file.

---

## 9. Qwen3 AbstractionProvider -- Lazy Loading

These three tests cover the lazy-loading branch of `Qwen3AbstractionProvider`
(deferred from AD-026's eager-load contract per CAS-ADR-013 / v0.9.0,
2026-04-11). They were originally numbered AD-035..AD-037; renumbered
to AD-095..AD-097 (2026-04-25) to densely pack the source-adapter spec
range AD-035..AD-094 after backfilling docx/xlsx specs.

### TEST-SAGE-AD-095: Lazy loading defers model allocation to first call

**Artifact:** `sage/adapters/abstraction_qwen3.py` (Qwen3AbstractionProvider)
**Category:** initialization, memory
**Decision:** Constructor stores configuration only. The `_ensure_loaded()` guard
in `generate_abstract()` triggers model load on first invocation.

**Precondition:** the committed default abstraction model's weights (`sage/config.yaml`) available locally.

**Input:**
1. Construct provider with valid model ID.
2. Verify `_model` is None (not loaded).
3. Call `generate_abstract()` with sample text.
4. Verify `_model` is not None (loaded).

**Expected:**
- After construction: `provider._model is None`
- After first call: `provider._model is not None`
- The call returns a valid non-empty abstract

**Rationale:** Confirms the lazy loading contract: construction is cheap, load
happens on demand. Tests the internal state transition from unloaded to loaded.

### TEST-SAGE-AD-096: Second call reuses already-loaded model

**Artifact:** `sage/adapters/abstraction_qwen3.py` (Qwen3AbstractionProvider)
**Category:** initialization, performance
**Decision:** `_ensure_loaded()` is idempotent. After the first load, subsequent
calls skip the load path entirely.

**Precondition:** Provider constructed, first `generate_abstract()` already called.

**Input:** Call `generate_abstract()` a second time with different text.

**Expected:**
- Second call succeeds and returns a valid abstract
- The model object identity is the same as after the first call (no reload)

**Rationale:** Prevents accidental double-loading, which would waste ~16-20 GB
and add significant latency. The idempotency check is a simple `if self._model
is not None: return` guard.

### TEST-SAGE-AD-097: Model load failure on first call raises RuntimeError

**Artifact:** `sage/adapters/abstraction_qwen3.py` (Qwen3AbstractionProvider)
**Category:** initialization, error
**Decision:** If the model fails to load on first `generate_abstract()`, the
provider raises RuntimeError with a diagnostic message. The provider remains
in the unloaded state so that a retry (after fixing the environment) can
attempt loading again.

**Precondition:** Provider constructed with an invalid model ID.

**Input:** Call `generate_abstract()` with sample text.

**Expected:**
- Raises RuntimeError
- Error message includes the model ID
- `provider._model` remains None (load failure does not leave partial state)

**Rationale:** Preserves the fail-fast diagnostic contract from the previous
eager-loading design (AD-026 original). The error surfaces on first use
rather than at startup, but is equally clear.

---

## 10. LanceDB ContentStore -- has_chunks Existence Check (RETIRED)

Covered the `has_chunks(document_id)` existence probe against the
embedded LanceDB content store, retired along with the embedded storage
backend (CAS-ADR-042). The same contract is covered against the
Postgres content store by `test_has_chunks` in
`tests/sage/test_content_store_postgres.py`.

---

## 11. PPTX Source Adapter

Covers `sage/source_adapters/pptx_adapter.py`. A deck carries no intrinsic
heading hierarchy, so the adapter synthesizes one: a top-level heading per
slide carrying the slide number and title, with speaker notes nested one
level below. Implemented by `TestPptxAdapter` in
`tests/sage/test_adapters.py`; fixtures are synthesized with `python-pptx`
into `tmp_path` rather than committed as binaries, matching every other
adapter section.

### TEST-SAGE-AD-098: Adapter declares its extensions and a semver VERSION

**Artifact:** `sage/source_adapters/pptx_adapter.py` (PptxAdapter)
**Category:** registration
**Decision:** `EXTENSIONS` is `[".pptx", ".potx"]` and `VERSION` matches
`^\d+\.\d+\.\d+$`. Templates are accepted by the same adapter rather than
rejected, mirroring the docx adapter's `.dotx` handling (AD-068).

**Expected:** Both class attributes present and well-formed.

### TEST-SAGE-AD-099: Basic projection returns a valid ProjectionResult

**Artifact:** PptxAdapter.project
**Category:** happy path
**Precondition:** A three-slide deck, each slide with a title and one body
text box.

**Expected:** Non-empty `text`; three level-1 headings; 64-character hex
`content_hash`; `adapter_version == PptxAdapter.VERSION`; metadata carries
`slide_count == 3` and `slides_projected == 3`.

### TEST-SAGE-AD-100: One level-1 heading per slide, numbered, in deck order

**Artifact:** PptxAdapter.project
**Category:** heading synthesis
**Decision:** Heading text is `Slide {n}: {title}`. The slide number is
load-bearing: `HeadingNode.path` is the address `read_section` accepts, and
slide titles repeat freely within a deck ("Agenda", "Questions"), so a
title-only path would collide. Level-1 paths carry no `" > "` separator.
The title placeholder is consumed by the heading and excluded from the body
stream, so a title-only slide projects an empty body rather than repeating
its own title.

**Expected:** Headings read `Slide 1: Alpha`, `Slide 2: Beta`,
`Slide 3: Gamma`; each `path == text`; each `content == ""`.

### TEST-SAGE-AD-101: A slide with no title placeholder gets a stable placeholder heading

**Artifact:** PptxAdapter.project
**Category:** heading synthesis, edge case
**Precondition:** Slide 2 uses the blank layout, which has no title
placeholder at all.

**Expected:** Slide 2's heading is exactly `Slide 2`; slides 1 and 3 keep
their titled form; slide 2's body text is still recovered.

### TEST-SAGE-AD-102: A slide with no shapes still projects its heading

**Artifact:** PptxAdapter.project
**Category:** heading synthesis, contiguity
**Decision:** Slide numbering must stay contiguous so a caller can address
slide N by its position in the deck. A slide that recovers nothing emits its
heading with empty content rather than being skipped.

**Expected:** Three level-1 headings; slide 2's `content == ""`; slide 3
still numbered 3.

### TEST-SAGE-AD-103: Speaker notes project under a per-slide subheading

**Artifact:** PptxAdapter.project
**Category:** notes
**Decision:** Notes become a level-2 `HeadingNode` with text `Notes` and
path `{slide heading} > Notes`, so they are retrievable on their own via
`read_section`. Because the chunker emits one chunk per heading, notes land
in their own chunk rather than diluting the slide body.

**Expected:** Exactly one `Notes` heading, level 2, path
`Slide 2: Beta > Notes`, content equal to the notes text; the slide body
stays on the slide heading and does not leak into the notes heading;
`metadata["notes_count"] == 1`.

### TEST-SAGE-AD-104: A deck with no notes emits no Notes heading

**Artifact:** PptxAdapter.project
**Category:** notes, negative
**Expected:** No heading with text `Notes`; `metadata["notes_count"] == 0`.

### TEST-SAGE-AD-105: `pptx:has_notes` tracks notes presence

**Artifact:** PptxAdapter.project
**Category:** tags
**Expected:** The tag is present iff at least one slide carries notes.

### TEST-SAGE-AD-106: Tables project as Markdown tables

**Artifact:** PptxAdapter.project
**Category:** content recovery
**Precondition:** A slide carrying a 2x2 table with a header row.

**Expected:** The slide's content contains the header row, a `| --- | --- |`
separator, and each data row. Pipe characters inside cell text are escaped
so a stray `|` cannot corrupt the rendered table.

### TEST-SAGE-AD-107: Text inside a grouped shape is recovered

**Artifact:** PptxAdapter.project
**Category:** content recovery
**Decision:** Grouping is recursive in the OOXML shape tree; a naive
`slide.shapes` walk silently drops every grouped shape's text.

**Expected:** The grouped text box's text appears in the slide's content.

### TEST-SAGE-AD-108: Text inside a nested group is recovered

**Artifact:** PptxAdapter.project
**Category:** content recovery, edge case
**Precondition:** A group containing a group containing a text box.

**Expected:** The innermost text appears in the slide's content.

### TEST-SAGE-AD-109: Authored alt text contributes; a filename descr does not

**Artifact:** PptxAdapter.project (`_alt_text`)
**Category:** content recovery, non-text shapes
**Decision:** PowerPoint populates a picture's `descr` with the source
image's filename when the author never wrote alt text. That is a storage
artifact, not a description; projecting it would inject noise into every
deck and mask genuinely text-free slides from the `pptx:no_text` signal.
Values matching a bare image filename are therefore rejected.

**Precondition:** One picture with `descr` set to authored prose, another
with `descr` set to `diagram_v2.png`.

**Expected:** The authored alt text appears in the slide's content; the
filename does not.

### TEST-SAGE-AD-110: Shapes project in visual reading order

**Artifact:** PptxAdapter.project (`_ordered_shapes`)
**Category:** reading order
**Decision:** A slide's shape tree reflects z-order and authoring history,
not visual order. Shapes are sorted top-to-bottom then left-to-right, with a
0.25in tolerance band so shapes on one visual row read left-to-right rather
than by sub-millimetre drift.

**Precondition:** Four text boxes authored bottom-first, and right-before-left
within the shared row, so shape-tree order is the exact reverse of reading
order. A fixture in natural authoring order would pass under either
algorithm and prove nothing.

**Expected:** Content reads top, row-left, row-right, bottom.

### TEST-SAGE-AD-111: Shapes with no resolvable position sort last in tree order

**Artifact:** PptxAdapter.project (`_reading_order_key`)
**Category:** reading order, edge case
**Decision:** A shape carrying no explicit geometry and no inheritable
layout source reports a null position. Those sort into a trailing group;
because the sort is stable they retain shape-tree order, so the algorithm
degrades to shape-tree order exactly where position is unknowable instead of
scrambling.

**Precondition:** Two text boxes with their geometry stripped, plus one
positioned text box sitting lower on the slide than either.

**Expected:** The positioned shape precedes both unpositioned ones despite
sitting lowest; the unpositioned pair keeps its authoring order.

### TEST-SAGE-AD-112: `content_hash` is the SHA-256 of the raw source bytes

**Artifact:** PptxAdapter.project
**Category:** provenance
**Expected:** Equal to an independently computed
`hashlib.sha256(path.read_bytes()).hexdigest()` — hashing the projected text
instead would break re-ingest change detection.

### TEST-SAGE-AD-113: `source_modified_at` derives from the file mtime

**Artifact:** PptxAdapter.project
**Category:** provenance
**Expected:** Parses to a timezone-aware datetime equal to the file's
`st_mtime` in UTC.

### TEST-SAGE-AD-114: Title prefers the first slide's title, else the filename stem

**Artifact:** PptxAdapter.project
**Category:** title resolution
**Expected:** A deck whose first slide is titled projects that title; a deck
whose first slide has none falls back to the source filename stem.

### TEST-SAGE-AD-115: `adapter_tag_prefixes` is declared unconditionally

**Artifact:** PptxAdapter.project
**Category:** tags, re-ingest
**Decision:** Diverges deliberately from the docx and pdf adapters, which
declare the prefix only when tags were emitted (AD-089). Under that shape
the re-ingest strip never runs on a tag-free run, so a stale tag survives
exactly the re-ingest that should have cleared it. A run that emits nothing
is the run that most needs the namespace declared.

**Precondition:** A deck with body text and no notes, which emits no tags.

**Expected:** `adapter_tags == []` and `adapter_tag_prefixes == ["pptx:"]`.

### TEST-SAGE-AD-116: `max_slides` truncates projection and emits `pptx:truncated`

**Artifact:** PptxAdapter.project
**Category:** tags, configuration
**Precondition:** A five-slide deck projected with `max_slides` of 2 and 5.

**Expected:** The truncated run emits two level-1 headings, reports
`slide_count == 5` with `slides_projected == 2`, carries `pptx:truncated`,
and omits slides past the limit. The full run carries no truncation tag.

### TEST-SAGE-AD-117: `pptx:no_text` flags a slide that recovers nothing

**Artifact:** PptxAdapter.project
**Category:** tags
**Decision:** Emitted when at least one projected slide yields no
recoverable text, so a deck carrying image-only slides is discoverable for
triage without the caller reading it.

**Precondition:** A two-slide deck whose second slide holds only a picture
with a filename-valued `descr`.

**Expected:** The tag is present and the text-free slide still projects its
heading with empty content.

### TEST-SAGE-AD-118: A deck with no slides projects empty rather than raising

**Artifact:** PptxAdapter.project
**Category:** degenerate input
**Decision:** An empty projection is a legitimate outcome, not an error; the
ingestion pipeline routes empty text to terminal `abstraction_skipped`. This
mirrors the zero-page PDF case (AD-093) and is the ordinary outcome for a
content-free template.

**Expected:** `text == ""`, `headings == []`, `slide_count == 0`, title from
the filename stem, no exception.

### TEST-SAGE-AD-119: A `.potx` template is accepted

**Artifact:** PptxAdapter.project (`_open_presentation`)
**Category:** template support
**Decision:** python-pptx rejects a template at load because the main part's
OPC content type is the template flavor. The adapter copies the package to a
temporary file with that one entry rewritten; every other part is untouched.
Detection reads the declared content type rather than the file extension, so
a template arrives correctly however it is named.

**Expected:** The template's slides project normally.

### TEST-SAGE-AD-120: A corrupt or empty deck raises ValueError

**Artifact:** PptxAdapter.project
**Category:** error path
**Decision:** Partial extraction is not permitted. Projection runs before
the first store write, so a raise leaves no document record behind. Every
library failure is re-raised as `ValueError` because the tool boundary
catches only `SAGEError` and `ValueError` — any other exception type escapes
as an unhandled crash rather than an error envelope.

**Precondition:** A file carrying ZIP magic bytes followed by garbage, and a
zero-byte file.

**Expected:** Both raise `ValueError`.

### TEST-SAGE-AD-121: A password-protected deck raises ValueError naming the reason

**Artifact:** PptxAdapter.project
**Category:** error path, diagnostics
**Decision:** A password-protected OOXML file is an OLE2 compound document
wrapping the encrypted package, identifiable by magic bytes before any parse
is attempted, so it earns a diagnostic distinct from generic corruption.
**The assertion strips the source path from the message before matching.**
Every adapter interpolates the path into its diagnostics and pytest names
`tmp_path` after the test function, so a test whose own name contains the
token being matched passes on the directory name regardless of what the
adapter says.

**Expected:** `ValueError` whose message, path removed, names encryption or
a password.

### TEST-SAGE-AD-122: pptx is classified as a binary-container source type

**Artifact:** `sage/models/enums.py` (BINARY_CONTAINER_SOURCE_TYPES)
**Category:** wiring
**Decision:** A `.pptx` is a zipped OPC package, so the read path must
decline to inline its raw bytes and direct callers to the extracted-text
projection (CAS-ADR-039). Nothing else in the suite enumerates this
frozenset, so an omission would otherwise pass silently.

**Expected:** `SourceType.PPTX in BINARY_CONTAINER_SOURCE_TYPES`.

### TEST-SAGE-AD-123: The adapter is wired into the runtime adapter registry

**Artifact:** `sage/source_adapters/registry.py` (build_source_adapter_registry)
**Category:** wiring
**Decision:** Adapter selection during ingestion resolves against this
registry, so a source type absent from it raises `adapter_not_found`.
Vault configuration declares no adapters at all (CAS-ADR-046);
availability is process-wide capability fixed by the installed
implementations.

**Expected:** `build_source_adapter_registry()[SourceType.PPTX]` is a
`PptxAdapter`.

### TEST-SAGE-AD-124: A slide with no title placeholder infers its heading from the topmost text

**Artifact:** `sage/source_adapters/pptx_adapter.py` (`_infer_title_from_body`)
**Category:** heading synthesis
**Decision:** Many decks carry no title placeholders at all — programmatically
generated ones, and exports from other presentation tools, lay every slide out
as plain shapes, so the visual title is an ordinary text box. Under
placeholder-only resolution every such slide falls back to a bare `Slide N`
heading, which is a valid address but an uncitable one: the whole point of
per-slide headings is that a caller can ask for the slide *about* something.
Because body lines are already in visual reading order, the leading line is the
topmost text on the slide, which is where a title sits.

**Precondition:** A single slide built from the blank layout with two body text
boxes.

**Expected:** Heading reads `Slide 1: <first line>`; `path == text`; the
promoted line is **removed** from the body so it is not emitted twice in the
slide's chunk.

### TEST-SAGE-AD-125: A first line too long to be a title is not promoted

**Artifact:** `_infer_title_from_body`
**Category:** heading synthesis, guard
**Decision:** A heading is an address callers pass to `read_section`, so a
run-on line of body prose is unusable as one. Past `_MAX_INFERRED_TITLE_CHARS`
the slide keeps its bare heading.

**Expected:** Heading is `Slide 1`; the long line remains in the body rather
than being consumed and lost.

### TEST-SAGE-AD-126: A table row is not promoted as a title

**Artifact:** `_infer_title_from_body`
**Category:** heading synthesis, guard
**Decision:** A slide whose topmost content is a table would otherwise take
`| Mode | Returns |` as its heading. Rendered table rows are text but never
titles.

**Expected:** Heading is `Slide 1`; the rendered table stays in the body.

### TEST-SAGE-AD-127: A real title placeholder takes precedence over inference

**Artifact:** PptxAdapter.project
**Category:** heading synthesis, precedence
**Decision:** Inference is a fallback, not a competitor. When the slide has an
authored title placeholder it wins, and no body line is consumed.

**Expected:** Heading reads `Slide 1: Authored Title`; both body lines survive
in the body.

### TEST-SAGE-AD-128: Heading inference does not change the document-title chain

**Artifact:** PptxAdapter.project
**Category:** title resolution, blast radius
**Decision:** The document title stays on the placeholder-or-filename chain. A
heading inferred for slide 1 is a per-slide address, not evidence of what the
deck as a whole is called; letting it set the document title would silently
rename decks whose opening slide leads with a fragment.

**Expected:** Slide 1's heading infers, while `result.title` is the filename
stem.

### TEST-SAGE-AD-129: A post-OCR extraction failure names the source PDF

**Artifact:** `_ocr_and_extract`
**Category:** failure spelling, disclosure
**Decision:** The scanned branch OCRs to a tempfile and re-extracts from it
through the helper the native-text path also uses, so that helper names the
tempfile in the message prefix. The projection seam cannot repair it: the seam
substitutes the path it handed the adapter, and this one was created afterwards.

**Expected:** The `ValueError` names the caller's PDF, carries pypdf's own
diagnosis, and contains no path the adapter allocated.

### TEST-SAGE-AD-130: An OCR tool failure names the source, not its output

**Artifact:** `_ocr_to_tempfile`
**Category:** failure spelling, disclosure
**Decision:** The prefix names the caller's file by construction, so the
disclosure rides in the tool's interpolated text, which routinely names the
output file it was handed. AD-096 pins the same branch for tempfile cleanup
against a message that names nothing.

**Expected:** The `ValueError` names the caller's PDF, the tool's reason
survives, and the OCR tempfile is absent.

### TEST-SAGE-AD-131: An unopenable .pptx template names the source, not the shadow

**Artifact:** `_open_presentation`
**Category:** failure spelling, disclosure
**Decision:** The template branch hands python-pptx a content-type-rewritten
copy, and the library names whichever file it was given. Gating the branch on
the package's real content type rather than the filename suffix narrows what
can reach the library but does not keep the shadow out of its hands.

**Expected:** The `ValueError` names the caller's file in the library's text as
well as the prefix; `sage_potx_` and `shadow.pptx` are absent.

### TEST-SAGE-AD-132: A .pptx shadow-write failure is wrapped and names the source

**Artifact:** `_open_presentation`
**Category:** failure spelling, wrapping
**Decision:** The shadow write sits between opening the caller's package and
handing the library its copy. Left unwrapped, an `OSError` there reaches the
caller naming only the scratch file.

**Expected:** A `ValueError` naming the caller's file, carrying the write's own
reason, with no scratch path.

### TEST-SAGE-AD-133: A .dotx shadow-write failure names the source

**Artifact:** `DocxAdapter._open_document`
**Category:** failure spelling, disclosure
**Decision:** AD-074 pins the spelling when the library rejects the shadow; the
write that produces the shadow can fail too, and its `OSError` names the file
being written.

**Expected:** The `ValueError` names the caller's file, the write's reason
survives, and `sage_dotx_` is absent.

### TEST-SAGE-AD-134: OCR intermediates are redacted, not respelled

**Artifact:** `_ocr_to_tempfile`
**Category:** failure spelling, disclosure
**Decision:** The tool builds its rasters under the base directory the adapter
routes it to, and names one when it fails. Those the adapter located rather than
created, so they correspond to no file the caller sent; substituting the
caller's file for the directory would manufacture a path naming a file that
never existed.

**Expected:** The raster is gone, a fixed marker stands in its place, the tool's
reason survives, and the caller's path is intact.

### TEST-SAGE-AD-135: A source under the temp base keeps its own spelling

**Artifact:** `redact_temp_base`
**Category:** failure spelling, guard
**Decision:** Bytes staged into the temp area put the caller's file under the
same base the redaction targets. Replacing the base wherever it appears would
eat the leading part of the spelling the message exists to carry.

**Expected:** The tool's text names the staged file whole; only the surrounding
text is redacted.

### TEST-SAGE-AD-136: A resolved spelling of the temp base is also redacted

**Artifact:** `redact_temp_base`
**Category:** failure spelling, disclosure
**Decision:** A tool reports whichever spelling it was handed, and a temp
directory commonly reaches one through a symlink. Matching a single spelling
leaves the other disclosed.

**Expected:** Both the symlinked and the resolved form are replaced by the
marker; the diagnosis survives.

### TEST-SAGE-AD-137: Markdown text before the first heading is the preamble

**Artifact:** `MarkdownAdapter.project`
**Category:** projection completeness
**Decision:** Text above a document's first heading belongs to no heading, so a
projection that carries only headings loses it. The adapter reports it apart
from the headings, which keep exactly the content they had.

**Expected:** `preamble` holds the leading paragraph and table in source order;
the first heading's path and content equal those of the same source without the
leading text.

### TEST-SAGE-AD-138: Markdown front matter is not part of the preamble

**Artifact:** `MarkdownAdapter.project`
**Category:** projection completeness, guard
**Decision:** Front matter is metadata about the document, not authored body
text, and the projection has never carried it into a passage.

**Expected:** With front matter followed by a paragraph and a heading, `preamble`
is the paragraph alone.

### TEST-SAGE-AD-139: Front matter directly before the first heading leaves no preamble

**Artifact:** `MarkdownAdapter.project`
**Category:** boundary
**Expected:** `preamble` is empty.

### TEST-SAGE-AD-140: A markdown document with no headings reports no preamble

**Artifact:** `MarkdownAdapter.project`
**Category:** regression guard
**Decision:** A headingless document's whole text is its one passage already;
reporting it again as a preamble would store it twice.

**Expected:** `preamble` is empty and `text` carries the body.

### TEST-SAGE-AD-141: Rows above a setext heading formed by a table rule are kept

**Artifact:** `MarkdownAdapter.project`
**Category:** projection completeness
**Decision:** A table's last row followed by its closing dash rule parses as a
setext heading when the document is read as GFM. Whatever heading a reading finds,
the rows above it must not be lost. Read as Pandoc, the table holds no heading
(AD-163).

**Expected:** `preamble` holds the earlier rows.

### TEST-SAGE-AD-142: DOCX paragraphs and tables before the first heading are the preamble

**Artifact:** `DocxAdapter.project`
**Category:** projection completeness
**Decision:** A Title-styled paragraph is not a heading, so it is preamble text
alongside any body paragraph or table that precedes the first heading.

**Expected:** `preamble` holds all three in document order; the heading's content
is unchanged.

### TEST-SAGE-AD-143: PDF pages before the first outline entry are the preamble

**Artifact:** `PdfAdapter.project`
**Category:** projection completeness
**Expected:** With the first bookmark on the second page, `preamble` is the first
page's text and each heading's content equals that of the same outline over the
same pages.

### TEST-SAGE-AD-144: A PDF without an outline reports no preamble

**Artifact:** `PdfAdapter.project`
**Category:** regression guard
**Decision:** Such a document projects as one heading holding its whole text, so
nothing precedes that heading.

**Expected:** `preamble` is empty.

### TEST-SAGE-AD-145: Slides and sheets leave nothing before the first heading

**Artifact:** `PptxAdapter.project`, `XlsxAdapter.project`
**Category:** projection completeness
**Decision:** Every slide and every sheet is a level-1 heading, so no content can
precede the first one.

**Expected:** `preamble` is empty for both.

### TEST-SAGE-AD-146: A template's style-surface description precedes its first heading

**Artifact:** `DocxAdapter.project`
**Category:** projection completeness
**Decision:** A template's projection opens with a synthesized description of its
style surface, placed first so retrieval indexes the template by its styles. When
the template has headings that text precedes the first one, so it is preamble
text; carried only in `text`, it would reach no passage.

**Expected:** `preamble` opens with the style-surface description, followed by any
body text before the first heading; the heading's content carries none of it.

### TEST-SAGE-AD-147: An untitled markdown heading joins the section before it

**Artifact:** `MarkdownAdapter.project`
**Category:** heading addressing
**Decision:** A heading with no text addresses nothing. A path built from it
would be the empty path, which addresses text under no heading, or would carry an
empty segment. It is not a heading: its line is dropped and the text under it joins
the section before it.

**Expected:** The named headings alone are reported; the section before the
untitled heading holds its own body and then the untitled heading's body, with no
bare `#` line; the preamble is unchanged.

### TEST-SAGE-AD-148: An untitled heading before any named one joins the preamble

**Artifact:** `MarkdownAdapter.project`
**Category:** heading addressing
**Expected:** The text under an untitled heading that precedes every named heading
is part of the preamble, after the text before it.

### TEST-SAGE-AD-149: A heading under an untitled one nests under the nearest named ancestor

**Artifact:** `MarkdownAdapter.project`
**Category:** heading addressing
**Decision:** An untitled heading does not close the named heading before it, at
its own level or any other, so a heading after it nests under the nearest named
ancestor.

**Expected:** For an untitled level-2 and an untitled level-1 heading between `# A`
and `## B`, the paths are `A` and `A > B`, and `A` holds the untitled heading's body.

### TEST-SAGE-AD-150: Closing-sequence-only and whitespace-only headings are untitled

**Artifact:** `MarkdownAdapter.project`
**Category:** heading addressing
**Expected:** `# #` and `#   ` are untitled like a bare `#`.

### TEST-SAGE-AD-151: An untitled first heading does not title the document

**Artifact:** `MarkdownAdapter.project`
**Category:** regression guard
**Expected:** A bare `#` before `# Real` leaves the title `Real`.

### TEST-SAGE-AD-152: A document whose only heading is untitled has no headings

**Artifact:** `MarkdownAdapter.project`
**Category:** heading addressing
**Decision:** With no named heading the document is headingless, so its whole text
is its one passage and no preamble is reported (AD-140).

**Expected:** `headings` and `preamble` are empty; `text` carries the body.

### TEST-SAGE-AD-153: An untitled DOCX heading joins the section before it

**Artifact:** `DocxAdapter.project`
**Category:** heading addressing
**Expected:** A heading-styled paragraph with no text is not reported; the
paragraphs after it join the preceding heading's content.

### TEST-SAGE-AD-154: An untitled DOCX heading before any named one joins the preamble

**Artifact:** `DocxAdapter.project`
**Category:** heading addressing
**Expected:** Paragraphs and tables after an untitled heading that precedes every
named heading are part of the preamble.

### TEST-SAGE-AD-155: A whitespace-only DOCX heading is untitled

**Artifact:** `DocxAdapter.project`
**Category:** heading addressing
**Expected:** A heading paragraph holding only spaces is untitled, at any level.

### TEST-SAGE-AD-156: A numbered DOCX heading without text is not a heading

**Artifact:** `DocxAdapter.project`
**Category:** scope boundary
**Decision:** A number alone names nothing. A numbered heading paragraph with no
text of its own is no heading, as an unnumbered one is not, wherever its list is
set. Word shows its number, so it still advances its list (AD-320).

**Expected:** Whether the paragraph's own text is empty or only whitespace, it
starts no section, and the body after it belongs to the heading before it.

### TEST-SAGE-AD-157: A DOCX heading under an untitled one nests under the nearest named ancestor

**Artifact:** `DocxAdapter.project`
**Category:** heading addressing
**Expected:** `Heading 1 "A"`, an untitled `Heading 1`, then `Heading 2 "Child"`
gives the paths `A` and `A > Child`.

### TEST-SAGE-AD-158: An untitled PDF outline entry's pages join the entry before it

**Artifact:** `PdfAdapter.project`
**Category:** heading addressing
**Decision:** An outline entry with no title is dropped as an entry beyond the depth
cap is, so its pages fall into the preceding entry's range. Its object
representation is never used as a title.

**Expected:** The named entries alone are reported; the first holds its own page
and then the untitled entry's.

### TEST-SAGE-AD-159: An untitled first PDF outline entry's pages join the preamble

**Artifact:** `PdfAdapter.project`
**Category:** heading addressing
**Expected:** The preamble holds every page before the first titled entry.

### TEST-SAGE-AD-160: A whitespace-only PDF outline entry is untitled

**Artifact:** `PdfAdapter.project`
**Category:** heading addressing
**Expected:** A level-2 entry titled with spaces is dropped, its pages join the
entry before it, and a level-2 sibling after it keeps the path `Named > Child`.

### TEST-SAGE-AD-161: A PDF outline holding only untitled entries is no outline

**Artifact:** `PdfAdapter.project`
**Category:** heading addressing
**Expected:** The document projects as a PDF without an outline does: one heading
holding its whole text, `has_outline` false, no `pdf:has_outline` tag, and no
preamble.

### TEST-SAGE-AD-162: No heading path names an untitled heading

**Artifact:** `MarkdownAdapter.project`, `DocxAdapter.project`, `PdfAdapter.project`,
`PptxAdapter.project`, `XlsxAdapter.project`
**Category:** invariant
**Expected:** Every reported heading has text, and no segment of its path is empty.
An untitled slide is titled `Slide N`; a sheet always has a name.

### TEST-SAGE-AD-163: A Pandoc multiline table produces no heading

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Decision:** A document is read in the dialect it was written in. Pandoc writes
a table as rows ruled with dash lines; read as CommonMark, the last row and the
closing rule are a setext heading that files the rest of the document under it.
The expected headings for every Pandoc source in this section were checked against
`pandoc -f markdown` when the tests were written.

**Expected:** A headed multiline table whose section titles are plain paragraphs
projects with no headings. Control: the CommonMark reading of the same source
holds one heading.

### TEST-SAGE-AD-164: A Pandoc table among real headings leaves only the real headings

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Expected:** Only the ATX headings are reported, with their paths, and the
table's lines stay in the content of the section holding the table, including a
last row that spans two lines.

### TEST-SAGE-AD-165: No Pandoc table form produces a heading

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Expected:** With the dialect declared as Pandoc, a headed simple table, a
headerless simple table, a headerless multiline table and a grid table each report
no heading, and a heading below the table is still reported. Controls: the
CommonMark reading of each of the first three holds a heading made from the table;
CommonMark cannot read a grid table as a heading, so that case pins only that the
Pandoc reading consumes it. An ATX heading directly over a column rule, with or
without a row under the rule, stays a heading: pandoc reads a heading before a
table, so the heading line is never a table header.

### TEST-SAGE-AD-166: A Pandoc title block marks a document as Pandoc

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Expected:** A document opening with a `%` title block and holding a headerless
multiline table, with no dialect declared, reports only its real heading, and the
title block is part of the preamble.

### TEST-SAGE-AD-167: The dialect is detected when none is declared

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Expected:** AD-163's source with no config reports no headings, and so does the same
kind of table nested in a blockquote, a list item, or a list item inside a blockquote.
A Pandoc block opened by a rule inside a list item and not closed there ends with the
item: a heading after the list is still reported, detected or declared Pandoc, as
pandoc reads it. Control: declared as GFM each reports the table
heading, so detection, not the reader alone, removes it.

### TEST-SAGE-AD-168: A declared dialect takes precedence over detection

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Decision:** Detection keys only on markers no CommonMark or GFM author writes: a
column rule beside a table row, a grid-table border, a `%` title block. A dash rule,
a line of text and a dash rule is a table to Pandoc and a heading to CommonMark, so
it is no marker, and a document that is Pandoc only in that shape is read as Pandoc
only when declared.

**Expected:** AD-163's source declared as GFM reports the table heading. A document
of a dash rule, a line and a dash rule, then `# Real`, reports `Cell` and `Real`
undeclared and only `Real` declared as Pandoc.

### TEST-SAGE-AD-169: A marker in code or front matter does not make a document Pandoc

**Artifact:** `MarkdownAdapter.project`
**Category:** dialect
**Expected:** A column-rule table inside a fenced code block, an indented code
block, raw HTML, or front matter leaves the document read as GFM: the dash-rule
shape below it still reports its heading.

### TEST-SAGE-AD-170: An unrecognized dialect is refused

**Artifact:** `MarkdownAdapter.project`
**Category:** configuration
**Expected:** A dialect other than `gfm` or `pandoc` raises `ValueError` naming
both, rather than falling back to detection.

### TEST-SAGE-AD-171: A vault's declared dialect reaches the adapter, and a request's wins

**Artifact:** `IngestionService.ingest`
**Category:** configuration
**Expected:** With `adapter_defaults` declaring the markdown dialect Pandoc, the
dash-rule document of AD-168 is stored with the heading path `Real` only; the same
ingest with a request config declaring GFM stores `Cell` as well.

### TEST-SAGE-AD-172: Every markdown document in the repository projects as it did

**Artifact:** `MarkdownAdapter.project`
**Category:** regression guard
**Expected:** For every tracked `.md` file, the headings (level, text, path and
content) and preamble equal those of the adapter reading the same file as
CommonMark.

### TEST-SAGE-AD-173: GFM and CommonMark shapes project as they did

**Artifact:** `MarkdownAdapter.project`
**Category:** regression guard
**Expected:** A pipe table with alignment, a pipe table set off from a following
thematic break, setext headings, front matter, a `#` line in fenced code, a spaced thematic
break set off by blank lines, a grid-table border with no row under it, a `%`
line after the first, and an ATX or setext heading directly over a spaced thematic
break (bare or quoted) report the headings they did; none of those holds a Pandoc
marker, since a heading beside a rule is not a table row. The one change is pinned: a pipe table directly followed by
a dash rule is a GFM table, so its rows are no longer read as a heading.

### TEST-SAGE-AD-174: Reading a dialect never adds a heading

**Artifact:** `MarkdownAdapter.project`
**Category:** invariant
**Decision:** A document whose CommonMark reading holds no heading projects the same
in every dialect, so only documents with headings can be affected.

**Expected:** Over the AD-172 corpus and every source in AD-163 to AD-173, the
reported (level, text) sequence is a subsequence of the CommonMark reading's.

### TEST-SAGE-AD-175: The markdown adapter reports version 0.8.0

**Artifact:** `MarkdownAdapter.project`
**Category:** provenance
**Expected:** `MarkdownAdapter.VERSION` and a projection's `adapter_version` are
`0.8.0`.

### TEST-SAGE-AD-176: A vault config naming an unknown markdown dialect is refused

**Artifact:** `VaultConfig` (`adapter_defaults.markdown.dialect`)
**Category:** configuration
**Decision:** A dialect the adapter would refuse at projection is refused when the
vault config is written, so the error reaches whoever wrote it rather than every
later ingest.

**Expected:** `dialect: pandc` under `adapter_defaults.markdown` fails validation,
naming the key and both accepted values; `gfm` and `pandoc` are each accepted; the
schema's enum equals the adapter's dialect set. Tests live in
`tests/sage/test_adapter_defaults_migration.py`.

### TEST-SAGE-AD-177: Each adapter refuses a config value it cannot use

**Artifact:** `MarkdownAdapter`, `PdfAdapter`, `PptxAdapter`, `XlsxAdapter`, `DocxAdapter` (`project`)
**Category:** configuration
**Decision:** A config value an adapter cannot use is refused with
`AdapterConfigError` naming the key and the value, before the source is read,
rather than failing inside the adapter's library as an untyped error. The accepted
values are the ones `vault_config.schema.json` documents under `adapter_defaults`.

**Expected:** `dialect: "pandc"` (markdown); `max_pages` of `"ten"`, `0` or `true`
(pdf); `max_slides` of `"ten"` or `0` (pptx); `preview_rows` or `max_sheets` of
`"ten"` or `0` (xlsx); and a `heading_style_map` that is not a mapping, or maps a
style to a level outside 1 to 9 or to a non-integer (docx), each raise
`AdapterConfigError` whose `key` and `value` equal the offending key and value. The
same config against a source that does not exist raises `AdapterConfigError` too,
so the refusal precedes reading the source, and `check_config` refuses every case
with the same key and value without being given a source at all. A boolean heading
level in `heading_style_map` is refused like any other non-integer.

### TEST-SAGE-AD-178: Config values the schema accepts still take effect

**Artifact:** `PdfAdapter`, `PptxAdapter`, `XlsxAdapter`, `DocxAdapter`, `MarkdownAdapter` (`project`)
**Category:** configuration
**Expected:** At the boundary each accepted value projects and has its effect:
`max_pages: 1` projects one page of a two-page PDF, `max_slides: 1` one slide of a
two-slide deck, `preview_rows: 1` one data row, `max_sheets: null` every sheet,
`heading_style_map: {"Title": 9}` a level-9 heading, and `dialect: "pandoc"`
projects; `check_config` accepts each of them.

### TEST-SAGE-AD-179: An unrecognized config key is ignored, not refused

**Artifact:** source adapters (`project`)
**Category:** configuration
**Expected:** A config naming a key the adapter does not read projects exactly as
no config does.

### TEST-SAGE-AD-180: A malformed source is not reported as a config refusal

**Artifact:** `PptxAdapter.project`, `DocxAdapter.project`
**Category:** error-envelope
**Expected:** A corrupt source with no config raises `SourceReadError`, the
`ValueError` subclass an adapter reports an unreadable source with, and not
`AdapterConfigError`.

### TEST-SAGE-AD-181: ingest_document reports a refused config value as adapter_config_invalid

**Artifact:** MCP `ingest_document`
**Category:** error-envelope
**Expected:** Ingesting a markdown source with `config={"dialect": "pandc"}` returns
the envelope `error: adapter_config_invalid` with `detail` exactly
`{"source_type": "markdown", "key": "dialect", "value": "pandc"}`, and no document
is created.

### TEST-SAGE-AD-182: The Core API ingest route reports a refused config value as a 400

**Artifact:** `POST /sage_vaults/{vault_id}/documents`
**Category:** error-envelope
**Expected:** The same request answers 400 with `code: adapter_config_invalid` and
the same `detail`.

### TEST-SAGE-AD-183: A batch ingest reports a refused vault default per file

**Artifact:** `POST /sage_vaults/{vault_id}/documents:batch`
**Category:** error-envelope
**Expected:** Under `adapter_defaults.xlsx.preview_rows: "ten"`, the workbook's
per-file error carries `code: adapter_config_invalid` and `detail`
`{"source_type": "xlsx", "key": "preview_rows", "value": "ten"}`, while a markdown
file in the same batch is ingested.

### TEST-SAGE-AD-184: recompute_pipeline reports a refused vault default as adapter_config_invalid

**Artifact:** MCP `recompute_pipeline`
**Category:** error-envelope
**Expected:** A workbook ingested with a per-request `preview_rows` that overrides
the vault's `"ten"` re-projects cleanly while that request config is recorded on
the document. With no request config recorded -- as on a document ingested before
it was -- it is re-projected under the vault default alone: the call returns
`error: adapter_config_invalid` with the exact `detail`, and a second call returns
the same error rather than reporting work in flight.

### TEST-SAGE-AD-185: A malformed source is not reported as a config refusal

**Artifact:** batch ingest per-file errors, MCP `ingest_document`
**Category:** error-envelope
**Expected:** A corrupt `.docx` with no config is reported as the source's fault,
not the config's: a per-file error and an MCP envelope carrying
`source_unreadable`, never `adapter_config_invalid`.

### TEST-SAGE-AD-186: A refused config value retains nothing

**Artifact:** `IngestionService.ingest` (MCP `ingest_document`)
**Category:** error-envelope
**Decision:** A config refusal is the caller's to correct and depends on nothing
but the request, so it is raised above retention, as the relocation and force-pin
refusals are: below it, a novel external file would be copied into the vault and
then refused, leaving a retained file with no document.

**Expected:** Ingesting an absolute markdown source from outside the vault with
`config={"dialect": "pandc"}` returns `adapter_config_invalid`, and no file of that
name exists anywhere under the vault's source tree.

### TEST-SAGE-AD-187: A dry run reports a refused config value

**Artifact:** MCP `ingest_document` with `dry_run=true`
**Category:** error-envelope
**Expected:** The same request as a dry run returns `adapter_config_invalid` with the
same detail, rather than a preview of an ingest that would be refused.

### TEST-SAGE-AD-188: A vault config write refuses an adapter default its adapter cannot use

**Artifact:** `VaultConfig._validate_adapter_defaults`; `POST /sage_vaults`,
`PUT /sage_vaults/{vault_id}/config`
**Category:** error-envelope
**Decision:** Each `adapter_defaults` entry is checked by the adapter that reads it
(`SourceAdapter.check_config`), the check projection applies, so the write refuses a
value exactly when projection would (CAS-ADR-047: strict on write).

**Expected:** Validating a configuration whose `adapter_defaults` carries a pdf
`max_pages: 0`, pptx `max_slides: "3"`, xlsx `preview_rows: true`, xlsx
`max_sheets: -1` or docx `heading_style_map: {"Custom Section": 10}` raises, naming
`adapter_defaults.<source_type>.<key>`; a value the adapter reads for each key
validates. Over REST, both write surfaces answer 400 `vault_config_validation_error`
with the path in `detail.errors`, the update leaves the served config unchanged, the
create registers no vault, and a readable value saves.

### TEST-SAGE-AD-189: A stored adapter-defaults problem loads with a warning

**Artifact:** Stored `VaultConfig` validation; YAML fixtures through `tests.helpers.vault_config_file`
**Category:** lifecycle
**Decision:** A stored configuration loads under `STORED_CONFIG_CONTEXT`: a refused
parameter, a markdown dialect none reads, a key naming no source type and a
non-mapping entry are each logged and loaded, since a rejected declaration drops its
vault from discovery (CAS-ADR-047: lenient on load).

**Expected:** For each YAML fixture, validation under the stored context keeps
the value and logs one `loaded leniently` warning with its path. The request
path refuses the same value, as covered by the strict-validation cases above.

AD-183 and AD-184 hold their refused vault default the one way it still reaches a
running vault after AD-188: stored before the refusal existed and loaded under
`STORED_CONFIG_CONTEXT`, each arm first confirming that the write path refuses it.

---

## 12. Structured-Data Source Adapter

Covers `sage/source_adapters/structured_data_adapter.py`, which reads JSON,
JSON Lines, YAML, TOML, XML, CSV and TSV, choosing the parser (and, for delimited
text, the delimiter) by extension. A data file's keys
are not a document's sections, so the projection has no headings; the whole
file is one section, which the ingestion service divides at blank lines first.
The adapter puts a blank line between records -- the members of a container
whose members are all containers -- so a division falls between records.
Implemented by `TestStructuredDataAdapter` in `tests/sage/test_adapters.py`.

### TEST-SAGE-AD-190: Each record is one paragraph

**Artifact:** StructuredDataAdapter.project
**Category:** happy path
**Precondition:** A JSON envelope holding an array of thirteen flat records.

**Expected:** No headings and no preamble; the projection parses to the source
data; splitting it at blank lines gives one unit per record, each record's id
and note in exactly one unit, with the envelope in the first.

### TEST-SAGE-AD-191: Minified JSON projects as the indented form does

**Artifact:** StructuredDataAdapter.project
**Category:** normalization
**Expected:** The same data written indented and minified projects to identical
text, so a minified source gains the line structure a division needs.

### TEST-SAGE-AD-192: Only a container of containers is separated

**Artifact:** StructuredDataAdapter.project
**Category:** record boundary
**Decision:** A container is separated only when every member is a container. A
record with scalar fields keeps its fields together; its nested list of objects
is separated.

**Expected:** No blank line between a record's scalar fields; a blank line
between the objects of its nested list and between the records.

### TEST-SAGE-AD-193: JSON Lines project one paragraph per line

**Artifact:** StructuredDataAdapter.project
**Category:** happy path
**Expected:** Each blank-line unit parses to the corresponding record.

### TEST-SAGE-AD-194: YAML keeps comments and separates records

**Artifact:** StructuredDataAdapter.project
**Category:** comment preservation
**Decision:** YAML keeps its source text and gains only blank lines, placed
above a record's leading comment so the comment stays with its record.

**Expected:** Parsed data unchanged; every source line present; a blank line
above each record after the first, and none above the first.

### TEST-SAGE-AD-195: YAML separates records in every document of a stream

**Artifact:** StructuredDataAdapter.project
**Category:** multi-document
**Expected:** Records are separated within each document of a `---` stream.

### TEST-SAGE-AD-196: A YAML insertion that would change the data is not made

**Artifact:** StructuredDataAdapter.project
**Category:** self-check
**Precondition:** A kept-chomping block scalar (`|+`) directly above a record.

**Expected:** The projection is the source text unchanged, because the file's one
blank line would become part of the scalar.

### TEST-SAGE-AD-197: TOML separates tables and keeps comments

**Artifact:** StructuredDataAdapter.project
**Category:** comment preservation
**Expected:** Parsed data unchanged; comments kept; a blank line above each
table header.

### TEST-SAGE-AD-198: A TOML insertion that would change the data is not made

**Artifact:** StructuredDataAdapter.project
**Category:** self-check
**Precondition:** A header-shaped line inside a multi-line string, followed by
another table.

**Expected:** Parsed data unchanged; no blank line inside the string; the table
after it is still separated.

### TEST-SAGE-AD-199: The projection parses to the source data

**Artifact:** StructuredDataAdapter.project
**Category:** round trip
**Expected:** For each of `.json`, `.jsonl`, `.yaml`, `.yml`, `.toml`, `.xml`,
`.csv` and `.tsv`, parsing the projection yields the data parsing the source
does, with no headings. For the delimited formats the data is the rows, empty
rows excluded, and the fixtures carry a quoted delimiter, a doubled quote and
CRLF line endings.

### TEST-SAGE-AD-200: An unparseable source is a read error

**Artifact:** StructuredDataAdapter.project
**Category:** refusal
**Expected:** Malformed JSON, JSON Lines, YAML, TOML or XML, a CSV or TSV with
an unterminated quoted field, a CSV cell longer than the `csv` module's field
limit, bytes that are not UTF-8 in any format, and an extension none of the
formats uses each raise `SourceReadError` naming the source. A claimed
extension is refused by its parser, not as unclaimed.

### TEST-SAGE-AD-201: YAML is read without constructing objects

**Artifact:** StructuredDataAdapter.project
**Category:** safety
**Expected:** A tag naming a Python object is refused as a read error and
nothing is constructed.

### TEST-SAGE-AD-202: The title comes from the data or the filename

**Artifact:** StructuredDataAdapter.project
**Category:** title
**Expected:** A top-level `title`, then `name`, then `info.title` string; a
root that is not a mapping, a non-string or a blank value falls back to the
filename stem.

### TEST-SAGE-AD-203: An ADR filename contributes its id

**Artifact:** StructuredDataAdapter.project
**Category:** tier3 extraction
**Expected:** `cas-adr-012_example.json` carries `{"adr_id": "012"}` in
`adapter_tier3_metadata`.

### TEST-SAGE-AD-204: Structured data is a registered text source

**Artifact:** `sage/source_adapters/registry.py`, `BINARY_CONTAINER_SOURCE_TYPES`
**Category:** registration
**Expected:** The registry maps `structured_data` to the adapter, and the type
is not a binary container, so its content is returned as text.

### TEST-SAGE-AD-205: Records are not divided across passages

**Artifact:** `IngestionService._chunk_projection`
**Category:** passage division
**Precondition:** An embedder bound admitting about three records.

**Expected:** More than one passage; no record's id in two passages; the
passages join back to the projection exactly.

### TEST-SAGE-AD-206: An unclaimed extension is refused rather than guessed

**Artifact:** StructuredDataAdapter.project
**Category:** refusal
**Precondition:** A `.txt` file whose body parses as JSON.

**Expected:** `SourceReadError` whose message names every declared extension, so
an adapter that guessed a parser -- succeeding, or failing with that parser's own
complaint -- fails the test.

### TEST-SAGE-AD-207: One refused YAML insertion leaves the others

**Artifact:** StructuredDataAdapter.project
**Category:** self-check
**Precondition:** A kept-chomping block scalar followed by three records.

**Expected:** Parsed data unchanged; the record after the scalar stays joined to
it; every later record is separated.

### TEST-SAGE-AD-208: XML keeps its text and separates repeated records

**Artifact:** StructuredDataAdapter.project
**Category:** happy path
**Precondition:** A scan report with an XML declaration, an entity-free document
type declaration, a processing instruction, a comment, and three hosts of three
ports each, every fact held in attributes.

**Expected:** No headings; removing the added blank lines gives the source text
exactly; split at blank lines, each port is its own unit and each address is in
exactly one unit; attribute values, the declaration, the document type, the
processing instruction and the comment are present verbatim.

### TEST-SAGE-AD-209: Document-style XML projects as its source

**Artifact:** StructuredDataAdapter.project
**Category:** mixed content
**Decision:** An element holding text beside child elements gets no insertions
inside it.

**Expected:** A document whose body mixes text with repeated paragraphs, each
itself mixed content, projects identical to its source and takes its title from
its `<title>` child.

### TEST-SAGE-AD-210: Only line-leading repeats in element-only content are separated

**Artifact:** StructuredDataAdapter.project
**Category:** record boundary
**Expected:** A blank line above an element that follows a sibling of its own tag
at the start of its line, placed above a one-line comment directly before it;
none between siblings of different tags, above a sibling that opens on the
line where the one before it closes or on the line it shares with it, or
inside a mixed-content parent. The same file with CRLF line endings gains the
same blank lines, each ending CRLF, and with CR line endings, each ending CR.
Lines are counted as the parser counts them, so a lone CR inside a text node or
an attribute does not move a blank line onto the wrong record. A comment
spanning several lines directly above a separated element stays with it: the
blank line goes above the line that opens it; one that opens on a line holding
anything else is not a block, and the blank line goes directly above the element.

### TEST-SAGE-AD-211: Entities and external references are refused unfetched

**Artifact:** StructuredDataAdapter.project
**Category:** safety
**Precondition:** A local HTTP server counting requests.

**Expected:** A single small internal entity, nested internal entities, an
external entity and an external document type definition, the last two
addressed to the server, each raise
`SourceReadError` naming the source, and the server receives no request. A
direct fetch from the test reaches it, so the count is live.

### TEST-SAGE-AD-212: A document type declaration without entities is accepted

**Artifact:** StructuredDataAdapter.project
**Category:** safety
**Expected:** A file whose internal subset declares an element but no entity
projects, with the declaration present verbatim.

### TEST-SAGE-AD-213: One insertion that would change the tree is dropped alone

**Artifact:** StructuredDataAdapter.project
**Category:** self-check
**Precondition:** Record boundaries supplemented, by fault injection, with a line
inside a multi-line text node.

**Expected:** The text node is unchanged and every record boundary still carries
its blank line.

### TEST-SAGE-AD-214: An XML title comes from the root or the filename

**Artifact:** StructuredDataAdapter.project
**Category:** title
**Expected:** The root's `title` attribute, then the text of its first `<title>`
child, including the text of markup inside it, with whitespace runs collapsed;
a blank value, or neither, falls back to the filename stem. A declaration
naming another encoding does not re-decode the UTF-8 text.

### TEST-SAGE-AD-215: Each delimited row is one paragraph

**Artifact:** StructuredDataAdapter.project
**Category:** happy path
**Precondition:** A CSV file of a header row and thirteen data rows.

**Expected:** No headings and no preamble; splitting the projection at blank
lines gives fourteen units, one per row with the header its own unit, and each
row's id and note in exactly one unit; the title is the filename stem.

### TEST-SAGE-AD-216: A quoted field spanning lines stays with its row

**Artifact:** StructuredDataAdapter.project
**Category:** record boundary
**Precondition:** A CSV whose middle row holds a quoted field containing two
line breaks, followed by a row opening with `#`.

**Expected:** The row's id and the field's last line share one unit; no blank
line is inserted inside the field; the `#` row is a row, separated on both
sides, not a comment carried with the row below; the projection parses to the
source rows.

### TEST-SAGE-AD-217: The extension selects the delimiter

**Artifact:** StructuredDataAdapter.project
**Category:** dialect
**Precondition:** Tab-separated bytes with a field holding a comma and a
middle row whose second field is quoted around a line break, saved as `.tsv`
and as `.csv`.

**Expected:** As `.tsv`, the rows parse tab-delimited with the comma inside its
field, the quoted field spans its line break whole, and each row is one
blank-line unit. There is no sniffing: as `.csv` the quote sits mid-field and
opens nothing, so a blank line falls between the field's two lines.

### TEST-SAGE-AD-218: Rows are not divided across passages

**Artifact:** `IngestionService._chunk_projection`
**Category:** passage division
**Precondition:** A CRLF-terminated CSV whose notes are quoted around a line
break, and an embedder bound admitting about three rows.

**Expected:** More than one passage; no row's id in two passages; each row's id
and the second line of its note share a passage; the passages join back to the
projection exactly. Each inserted blank line is a bare line feed, which the
splitter takes as a paragraph break whatever the rows' own line endings.

### TEST-SAGE-AD-219: Rows are separated whatever the line endings

**Artifact:** StructuredDataAdapter.project
**Category:** line endings
**Precondition:** The same rows, one holding a quoted field spanning two lines,
terminated LF, CRLF and CR.

**Expected:** Each parses back to the source rows, and splitting at two
consecutive line feeds gives one unit per row in every case. The reader ends a
line at CRLF, a lone CR or a lone LF, and row positions are counted the same
way.

### TEST-SAGE-AD-220: A blank line already in the source still separates

**Artifact:** StructuredDataAdapter.project
**Category:** record boundary
**Precondition:** Rows with a blank line of the source's own between two of
them and a line holding one space, terminated LF, CRLF and CR.

**Expected:** Each parses back to the source rows, and splitting at two
consecutive line feeds gives one unit per row in every case, the space-only
line its own row. Under LF the source's blank line is the separator and nothing
is added above the row after it; under CRLF one line feed is added and under CR
two, since the source's blank line is not two consecutive line feeds and the
reader takes CR LF as a single line end. The exact projection is pinned for
each ending.

### TEST-SAGE-AD-221: XML records are not divided across passages in any line ending

**Artifact:** `IngestionService._chunk_projection`
**Category:** passage division
**Precondition:** An XML record set, each record an element spanning several
lines, terminated LF, CRLF and CR, and an embedder bound admitting about three
records. The inserted blank lines take the file's own terminator.

**Expected:** More than one passage in every ending; no record's id in two
passages; each record's id and its closing tag share a passage; no passage
begins with a line feed; the passages join back to the projection exactly. LF
is the control: it passed before the splitter recognised CRLF and CR blank
lines.

## 13. Parser Resource Bounds and Off-Loop Projection

### TEST-SAGE-AD-222: A workbook's declared dimension does not size its rows

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** 1,500 one-cell rows under a sheet declaring the maximum dimension.

**Expected:** Peak traced memory under 64 MiB; dimensions report 1,500 rows and 1 column; the row line reads `1500 rows x 1 columns`, not a lower bound.

### TEST-SAGE-AD-223: The row scan stops at its ceiling and reports a lower bound

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** The row ceiling lowered to 100 over a 150-row sheet.

**Expected:** Dimensions report 100 rows and the text reads `at least 100 rows`.

### TEST-SAGE-AD-224: A package with an extreme compression ratio is refused

**Artifact:** `check_zip_package via the docx, pptx and xlsx adapters`
**Category:** resource bound
**Precondition:** An ordinary package of each kind with a 4 MiB member of zero bytes added.

**Expected:** `SourceReadError` from `project` for each kind.

### TEST-SAGE-AD-225: A package over the total uncompressed limit is refused

**Artifact:** `check_zip_package via the docx, pptx and xlsx adapters`
**Category:** resource bound
**Precondition:** The total limit lowered to 64 KiB and a 128 KiB incompressible member added.

**Expected:** `SourceReadError` from `project` for each kind.

### TEST-SAGE-AD-226: Ordinary packages pass the decompression check

**Artifact:** `check_zip_package`
**Category:** resource bound (control)
**Precondition:** An ordinary docx, pptx and xlsx.

**Expected:** The check returns without raising.

### TEST-SAGE-AD-227: TOML separation is bounded on header-shaped string lines

**Artifact:** `StructuredDataAdapter.project`
**Category:** resource bound
**Precondition:** A TOML file whose multi-line string holds 3,000 header-shaped lines, followed by one real table.

**Expected:** Projection completes in under 3 s and keeps the real table.

### TEST-SAGE-AD-228: TOML separation still separates ordinary tables

**Artifact:** `StructuredDataAdapter.project`
**Category:** resource bound (control)
**Precondition:** An ordinary TOML file with two tables.

**Expected:** A blank line stands above each table.

### TEST-SAGE-AD-229: Stripping filename duplication noise is linear

**Artifact:** `filename_parser._strip_finder_noise`
**Category:** resource bound
**Precondition:** A stem of 20,000 repetitions of ` copy` followed by `x`.

**Expected:** Completes in under 0.5 s.

### TEST-SAGE-AD-230: The linear noise strip matches the pattern it replaces

**Artifact:** `filename_parser._strip_finder_noise`
**Category:** equivalence
**Precondition:** Stems composed from the pattern's own pieces (property test).

**Expected:** The result equals the stem cut at the original trailing-noise pattern's match.

### TEST-SAGE-AD-231: An overlong filename stem is not parsed

**Artifact:** `FilenameParser.parse`
**Category:** resource bound
**Precondition:** Stems of 1,025 and 1,024 characters carrying a date and a version, and a short one.

**Expected:** The 1,025-character stem comes back as its own title with nothing extracted, quickly; the 1,024-character and short stems are parsed.

### TEST-SAGE-AD-232: Projection runs on a worker thread

**Artifact:** `ingestion._run_projection`
**Category:** event loop
**Precondition:** An adapter recording the thread its projection runs on.

**Expected:** The thread name starts `sage-project`.

### TEST-SAGE-AD-233: /health is served while a projection blocks

**Artifact:** `ingestion._run_projection, /health`
**Category:** event loop
**Precondition:** An adapter blocking on an event released only after /health answers.

**Expected:** /health answers 200 and the projection then completes with the event set.

### TEST-SAGE-AD-234: Row width is capped at the column ceiling

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** 50 rows each holding a value in the first and the last sheet column.

**Expected:** The reported column count is at most the ceiling, and is 1.

### TEST-SAGE-AD-235: Every projection site in the ingestion service runs through the worker

**Artifact:** `ingestion module source`
**Category:** event loop
**Precondition:** The module's syntax tree.

**Expected:** No `await <x>.project(...)`; at least four `_run_projection` calls.

### TEST-SAGE-AD-236: A package over the member limit is refused

**Artifact:** `check_zip_package via the docx, pptx and xlsx adapters`
**Category:** resource bound
**Precondition:** The member limit lowered to five past an ordinary package's count and ten tiny members added.

**Expected:** `SourceReadError` from `project` for each kind.

### TEST-SAGE-AD-237: Projection sees the caller's context variables

**Artifact:** `ingestion._run_projection`
**Category:** event loop
**Precondition:** A context variable set by the caller; an adapter that reads it and one that raises.

**Expected:** The adapter reads the caller's value; the adapter's `KeyError` reaches the caller unchanged.

### TEST-SAGE-AD-238: A calculation chain does not count as stored columns

**Artifact:** `check_projection_work` and `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** A two-column workbook of 300 formula rows, a 300-entry calculation chain and column formatting declared from column C to XFD.

**Expected:** Admitted at the default limits; the projection holds the last row's cells.

### TEST-SAGE-AD-239: A column-formatting span is not a stored column

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** Five rows of two cells and column formatting declared from column A to XFD; `max_columns` lowered to 2.

**Expected:** Admitted; the projection holds the last row's cells.

### TEST-SAGE-AD-240: A row at the bound is admitted beside a rowless part

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** `max_columns` lowered to 2; one workbook whose only row holds two cells followed by a one-entry calculation chain, one whose row holds three.

**Expected:** The first is admitted; the second raises `SourceReadError` for the stored column limit.

### TEST-SAGE-AD-241: A stored-column refusal names its sheet, part, row and limit

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** Sheet `Wide` with rows 1 and 3 stored and row 3 holding three cells; `max_columns` lowered to 2; the workbook relationship naming the sheet's part absolutely, then relative to the workbook part.

**Expected:** `SourceReadError` whose detail names sheet `Wide`, part `xl/worksheets/sheet1.xml`, row 3, the three stored cells and `max_columns is 2`.

### TEST-SAGE-AD-242: A stored-row refusal names its count and limit

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** 150 one-cell rows; `max_rows` lowered to 100.

**Expected:** `SourceReadError` whose detail is `workbook row limit: 101 rows across the workbook; max_rows is 100`.

### TEST-SAGE-AD-243: A refusal quotes a hostile sheet name inertly

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** The sheet renamed in the workbook part to a newline followed by 200 characters; `max_columns` lowered to 1.

**Expected:** The refusal detail is one line under 200 characters, with the name escaped and truncated.

### TEST-SAGE-AD-244: Rows are matched by namespace, not name

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** One five-row workbook carrying a drawing part whose anchor holds an `<xdr:row>`, with `max_rows` 5; one five-row workbook whose rows are written under a prefix bound to the SpreadsheetML namespace, with `max_rows` 4.

**Expected:** The first is admitted; the second is refused with `workbook row limit: 5 rows across the workbook; max_rows is 4`.

### TEST-SAGE-AD-245: A refusal names the sheet holding the row

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** Sheets `First` (two cells) and `Second` (three cells in row 1); `max_columns` lowered to 2.

**Expected:** The refusal names sheet `Second` and part `xl/worksheets/sheet2.xml`.

### TEST-SAGE-AD-246: Every other guard refusal names place, measure and limit

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** One sheet rewritten in turn to carry a 19-character cell reference, row reference `1x`, row 2000000 or cell `ZZZ1`; separately, `max_depth` lowered to 3.

**Expected:** Each refusal's detail names the sheet and part, the measured value and the limit.

### TEST-SAGE-AD-247: Rows and parse work are bounded across the package

**Artifact:** `XlsxAdapter.project`
**Category:** resource bound
**Precondition:** Two sheets of 60 rows; `max_rows` 100, then `max_parse_nodes` one above the largest single part's element count.

**Expected:** Both are refused, reporting 101 rows across the workbook and one node over the limit across the package.


### TEST-SAGE-AD-248: A hyperlink's visible text is kept

**Artifact:** `sage/source_adapters/docx_adapter.py` (DocxAdapter.project)
**Category:** projection, run wrappers
**Precondition:** A paragraph of "Read the ", a `w:hyperlink` whose run reads "release notes", and " first.".

**Expected:** "Read the release notes first." appears in `result.text`, matching python-docx's `paragraph.text` for the same file.

**Rationale:** The link's words are what a reader sees; the target URL is not paragraph text and stays out.

### TEST-SAGE-AD-249: Text in a tracked insertion is kept

**Artifact:** `DocxAdapter.project`
**Category:** projection, revisions
**Precondition:** "Payment is due ", a `w:ins` whose run reads "within thirty days ", then "of invoice.".

**Expected:** "Payment is due within thirty days of invoice." appears in `result.text`.

**Rationale:** Within a paragraph's runs, the projection reads a tracked insertion as accepted, the view Word shows by default.

### TEST-SAGE-AD-250: Text in a tracked deletion is excluded

**Artifact:** `DocxAdapter.project`
**Category:** projection, revisions
**Precondition:** As AD-249, with two tracked deletions before the insertion: one whose run carries `w:delText` "immediately " (Word's form) and one whose run carries `w:t` "on demand ".

**Expected:** The accepted sentence appears, and neither "immediately" nor "on demand" does. The second deletion shows the exclusion comes from not entering `w:del`, not from the run's text element.

**Rationale:** Deleted text is not part of the accepted document. Including it would put both the old and new wording in one sentence.

### TEST-SAGE-AD-251: An inline content control's text is kept

**Artifact:** `DocxAdapter.project`
**Category:** projection, run wrappers
**Precondition:** "Prepared for ", a run-level `w:sdt` aliased "Client" whose content reads "Northwind Traders", then ".".

**Expected:** "Prepared for Northwind Traders." appears in `result.text`.

### TEST-SAGE-AD-252: Nested wrappers are kept in headings and table cells

**Artifact:** `DocxAdapter.project`
**Category:** projection, run wrappers
**Precondition:** A Heading 1 paragraph "Terms for " followed by a content control reading "Northwind" inside a tracked insertion; a one-cell table whose paragraph is "See " and a hyperlink reading "schedule B".

**Expected:** The only heading's text is "Terms for Northwind"; `result.text` contains "| See schedule B |".

### TEST-SAGE-AD-253: Runs in every other transparent wrapper are kept

**Artifact:** `DocxAdapter.project`
**Category:** projection, run wrappers
**Precondition:** For each of `w:moveTo`, `w:smartTag`, `w:customXml`, `w:fldSimple`, `w:dir` and `w:bdo` in turn, a paragraph "Ship to ", that wrapper around a run reading "Leeds", then " today.".

**Expected:** "Ship to Leeds today." appears in `result.text` for every wrapper.

### TEST-SAGE-AD-254: Text at a move's origin is excluded

**Artifact:** `DocxAdapter.project`
**Category:** projection, revisions
**Precondition:** A `w:moveFrom` whose run carries `w:t` "Urgent. ", then "Review the draft. ", then a `w:moveTo` whose run reads "Urgent.".

**Expected:** "Review the draft. Urgent." appears and "Urgent." appears exactly once.

**Rationale:** Moved text is read where it was moved to, as Word shows it with revisions accepted. The origin carries `w:t`, so a reader that collects every `w:t` in the paragraph would read it twice.

### TEST-SAGE-AD-255: A text box with a fallback copy does not repeat its text

**Artifact:** `DocxAdapter.project`
**Category:** projection, run wrappers
**Precondition:** A paragraph "Body text." followed by a run holding `mc:AlternateContent` whose `mc:Choice` and `mc:Fallback` each carry the same text box reading "Boxed note".

**Expected:** "Body text." appears, and "Boxed note" appears at most once.

**Rationale:** Word stores a text box twice, once for current readers and once as a fallback. A reader that collects every `w:t` beneath the paragraph would repeat it.

### TEST-SAGE-AD-256: A content control showing its placeholder contributes no text

**Artifact:** `DocxAdapter.project`
**Category:** projection, run wrappers
**Precondition:** "Name: " followed by an inline `w:sdt` whose content reads "Click or tap here to enter text.", in eight forms: `w:showingPlcHdr` with no value and with `w:val` "1", "true" and "On"; with `w:val` "0", "false" and "OFF"; and with no flag.

**Expected:** "Name:" appears in every form. The prompt is absent in the first four forms, where the placeholder is showing, and present in the other four. The on/off value is read without regard to case.

**Rationale:** Word fills an unfilled control with its placeholder prompt. The prompt is not text the author wrote.

### TEST-SAGE-AD-257: Contents and figure-list paragraphs contribute no text

**Artifact:** `DocxAdapter.project`
**Category:** projection, paragraph styles
**Precondition:** Two entries in Word's table-of-contents styles (style id `TOC1`/`TOC2`, names "toc 1" and "TOC 2", so the second differs from Word's spelling only in case). Each holds a hyperlink to a heading's title followed by its page number. Then a "table of figures" entry (style id `TableofFigures`): a hyperlink "Figure 1 Site layout" followed by "7". Then a "table of authorities" paragraph "Smith v. Jones, 4". They are followed by the Heading 1 "Introduction" and a body paragraph.

**Expected:** The only heading is "Introduction"; "Introduction" appears once in `result.text`; "Scope of work", "Introduction3" and "Site layout" do not appear; the body paragraph and "Smith v. Jones" do.

**Rationale:** A contents entry repeats a heading, and a figure-list entry a caption, that the document already carries, fused to its page number. The style name is matched without regard to case.

### TEST-SAGE-AD-258: Tabs and line breaks inside runs separate the words they divide

**Artifact:** `DocxAdapter.project`
**Category:** projection, run content
**Precondition:**
- A Title paragraph "Plan", line break, "2027".
- A Heading 1 "Annual", line break, "Report".
- A body paragraph built from runs "Name:", tab, "Value", line break, "next", carriage return, "line", positional tab, "end".
- A paragraph "co", non-breaking hyphen, "op", page break, "after".
- A one-cell table reading "first", line break, "second".

**Expected:**
- The title is "Plan 2027" and the only heading is "Annual Report".
- `result.text` contains "Name:\tValue\nnext\nline\tend", identical to python-docx's `paragraph.text` for that paragraph, and "co-opafter".
- The table row reads "| first second |".

**Rationale:** Body text keeps the characters python-docx's run text gives them. The title, headings and table cells are one line, so a tab or line break there reads as a single space.

### TEST-SAGE-AD-259: A placeholder content control inside another wrapper contributes no text

**Artifact:** `DocxAdapter.project`
**Category:** projection, run wrappers
**Precondition:** "Owner: " followed by a `w:ins` holding two inline content controls: the first shows its placeholder "Choose an item.", the second has no flag and reads "Finance". A second paragraph holds a control with no flag whose content is a run "Dept " and a nested control showing its placeholder "Enter a code.".

**Expected:** `result.text` contains "Owner: Finance" and "Dept", and neither "Choose an item." nor "Enter a code.".

**Rationale:** The placeholder rule applies wherever the control sits, not only directly in the paragraph. A control's flag is read from its own properties, so a placeholder nested inside a filled control hides only itself.

### TEST-SAGE-AD-260: Table-of-contents paragraphs in a table cell contribute no text

**Artifact:** `DocxAdapter.project`
**Category:** projection, paragraph styles, tables
**Precondition:** A one-cell table whose cell holds a paragraph "Before", a "toc 9" paragraph (a hyperlink "Introduction" followed by "3"), a "table of figures" paragraph (a hyperlink "Figure 1 Plan" followed by "3"), and a paragraph "After".

**Expected:** The row reads "| Before After |", with no gap where the entries were; neither "Introduction" nor "Figure 1" appears in `result.text`.

**Rationale:** Contents entries are left out wherever they appear, as in TEST-SAGE-AD-257.

### TEST-SAGE-AD-261: Where one line is expected, tabs and breaks read as one space and none at the edges

**Artifact:** `DocxAdapter.project`
**Category:** projection, run content
**Precondition:**
- A one-cell table reading "  first ", tab, "second  third ".
- A Title " Plan", tab, "2027 ".
- A Heading 1 built from a line break, "Annual ", tab, " Report", tab.
- A decimal-numbered Heading 1 "Scope", two line breaks, "of work".
- A body paragraph "left", column break, "right".

**Expected:**
- The title is "Plan 2027".
- The heading texts and paths are "Annual Report" and "1 Scope of work".
- `result.text` contains "leftright" and the row "| first second  third |".

**Rationale:** In the title, headings and cells, a run of tabs and line breaks, with the spaces beside it, reads as one space, and one at either end reads as nothing, so a heading path carries no edge spaces. Other spacing is kept, and the title and a cell are trimmed at their edges. A column break, like a page break, has no text equivalent in python-docx.

### TEST-SAGE-AD-262: Rewriting text as one line is linear

**Artifact:** `docx_adapter._single_line`
**Category:** projection, resource bounds
**Precondition:** "a", 40,000 spaces, "b"; and the same text after "a" and a tab.

**Expected:** The first comes back unchanged and the second as "a a", 40,000 spaces, "b", both within half a second.

**Rationale:** A pattern that scans a run of spaces from every start does quadratic work. A document small enough to pass the package limits can hold a run of spaces long enough to stall the process.

---

## 14. Image Source Adapter

The image adapter (CAS-ADR-061) retains a still image unaltered. It recovers
legible text by OCR as sections headed "Text block N", which ingestion divides
into passages like any other section, and it reports intrinsic properties as a
system-populated `media_properties` record. OCR runs the `tesseract`
binary directly on a raster the adapter writes off `/tmp`, on the shared
single-worker OCR executor. Cases that need the real binary carry the
`requires_tesseract` marker and skip without it. The others stub the capability
probe or the tesseract call, or run a stand-in binary (AD-286), so a runner
without tesseract still exercises every adapter branch and the command line;
only the marked cases show that real tesseract reads the raster it is given. Fixtures
are drawn with Pillow at test time.

### TEST-SAGE-AD-263: A screenshot's text becomes ordered sections

**Artifact:** `ImageAdapter.project` (real tesseract)
**Category:** projection, OCR
**Precondition:** A white 900x300 PNG carrying "Error 4012" in a top block and "Connection refused by host" in a lower block, drawn far enough apart that tesseract reports two blocks.

**Expected:**
- Two headings, in order, with paths "Text block 1" and "Text block 2", and no adapter-supplied passages.
- The first heading's content contains "4012" and the second's contains "refused". Neither contains the other's phrase.
- `content_hash` is the SHA-256 of the file bytes.
- `projection_complete` is True and there are no limitations.

**Rationale:** OCR text is authored evidence with a source location (CAS-ADR-061 §4). Block order follows reading order, so the location is stable.

### TEST-SAGE-AD-264: Block grouping follows tesseract's TSV, not line order alone

**Artifact:** `image_adapter._passages_from_tsv`
**Category:** projection
**Precondition:** A hand-written TSV with block 1 (two lines, three words), block 2 (one word), structural rows of confidence -1 with empty text, a word whose text is only whitespace, and a word-level row with text "ghost" and confidence -1.

**Expected:** Two blocks of one paragraph each. Block 1 reads "alpha beta\ngamma" exactly, and block 2 reads "delta". The empty, whitespace and confidence -1 rows contribute nothing.

**Rationale:** Pins the grouping without the binary, so CI covers it.

### TEST-SAGE-AD-265: An image with no text projects zero passages, completely

**Artifact:** `ImageAdapter.project`, then ingestion
**Category:** coverage
**Precondition:** A plain grey PNG, with the tesseract call stubbed to return a header-only TSV.

**Expected:**
- At the adapter: empty text, no headings, no adapter-supplied passages, `projection_complete` True, no limitations.
- After ingest:
  - projection and keyword indexing are `complete` with zero passages, not `not_applicable`;
  - abstraction evidence is `not_applicable` with exactly the empty-readable-projection limitation.

**Rationale:** CAS-ADR-061 §6: extraction that ran and found nothing is complete, not inapplicable.

### TEST-SAGE-AD-266: OCR unavailable still admits the image and records the limitation

**Artifact:** `ImageAdapter.project`, then ingestion
**Category:** coverage, capability
**Precondition:** The tesseract capability probe reports absent, and a tesseract call would fail the test.

**Expected:**
- `projection_complete` is False and `projection_limitations` is exactly `("ocr_unavailable",)`.
- `media_properties` is still populated with the right width and height.
- Ingest succeeds; projection coverage is `limited` with `adapter_projection_limited` and `ocr_unavailable`.

**Rationale:** An absent capability reduces extraction without refusing ingest, and is a limitation, not not-applicable (CAS-ADR-061 §6, §8).

### TEST-SAGE-AD-267: An image over the pixel budget is retained without OCR or decoding

**Artifact:** `ImageAdapter.project`
**Category:** resource bound
**Precondition:** A 400x300 PNG and a 400x300 JPEG, each carrying EXIF capture facts, with `max_pixels` 10,000. A tesseract call, and any pixel decode, would fail the test.

**Expected:**
- Limitations are exactly `("max_pixels",)`, with `projection_complete` False.
- The media type and width 400 and height 300 are still reported.
- Capture time, location and device are null.

**Rationale:** Exceeding an extraction budget does not refuse ingest (CAS-ADR-061 §8). Dimensions come from the header, so they cost nothing to report. EXIF can sit after the pixel data (a PNG `eXIf` chunk), so reading it could decode the very image the budget refuses.

### TEST-SAGE-AD-268: An OCR timeout is a limitation

**Artifact:** `ImageAdapter.project`
**Category:** resource bound
**Precondition:** The tesseract call stubbed to raise `subprocess.TimeoutExpired`, with `ocr_timeout_seconds` 1.

**Expected:**
- Limitations are exactly `("ocr_timeout",)`, with empty text and properties present.
- The stub received the configured timeout of 1.
- The scratch raster no longer exists afterwards.

**Rationale:** A work bound, not a failure of the source.

### TEST-SAGE-AD-269: A multi-frame image reports the frames it did not read

**Artifact:** `ImageAdapter.project`
**Category:** projection, coverage
**Precondition:** A two-page TIFF whose pages differ in size (30x20, then 50x40), with tesseract stubbed. Separately, a two-frame MPO (a JPEG carrying a second picture).

**Expected:**
- TIFF: the stub received one raster, of the first page's size. Limitations are exactly `("additional_frames_not_extracted",)`, and `projection_complete` is False.
- MPO: no limitations, `projection_complete` True, media type image/jpeg.

**Rationale:** Coverage must say what was not represented (CAS-ADR-059). An MPO's later frames are previews or depth maps of the same picture, not unread content.

### TEST-SAGE-AD-270: EXIF capture facts are reported exactly

**Artifact:** `ImageAdapter.project`
**Category:** intrinsic properties
**Precondition:** A JPEG whose EXIF carries:
- Make "Acme" and Model "Cam 9";
- DateTimeOriginal "2026:03:04 05:06:07" with OffsetTimeOriginal "-05:00";
- a GPS IFD: 40° 26' 46.302" N, 79° 58' 56.000" W, altitude 300 m above sea level.

**Expected:**
- `media_type` is "image/jpeg" and the dimensions match.
- `capture_device` is "Acme Cam 9".
- `capture_time` is 2026-03-04T05:06:07-05:00.
- The latitude is 40.446195 and the longitude -79.982222, each to six places.
- The altitude is 300.0.

**Rationale:** Properties are facts the recording carries about itself (CAS-ADR-061 §5). Signs follow the reference letters.

### TEST-SAGE-AD-271: Absent EXIF facts stay unset rather than guessed

**Artifact:** `ImageAdapter.project`
**Category:** intrinsic properties
**Precondition:** JPEGs with:
- (a) no EXIF;
- (b) DateTimeOriginal without any offset tag, and no GPS;
- (c) a GPS IFD below sea level (AltitudeRef 1) with GPSDateStamp "2026:03:04" and GPSTimeStamp 10:20:30;
- (d) only the file-change DateTime "2026:05:06 07:08:09" with OffsetTime "+02:00";
- (e) 33° 52' S, 151° 12' E with no altitude; the same position without hemisphere reference tags; and the same position with an unreadable (NaN) altitude.

**Expected:**
- (a) `capture_time`, `capture_location` and `capture_device` are null.
- (b) `capture_time` and `capture_location` are null.
- (c) The altitude is negative, and `capture_time` is 2026-03-04T10:20:30Z, taken from the GPS stamp as UTC.
- (d) `capture_time` is null.
- (e) Latitude is negative and longitude positive, altitude null; without references the location is null; with the unreadable altitude the location is kept and only the altitude is null.

**Rationale:** The record never invents an offset or a hemisphere. GPS time is UTC by definition. The file-change time records an edit, not the capture. One unreadable fact does not hide the others.

### TEST-SAGE-AD-272: Retention keeps the embedded location

**Artifact:** ingestion with `ImageAdapter`
**Category:** retention, fidelity
**Precondition:** Ingest the JPEG from AD-270.

**Expected:**
- The retained bytes equal the input bytes.
- `source_content_hash` equals `stored_content_hash`.
- Re-reading the retained file with Pillow still yields the GPS IFD.
- The stored `media_properties` equals the adapter's record.

**Rationale:** SAGE never strips embedded metadata (CAS-ADR-061 §3). Disclosure is the client's decision.

### TEST-SAGE-AD-273: A force re-ingest refreshes the stored properties

**Artifact:** ingestion with `ImageAdapter`
**Category:** intrinsic properties
**Precondition:** Ingest an 80x60 PNG, then clear its stored `media_properties`, as a record written before this adapter described images would have none. Then force re-ingest the same bytes.

**Expected:** The re-ingest reuses the document id, and the stored `media_properties` again reports width 80 and height 60.

**Rationale:** Both ingest branches write the record from the bytes just projected, so a force re-ingest brings an older record up to date.

### TEST-SAGE-AD-274: Every supported encoding registers and is inferred from its extension

**Artifact:** `build_source_adapter_registry`, `IngestionService.infer_source_type`
**Category:** registration
**Precondition:** The process registry. Fixtures in each format: PNG, JPEG, GIF, WebP, TIFF and HEIC, drawn with Pillow and pillow-heif.

**Expected:**
- The registry maps `image` to `ImageAdapter`.
- Each of `.png .jpg .jpeg .gif .webp .heic .heif .tif .tiff` infers `image`.
- Each fixture projects with the right `media_type` and dimensions: image/png, image/jpeg, image/gif, image/webp, image/tiff, and image/heic for the HEIC fixture.

**Rationale:** The adapter is admitted process-wide (CAS-ADR-046). HEIC decoding comes from the registered pillow-heif opener.

### TEST-SAGE-AD-275: Bytes that are not an image are refused as unreadable

**Artifact:** `ImageAdapter.project`
**Category:** error handling
**Precondition:** A file named `broken.png` holding plain text.

**Expected:** `SourceReadError`, and the message names the source path.

**Rationale:** Consistent with the other adapters' unreadable-source refusal.

### TEST-SAGE-AD-276: The OS opener still refuses an image once the adapter is registered

**Artifact:** `openable_source_extensions`
**Category:** registration, host boundary
**Precondition:** The real process registry.

**Expected:** None of the image extensions are in the openable set, and `.pdf` still is.

**Rationale:** Keeps the media exclusion from the OS opener (CAS-ADR-061) with the real adapter registered, not only a fake one.

### TEST-SAGE-AD-277: Image OCR shares the PDF adapter's executor and scratch routing

**Artifact:** `ImageAdapter.project`
**Category:** off-loop projection, scratch paths
**Precondition:** Tesseract stubbed to record the calling thread and the raster path, with the process temp dir under `/tmp`.

**Expected:**
- The call ran on a thread named `sage-ocr…`.
- The raster path was not under `/tmp` or `/private/tmp`.
- The raster was deleted after the call.

**Rationale:** One OCR worker per process bounds memory. Leptonica cannot read a `/tmp`-rooted raster on macOS.

### TEST-SAGE-AD-278: OCR reads the image as displayed

**Artifact:** `ImageAdapter.project`
**Category:** projection, OCR
**Precondition:**
- A 60x40 JPEG with EXIF Orientation 6, tesseract stubbed to record the raster.
- With real tesseract: the AD-263 screenshot stored turned (Orientation 6 and Orientation 3).
- PNGs whose every pixel is transparent black, in RGBA, LA and palette-with-transparency modes.

**Expected:**
- The stubbed raster is 40x60, and `media_properties` reports the same displayed 40x60.
- With real tesseract, both turned screenshots yield sections containing "4012" and "refused".
- The transparent images' rasters are white at the corner.

**Rationale:** A phone photograph is stored sideways with an orientation tag; OCR of the stored pixels reads garbage. Transparency is paper, not the ink stored under it.

### TEST-SAGE-AD-279: Formats outside the admitted set are refused

**Artifact:** `ImageAdapter.project`
**Category:** error handling, host boundary
**Precondition:** BMP, PCX and ICO files named `disguised.png`, each decodable by Pillow, with a tesseract call that would fail the test.

**Expected:** `SourceReadError` naming the source path.

**Rationale:** Pillow identifies any format it has a plugin for, some through external interpreters. Only the formats the adapter declares are decoded.

### TEST-SAGE-AD-280: A failed OCR run is a limitation

**Artifact:** `ImageAdapter.project`, `image_adapter._run_tesseract`
**Category:** error handling, coverage
**Precondition:** Tesseract stubbed to raise `RuntimeError`, then `OSError`. Separately, a `tesseract` on `PATH` that prints a header and exits 3 with "boom" on stderr.

**Expected:**
- Limitations are exactly `("ocr_failed",)`, with empty text, properties present, and the raster removed.
- `_run_tesseract` raises `RuntimeError` naming exit 3 and "boom", rather than returning the partial output.

**Rationale:** A failed extraction is reported, never mistaken for an image with no text.

### TEST-SAGE-AD-281: An image Pillow refuses to open is a pixel limitation

**Artifact:** `ImageAdapter.project`
**Category:** resource bound
**Precondition:** Pillow's own decompression-bomb ceiling lowered below a 40x30 PNG, with `max_pixels` far above it, and a tesseract call that would fail the test.

**Expected:** Limitations are exactly `("max_pixels",)`. The media type is image/png, taken from the extension, and width and height are null.

**Rationale:** Pillow refuses such an image before its header is exposed, so only the declared encoding can be reported.

### TEST-SAGE-AD-282: The declared resolution reaches tesseract

**Artifact:** `ImageAdapter.project`
**Category:** OCR
**Precondition:** 40x30 PNGs declaring no resolution, 144 dpi, 70 dpi and 69 dpi, with tesseract stubbed to record the resolution it was given.

**Expected:** None, 144, 70 and None respectively; None means no resolution is passed.

**Rationale:** A screen capture rarely declares a resolution, and assuming a print one for it shrinks tesseract's view of small text until most of it is lost. Without a declaration tesseract estimates its own. A declared value below 70 is not a plausible print resolution, so it is treated as none.

### TEST-SAGE-AD-283: Result text and section content

**Artifact:** `ImageAdapter.project`
**Category:** projection
**Precondition:** Tesseract stubbed with two blocks: "first line" and "second".

**Expected:**
- The result text is exactly "# Text block 1\n\nfirst line\n\n# Text block 2\n\nsecond".
- Headings are (level 1, "Text block 1", path "Text block 1", content "first line") and (level 1, "Text block 2", path "Text block 2", content "second"), with no adapter-supplied passages.
- The title is the file stem, and `source_modified_at` is the file's modification time in UTC.

**Rationale:** The result text decides abstraction eligibility and is what a reader sees, so its exact form is pinned, not just the sections.

### TEST-SAGE-AD-284: Importing the adapter registers the HEIC decoder

**Artifact:** `sage.source_adapters.image_adapter` import
**Category:** registration
**Precondition:** A HEIC file, and a fresh interpreter that imports only the adapter module.

**Expected:** The fresh interpreter opens the file as HEIF and reports 32x24.

**Rationale:** The decoder must be present wherever the adapter is, not only where a test registered it.

### TEST-SAGE-AD-285: The adapter's budgets are positive integers

**Artifact:** `ImageAdapter.check_config`, `ImageAdapter.effective_config`
**Category:** configuration
**Precondition:** `max_pixels` and `ocr_timeout_seconds` set in turn to 0, -5, "10", 1.5 and True.

**Expected:**
- Each value raises `AdapterConfigError`.
- `effective_config` reports 50,000,000 and 180 by default, and the configured values when set.

**Rationale:** Configuration errors surface when the vault config is read, not part-way through an ingest.

### TEST-SAGE-AD-286: Tesseract's arguments and timeout

**Artifact:** `image_adapter._run_tesseract`
**Category:** OCR, resource bound
**Precondition:** A `tesseract` on `PATH` that records its arguments and prints "level"; then one that sleeps for five seconds.

**Expected:**
- With no resolution the arguments are exactly the raster, "stdout", "-l", "eng", "tsv"; with 144 they add "--dpi", "144" before "tsv". The output is returned.
- With a 0.5-second timeout the sleeping binary raises `subprocess.TimeoutExpired`.

**Rationale:** The stubbed cases replace this function, and CI has no tesseract, so the argument list and the timeout are pinned here against a stand-in binary.

### TEST-SAGE-AD-287: Damaged image data is unreadable, whatever the decoder raises

**Artifact:** `ImageAdapter.project`
**Category:** error handling
**Precondition:**
- A two-page LZW TIFF cut inside its second page, so that page one opens and decodes but counting frames raises `TypeError`; projected with tesseract reported present and then absent.
- A PNG whose decode is made to raise `OSError`, `ValueError`, `SyntaxError`, `KeyError`, `TypeError`, `IndexError`, `RuntimeError`, `EOFError` and `struct.error` in turn.

**Expected:** Each raises `SourceReadError` ("Failed to decode image"), chained to the decoder's exception, in both tesseract states.

**Rationale:** A damaged image is unreadable whichever exception its decoder raises, and whether it is refused must not depend on the host having tesseract. Only the first frame is decoded. Counting frames finds some damage to later frames, but damage confined to a later frame, its pixel data or, in some formats, its header, may go undetected.

### TEST-SAGE-AD-288: Dimensions are reported as displayed

**Artifact:** `ImageAdapter.project`
**Category:** intrinsic properties
**Precondition:** A 60x40 image tagged Orientation 6, saved as JPEG, PNG, WebP, TIFF and HEIC; the same JPEG at Orientation 1; and the JPEG and TIFF again with `max_pixels` 100.

**Expected:**
- Every tagged format reports width 40 and height 60; the Orientation 1 JPEG reports 60 and 40.
- Over the budget, both report 40 and 60 with limitations `("max_pixels",)`.

**Rationale:** Pillow already reports TIFF and HEIF as displayed. Reporting the other formats as stored would give one photograph different dimensions depending on its encoding.

### TEST-SAGE-AD-289: An impossible offset declares none

**Artifact:** `ImageAdapter.project`
**Category:** intrinsic properties
**Precondition:** A JPEG with an original capture time, a GPS time stamp, and in turn the offsets "+25:00", "-24:00", "+05:60", "+5:000", "+01:-5" and "+-1:00". (Non-ASCII digits are pinned at the parser in AD-293, since the image writer cannot store them.) Separately, the same with offset "+14:00".

**Expected:**
- Each impossible offset leaves the GPS time, 2026-03-04 10:20:30 UTC.
- With "+14:00" the capture time is 2026-03-04 05:06:07+14:00, preferred over the GPS stamp.

**Rationale:** An offset no clock can have, or one not written as two ASCII digit pairs, is no offset, so the time falls back to the GPS stamp rather than discarding it or raising.

### TEST-SAGE-AD-290: Guards and boundaries

**Artifact:** `ImageAdapter.project`, `image_adapter._passages_from_tsv`
**Category:** intrinsic properties, projection
**Precondition and expected:**
- A 40x30 PNG with `max_pixels` 1,200 is decoded and read, with no limitations.
- With the device extractor made to raise, the device is null and the location and time are still reported.
- With EXIF made unreadable, the media type and dimensions are still reported and the device is null.
- Devices ("Canon", "Canon EOS R5"), ("Acme\x00", "Cam\x009") and ("Acme", "") read "Canon EOS R5", "Acme Cam9" and "Acme".
- A TSV row with a non-numeric confidence contributes nothing; the next row's word is kept.
- CMYK and 16-bit TIFFs reach tesseract as RGB rasters, with no limitations.

**Rationale:** Each guard keeps one bad fact or row from hiding the rest, and each boundary is pinned at its edge.

### TEST-SAGE-AD-291: The vault configuration schema declares the image parameters

**Artifact:** `docs/fs/sage/vault_config.schema.json`
**Category:** configuration
**Precondition:** The schema's `adapter_defaults` parameter properties.

**Expected:** `max_pixels` and `ocr_timeout_seconds` are integers with minimum 1, each described as for the image adapter.

**Rationale:** The schema is the contract a vault configuration is written against.

### TEST-SAGE-AD-292: A long block is divided and every passage embedded

**Artifact:** ingestion with `ImageAdapter`
**Category:** coverage, retrieval
**Precondition:** Tesseract stubbed with one block of 700 words, longer than the test embedder's input bound.

**Expected:**
- At least two stored passages, all with heading path "Text block 1" and section index 0, together carrying the first, middle and last words.
- Projection, keyword indexing and passage embeddings are all `complete`.

**Rationale:** A block is a section like any other, so it is divided to fit the embedder; otherwise its text would be keyword-matchable but never reachable by semantic search.

### TEST-SAGE-AD-293: Remaining guards

**Artifact:** `ImageAdapter.project`, `image_adapter._run_tesseract`
**Category:** intrinsic properties, OCR, error handling
**Precondition and expected:**
- Over the budget with the header orientation made unreadable, a 60x40 JPEG tagged Orientation 6 reports the stored 60x40, with limitations `("max_pixels",)`.
- With the device extractor returning text containing a NUL, the record keeps image/jpeg, 64 and 48 and leaves capture time, location and device null.
- With the opened image's resolution set in turn to non-numeric text, to `None`, to infinity, and to a value with no first element, tesseract receives no resolution and there are no limitations.
- `_parse_offset` given UTF-8 bytes spelling Arabic-Indic digits, `+٠١:00`, returns `None`; given the bytes `+01:00`, it returns UTC+01:00.
- With no `tesseract` on `PATH`, `_run_tesseract` raises `RuntimeError` naming the cause.

**Rationale:** Each guard degrades one fact or one step without failing the image, and each is pinned so it cannot be removed unnoticed.

## 15. Audio and Video Source Adapters

The audio and video adapters (CAS-ADR-061) retain a recording unaltered and
describe it with a system-populated `media_properties` record: media type,
duration, dimensions as displayed, an overall bit rate, a per-track list of
kind and codec with the track's stream figures, and capture time, location and
device where the recording declares them. They extract no text. Projection,
keyword indexing and passage embeddings are recorded `not_applicable`, and
abstraction is skipped as for any empty readable projection. Text about a
recording, such as a transcript, is a separate document linked by an edge.

Audio stream figures come from tinytag, except in ISO base media (M4A), where
the container reader supplies them. Container structure comes from two
readers in `sage/source_adapters/_media_containers.py`, one for ISO base media
files (MP4, MOV, M4A) and one for EBML (WebM, Matroska). Both readers seek
between boxes or elements, never decode a stream, and stop at a fixed
read budget and nesting depth. Fixtures are assembled byte by byte at test
time. tinytag's parse of the same audio fixtures is independent of the
adapter's own container sniff.

### TEST-SAGE-AD-294: Each audio container projects its stream figures

**Artifact:** `AudioAdapter.project`
**Category:** intrinsic properties
**Precondition:** One generated recording per admitted audio container:
- MP3: MPEG-1 Layer III, 44.1 kHz stereo, 128 kb/s.
- M4A: AAC in an ISO base media file.
- WAV: 16-bit PCM, 8 kHz mono.
- FLAC: 48 kHz, 24-bit, stereo.
- Ogg Vorbis: 44.1 kHz stereo.
- Ogg Opus: 48 kHz.

Each has a known duration.

**Expected:**
- `media_type` is `audio/mpeg`, `audio/mp4`, `audio/wav`, `audio/flac`, `audio/ogg` and `audio/ogg` respectively.
- `duration_seconds` is within 2% of the generated duration.
- `tracks` is one audio track whose codec is `mp3`, `mp4a`, `pcm`, `flac`, `vorbis` and `opus` respectively. An ISO base media track reports its sample entry code, as video tracks do. Its `sample_rate_hz` and `channels` are the generated values. `bit_depth` is 16 for the WAV and 24 for the FLAC.
- Width, height, capture time, location and device are null.
- The projection is empty with no headings and no passages. `projection_complete` is True with no limitations, and `text_bearing` is False.
- `content_hash` is the SHA-256 of the file bytes.

**Also:** an MP3 behind a 2 KB ID3v2 tag is admitted and reports `mp3`, 44100 Hz and 2 channels: the tag is skipped, not refused.

**Rationale:** Duration, encoding and stream figures are the intrinsic properties an audio recording carries (CAS-ADR-061 §5). The codec label comes from the adapter's own container sniff, the figures from tinytag (or, for M4A, from the sample entry and its configuration), so each source is checked against the other's fixture.

### TEST-SAGE-AD-295: An ISO base media video reports dimensions, tracks and rates

**Artifact:** `VideoAdapter.project`
**Category:** intrinsic properties
**Precondition:** An MP4 (brand `isom`) and a MOV (brand `qt  `). Each has:
- a movie timescale of 600, so durations are in movie units;
- a 1920x1080 `avc1` video track with a media timescale of 30000, 300 samples of duration 1001 each;
- an `mp4a` audio track at 48 kHz stereo.

The MOV also carries a QuickTime data handler (`alis`) in each track's media information, as QuickTime writes it.

**Expected:**
- `media_type` is `video/mp4` and `video/quicktime`.
- `duration_seconds` is the movie duration divided by the movie timescale, exactly.
- `width` 1920 and `height` 1080.
- `tracks`, in file order:
  - a video track: codec `avc1`, `frame_rate` 29.97 to two places, no sample rate or channels;
  - an audio track: codec `mp4a`, 48000 Hz, 2 channels.
- `bitrate_bps` is the file size in bits divided by the duration, rounded.

**Rationale:** The track list keeps a video's own audio track visible. The duration must apply the timescale, not report raw units.

### TEST-SAGE-AD-296: Displayed dimensions follow the track matrix

**Artifact:** `VideoAdapter.project`
**Category:** intrinsic properties
**Precondition:** The AD-295 MP4 built with track header matrices for rotations of 0°, 90°, 180° and 270°.

**Expected:** 1920x1080 for 0° and 180°; 1080x1920 for 90° and 270°.

**Rationale:** A phone's portrait recording is stored landscape with a rotation matrix. The record reports dimensions as displayed, as the image adapter does for EXIF orientation.

### TEST-SAGE-AD-297: Capture time is reported only with a known offset

**Artifact:** `VideoAdapter.project`
**Category:** intrinsic properties
**Precondition:** MP4 variants:
- (a) a movie header creation time of 2026-03-04 05:06:07 and no metadata;
- (b) a creation time of zero;
- (c) (a) plus a QuickTime `com.apple.quicktime.creationdate` of `2026-03-04T00:06:07-0500`;
- (d) (a) plus a `creationdate` with no offset, `2026-03-04T00:06:07`;
- (e) a creation time of one day after the 1904 epoch, as some encoders write.

**Expected:**
- (a) `capture_time` is 2026-03-04T05:06:07+00:00, since ISO base media times are UTC.
- (b) unset.
- (c) 2026-03-04T00:06:07-05:00, keeping the declared offset.
- (d) falls back to (a)'s UTC time.
- (e) unset: a header time before 1970 is a placeholder.

**Rationale:** The same rule as for images: a capture time is reported only when the recording fixes its offset. A zero creation time is an encoder's placeholder, not 1904.

### TEST-SAGE-AD-298: Location and device are read from QuickTime metadata

**Artifact:** `VideoAdapter.project`
**Category:** intrinsic properties
**Precondition:** MP4 variants:
- (a) a user-data `©xyz` of `+40.4406-079.9959+250.000/`;
- (b) metadata keys `com.apple.quicktime.location.ISO6709` = `-33.8568+151.2153/`, `com.apple.quicktime.make` = `Apple` and `com.apple.quicktime.model` = `iPhone 15`;
- (c) a `©xyz` of `+95.0000+010.0000/`, out of range;
- (d) a `©xyz` of `garbage`.

**Expected:**
- (a) latitude 40.4406, longitude -79.9959, altitude 250.0.
- (b) latitude -33.8568, longitude 151.2153, no altitude; `capture_device` is `Apple iPhone 15`.
- (c) and (d) leave the location null, and the rest of the record is intact.

**Rationale:** ISO 6709 in decimal degrees is what recording devices write. An unparseable or impossible location is left unset rather than failing the recording.

### TEST-SAGE-AD-299: A WebM or Matroska file reports its segment information and tracks

**Artifact:** `VideoAdapter.project`
**Category:** intrinsic properties
**Precondition:** A WebM (DocType `webm`) and an MKV (DocType `matroska`). Each has:
- a TimecodeScale of 1,000,000 and a Duration of 12345.0;
- a DateUTC of 2026-03-04T05:06:07Z;
- a `V_VP9` video track of 1280x720 with DefaultDuration 33,333,333 ns;
- an `A_OPUS` audio track at 48 kHz stereo.

Also an MKV with a TimecodeScale of 500,000 and a Duration of 24690.0.

**Expected:**
- `media_type` is `video/webm` and `video/x-matroska`.
- `duration_seconds` is 12.345.
- 1280x720.
- `capture_time` is 2026-03-04T05:06:07+00:00.
- `tracks`:
  - video: `V_VP9`, `frame_rate` 30.0 to one place;
  - audio: `A_OPUS`, 48000 Hz, 2 channels.
- The 500,000-scale MKV also reports 12.345 seconds.

**Also:** a track declaring DisplayWidth/DisplayHeight 853x480 over a 720x480 PixelWidth/PixelHeight reports 853x480, the displayed size; a display size in another DisplayUnit (an aspect ratio) keeps 720x480.

**Rationale:** Matroska durations are floats in TimecodeScale units, and DateUTC counts nanoseconds from 2001-01-01 UTC. Both conversions are pinned.

### TEST-SAGE-AD-300: Unknown-size elements do not stop the header read

**Artifact:** `_media_containers.read_ebml`
**Category:** parsing
**Precondition:** A WebM written as a live recorder writes it:
- a Segment of unknown size;
- Info with no Duration;
- Tracks;
- then a Cluster of unknown size holding 1 MiB of block data.

**Expected:**
- The tracks and dimensions are read.
- `duration_seconds` is null.
- The reader stops at the unknown-size Cluster without reading its data.

**Rationale:** Browser-recorded WebM omits the duration and the sizes. Their header facts must still be reported, and the reader must not walk the stream.

### TEST-SAGE-AD-301: Bytes that are not the extension's container are refused

**Artifact:** `AudioAdapter.project`, `VideoAdapter.project`
**Category:** error handling
**Precondition:** Each of these, in turn:
- PNG bytes named `.mp4`;
- plain text named `.mp3`;
- an EBML file named `.mov`;
- an ISO base media file named `.webm`;
- RIFF/AVI bytes named `.wav`;
- an empty file named `.flac`.

**Expected:** `SourceReadError` naming the file. No properties are produced.

**Rationale:** The same rule as for images: a file is admitted only as a recording the adapter can identify. Otherwise any bytes could be retained with a media body form they do not have.

### TEST-SAGE-AD-302: A truncated recording keeps the properties already read

**Artifact:** `VideoAdapter.project`, `AudioAdapter.project`
**Category:** error handling, intrinsic properties
**Precondition:**
- The AD-295 MP4 cut off inside its second track box.
- The AD-299 MKV cut off inside its Tracks element.
- A FLAC whose STREAMINFO block is cut short.
- An MP4 whose `mvhd` box holds 10 bytes, too few for its fields.

**Expected:**
- Each is admitted, not refused.
- The MP4 keeps its duration and first track.
- The MKV keeps its duration and capture time.
- The FLAC keeps `media_type` and the `flac` codec with null figures.
- The short-`mvhd` MP4 keeps `media_type`, with no duration, capture time or tracks.
- No exception escapes.

**Also, each admitted without an exception:**
- A Matroska width and channel count of 2^64-1, and a Duration of 1e-200: width (and so the displayed size, which is reported as a pair), channel count and bit rate left unset; the other figures kept.
- Each plausibility limit (width and height 65536, duration 1e9 s, bit rate 1e12, sample rate 1e8, channels 255, bit depth 64, frame rate 1e4) keeps a figure at the limit and leaves one past it unset.
- A version-1 movie header whose creation time is 2^62 or 3e11 seconds: capture time unset, duration and the following track still reported.
- A Matroska Duration of 1e-300 at TimecodeScale 1: bit rate unset, dimensions kept.
- 70 tracks in an MKV and in an MP4: the first 64 in container order reported, duration kept.
- An MP4 whose QuickTime model holds a NUL: device unset; location and tracks kept.
- A track figure the record refuses drops the figures and keeps kind and codec; a codec longer than 64 characters drops the track.
- An arithmetic fault inside either reader leaves the facts unset rather than escaping.
- A file the process cannot open is refused as unreadable, naming the file.

**Rationale:** A recognized container with damaged metadata is still a retained recording. The facts that were read are reported, and the rest are left unset.

### TEST-SAGE-AD-303: Reading is bounded and never touches the stream

**Artifact:** `_media_containers.read_iso_bmff`, `_media_containers.read_ebml`
**Category:** parsing, resource bounds
**Precondition:**
- An MP4 whose 256 MiB `mdat` precedes its `moov`, as a sparse file.
- An MKV whose Cluster declares 256 MiB.
- An MP4 with boxes nested 100 deep.
- An MP4 whose box declares a size beyond the end of the file.

Every file is read through a counting reader.

**Expected:**
- The first two report their properties with fewer than 1 MiB read.
- The nested file stops at the depth cap.
- The oversized box ends the walk.
- Every read stays within the reader's budget.
- Removing the budget makes the over-budget case read past it.

**Also:**
- A child box declaring a size past its parent ends at the parent's end: a `tkhd` after the parent is not attributed to the child track.
- With the node limit at 50, a moov after 100 padding boxes is never visited.
- A Matroska segment followed by 2000 clusters reads under 4 KB: the walk stops at the first cluster.
- An MP3 of three frames followed by 2 MB of non-frame bytes is read by the figure reader only to its byte bound, and the clipped read reports no duration or bit rate; a well-formed MP3 keeps both.
- An Ogg Vorbis stream larger than the read bound (narrowed to 1 KiB) reports its whole 600 s duration, read from its last page.
- An Opus stream of 3 s with a 312-sample pre-skip, followed by a page of another stream declaring 99 s, reports 3 s and a bit rate of its size over 3 s; an Ogg FLAC stream's duration uses its STREAMINFO rate.
- An Ogg of 400 header-less pages, a WAV and a FLAC each followed by 256 KiB, are read by the figure library within an 8 KiB bound.
- A well-formed MP3 larger than a 16 KiB bound keeps its duration and 128 kb/s bit rate.
- A WAV padded 64 KiB past an 8 KiB bound keeps the duration its chunks declare: only MPEG audio's and Ogg's scanned durations are dropped on a clipped read.
- An Ogg Speex stream's duration uses its header's rate (1 s), over a library figure of 7 s.
- Where the tail gives no position (200 KiB of trailing bytes; a Skeleton first stream), a whole library reading's duration stands, with a bit rate of the file's size over it; an Ogg past the bound (16 KiB) with no tail position reports neither.
- The Ogg duration reader reads its first page and at most 128 KiB of tail from a 1 MiB file.
- A first packet is bounded by its page's segment table; a FLAC packet too short for STREAMINFO, a last page with no position, and a page whose version is not 0 are not used.
- An M4A whose first box is `moov` (no `ftyp`) reports the container's duration.
- An M4A is described without the figure library: duration from the movie header, bit rate as size over duration, track figures from the sample entry and its configuration.
- A decoder configuration wrapped in 1,200 nested `wave` atoms is described without an exception (also as `.mov`); a configuration two `wave` levels down is not read, and the compressed entry's placeholder count is not reported.

**Rationale:** Properties come from headers. A recording of any size is described in bounded time and memory, without decoding the stream.

### TEST-SAGE-AD-304: Both adapters register, and source types infer from extensions

**Artifact:** `build_source_adapter_registry`, `openable_source_extensions`, ingestion's extension inference
**Category:** registry
**Precondition:** The process-wide registry.

**Expected:**
- `SourceType.AUDIO` maps to `AudioAdapter`, with exactly `.mp3 .m4a .wav .flac .ogg .oga .opus`.
- `SourceType.VIDEO` maps to `VideoAdapter`, with exactly `.mp4 .m4v .mov .webm .mkv`.
- Each extension, in either case, infers its source type.
- None of them is in the OS-open allow-list.

**Also:** every extension every registered adapter claims, and each source type, appears in the published format list.

**Rationale:** Registration is process-wide (CAS-ADR-046). Recordings stay out of the host opener, as decided when the media source types were added.

### TEST-SAGE-AD-305: A recording's text dimensions are recorded not applicable

**Artifact:** ingestion with both adapters, then search
**Category:** coverage, retrieval
**Precondition:** One WAV and one MP4 ingested into a vault, each with a title-bearing filename.

**Expected:**
- Projection, keyword indexing and passage embeddings are `not_applicable`, each with exactly the limitation `media_recording` and no counts.
- Abstraction evidence is `not_applicable` with the empty-readable-projection limitation.
- No passages are stored.
- The search advisory predicate, applied to the stored coverage, reports no discovery limit in either mode. Search's served advisory over `not_applicable` coverage is pinned in `test_retrieval.py`.
- After a title edit through the metadata service, the WAV's four dimensions are still `not_applicable` and the predicate still reports no limit: re-deriving the retrieval text does not reopen them.
- **Control:** a text-less image still records `complete` with zero passages (AD-265).

**Also:** the recording's `indexed_at` is set, since nothing is left to index; and an empty Markdown document's `not_applicable` abstraction evidence survives a title edit the same way.

**Rationale:** CAS-ADR-061 §6: a recording has no text dimensions, which is a declared absence, not a limitation. Discovery rests on authored text and edges.

### TEST-SAGE-AD-306: Retention is byte-identical and the record is stored

**Artifact:** ingestion with `VideoAdapter`
**Category:** retention
**Precondition:** The AD-298 (b) MP4, carrying a location.

**Expected:**
- The retained file equals the input bytes.
- `stored_content_hash` equals `source_content_hash`, which is the SHA-256 of the input.
- The stored `media_properties` equals the adapter's record, including its tracks and location.
- A read reports `body_form` `media` and `media_type` `video/mp4`.

**Rationale:** Recordings are retained unaltered, embedded location included (CAS-ADR-061 §3).

### TEST-SAGE-AD-307: Force reingest rewrites the record

**Artifact:** ingestion with `AudioAdapter`
**Category:** retention, intrinsic properties
**Precondition:** A WAV ingested, its stored `media_properties` cleared, then the same bytes ingested again with `force`.

**Expected:** The same document id, with `media_properties` restored, its duration and track included.

**Rationale:** Both ingestion branches write the record, as for images.

### TEST-SAGE-AD-308: The track record refuses values it cannot represent

**Artifact:** `MediaTrack`, `MediaProperties`
**Category:** contract
**Precondition:** Construct records with each of:
- an unknown field;
- a kind other than audio or video;
- a sample rate, channel count or bit depth of zero;
- a frame rate of zero, NaN or infinity;
- a codec containing NUL or longer than 64 characters;
- more than 64 tracks;
- a negative `bitrate_bps`.

**Expected:** Each is refused with a validation error. A record with every field valid is accepted and round-trips through JSON unchanged.

**Rationale:** The record is stored as jsonb and served as a contract, so values it cannot hold or that mean nothing are refused at the model.

### TEST-SAGE-AD-309: Codec labels come from the container, not the extension

**Artifact:** `AudioAdapter.project`
**Category:** intrinsic properties
**Precondition:**
- WAVs with format tags 1 (PCM), 3 (IEEE float), 0xFFFE (extensible, PCM subformat) and 0x0055 (MP3).
- Ogg files whose first packet is Vorbis, Opus, FLAC and Speex.
- An M4A whose sample entry is `alac`.
- An M4A and an MP4 whose AAC sample entry gives the placeholder channel count 2 while their decoder configuration declares mono.

**Expected:**
- WAV codecs: `pcm`, `pcm_float`, `pcm`, `wav_format_0x0055`.
- Ogg codecs: `vorbis`, `opus`, `flac`, `speex`.
- The ALAC M4A's codec is `alac`.
- Both placeholder recordings report 1 channel.

**Also:**
- A mono Apple Lossless track (sample entry placeholder 2, `alac` configuration 1) reports 1 channel, in an M4A and in a MOV.
- A version-2 sound description declaring 48 kHz reports 48000 and 2 channels in an M4A, with or without an `esds`, and an `esds` nested in a QuickTime `wave` atom is read.
- An MPEG-2.5 frame header reports a quarter of the MPEG-1 rate (12 kHz).
- An Apple Lossless entry without a usable configuration reports no rate or channel count (both placeholders); an implausible or truncated configuration rate leaves the rate unset.
- A version-1 description with its AAC or Apple Lossless configuration inside `wave` is read (48 kHz mono; 96 kHz mono 16-bit), with the bit rate as size over duration.
- A version-2 Apple Lossless entry without a configuration reports its own 96 kHz; a version-2 AAC entry's configuration layout (mono) outranks its count.
- An uncompressed (`sowt`) entry reports its channel count and 16-bit sample size.
- QuickTime `in24`, `in32`, `fl32` and `fl64` entries report 24, 32, 32 and 64 bits from their code, though each sample-size field reads 16; `twos`, `raw ` and `NONE` report their sample-size field (16); as `.m4a` and `.mov`.
- A version-0 `apac`, `ac-3`, `ec-3` or `samr` entry reports its rate and no channel count, as `.m4a` and `.mp4`; `ulaw`, `alaw`, `ima4`, `.mp3`, `sowt` and `ipcm` entries report theirs (mono); a QuickTime version-1 `opus` entry reports its count (6).
- Opus in MP4 reports 48 kHz and `dOps`'s channel count (mono, on both adapters); without `dOps`, or with one of another version, no count.
- A rate field holding a 32-bit integer (96000, read as 1 Hz) reports no rate; 1,000 Hz is the lowest entry rate reported.
- A version-2 description cut to 36, 44, 52, 56 or 63 bytes records no figures; at 64 bytes, 96 kHz and 6 channels.
- A version-2 bit depth is read for `lpcm` (24, 32); `in24` reports 24 from its code; `mp4a` none.
- A `dfLa` whose first block is not STREAMINFO declares nothing; an ISO PCM entry without `pcmC` reports no width.
- AAC channel configurations 11 and 12 report 7 and 8 channels, and 0 (a program config element) reports none, by the same rule as `.m4a` and `.mp4`.
- An unconfigured Apple Lossless entry in a `.mov` reports no rate or channel count.
- A FLAC entry reports STREAMINFO's rate (44.1 to 192 kHz), 6 channels and 24 bits from `dfLa`; without it, none of the three.
- ISO PCM (`ipcm`, `fpcm`) reports 96 kHz from `srat` over an entry rate field of 48000, and 24 bits from `pcmC`, in a version-0 and an ISO version-1 `stsd`.
- A 16.16 rate field saturated at 65,535 reports no rate.
- A direct configuration child outranks one inside `wave`; the first `wave` is searched; a malformed child ends the search.
- After an Apple Lossless configuration whose payload is truncated, the container walk continues to a later track.
- A damaged MP3 reports the rate and channels of its first frame header (44100, stereo; and 24 kHz mono for a mono MPEG-2 header) over a later false header's.
- A mono or 96 kHz Apple Lossless track reports the configuration's rate, in an M4A and in a MOV.
- An Ogg whose first stream is Theora reports a video track, and no audio-library duration or bit rate.

**Rationale:** "Encoding" means what the bytes carry. Two files with the same extension can carry different codecs, and an AAC sample entry's channel count is a placeholder that encoders fill with 2. Both QuickTime cases were found by checking real recordings against AVFoundation.

### TEST-SAGE-AD-310: A stream-figure reader failure leaves the figures unset

**Artifact:** `AudioAdapter.project`
**Category:** error handling
**Precondition:** An MP3 whose frames are valid, with tinytag patched to raise.

**Expected:**
- The recording is admitted with `audio/mpeg` and a single `mp3` track: its sample rate and channels come from the first frame header (44100, 2); its bit depth, `duration_seconds` and `bitrate_bps` are null.
- A debug log names the file.

**Rationale:** The library is a dependency, not the identity check. The container sniff decides admission, and a library failure only costs the figures.

## 16. Word, PowerPoint and PDF: Text Read or Reported

An adapter projects a document's authored text or reports that it did not. A
projection that met content it does not read sets `projection_complete` to
False and names each kind in `projection_limitations`; ingestion records the
projection as limited, with an unknown remainder. What an adapter leaves out by
rule is listed in its module and is not reported. The controls matter as much as
the reports: a document in which nothing was left unread stays complete.

### TEST-SAGE-AD-311: Word text is read whatever wraps it

**Artifact:** `DocxAdapter.project`
**Category:** projection, containers
**Precondition:** One marked paragraph between "Before" and "After", held in turn by: a block content control; one inside another; block custom XML; a control around a table, a row, a cell, and a cell's content; and a table inside a cell. A ninth document puts a control showing its placeholder around the middle cell of three.

**Expected:** The marked text stands on its own line, or in its own cell with the row's other cells in place, between "Before" and "After". The placeholder cell reads as an empty cell. No limitation is reported.

**Rationale:** Forms, cover pages and generated bibliographies hold their text in content controls. A dropped cell also shifts the rest of its row.

### TEST-SAGE-AD-312: Prompts and the generated contents stay out; other control content does not

**Artifact:** `DocxAdapter.project`
**Category:** projection, containers
**Precondition:** A block control holding "Contents" and "Intro 1", once showing its placeholder and once whose gallery is "Table of Contents". Separately, a control holding a Heading 1 and a paragraph.

**Expected:** The first two documents project the body alone and are complete. The third has the heading, and the control's paragraph and the one after it are its content.

**Rationale:** Entering controls must not bring in the prompt, or the contents list Word generates with its title.

### TEST-SAGE-AD-313: A text box is read once, after its paragraph

**Artifact:** `DocxAdapter.project`
**Category:** projection, text boxes
**Precondition:** A paragraph anchoring a text box stored as `mc:Choice` and `mc:Fallback` with different words, and one anchoring a text box in the older format alone.

**Expected:** The newer copy's words follow the paragraph and the older copy's do not appear; the older format alone is read. Both documents are complete.

### TEST-SAGE-AD-314: A note follows the first paragraph that cites it

**Artifact:** `DocxAdapter.project`
**Category:** projection, notes
**Precondition:** A footnote cited by two paragraphs, an endnote cited in a table cell, and separator notes in both parts. Separately, a note of two paragraphs, a note holding a table, a note with an empty paragraph, and a note holding only an equation.

**Expected:** Each note is marked `[Note: <text>]`. The footnote is the line after the first citing paragraph and appears once; the endnote is part of its cell. A note of several paragraphs is one line, and an empty one adds none. Those documents are complete; the equation is reported.

**Rationale:** Unmarked, a note would read as the author's running text, or as a paragraph of its own.

### TEST-SAGE-AD-315: Word content that is not read is named

**Artifact:** `DocxAdapter.project`
**Category:** coverage
**Precondition:** One document each with an equation in a paragraph and in a cell, a chart, a diagram, an embedded object, an imported document, a drop-down form field, ruby text, older WordArt, and a comment; a header and a footer each with a chart, a diagram, an embedded object and a drop-down. A control document holds deleted and moved text, a prompt, a picture and an empty WordArt definition; another holds a paragraph in a contents-list style.

**Expected:** Each document is incomplete with exactly the limitation of its kind. The controls are complete.

### TEST-SAGE-AD-316: A header is reported only for words of its own

**Artifact:** `DocxAdapter.project`
**Category:** coverage
**Precondition:** Headers holding own words, own words beside a page number, part of a word of the body, "Page N of M", a page number between dashes, a computed field, words the body has, and nothing. Then headers of several parts, divided by a tab, an alignment tab or a text box's paragraphs: some whose parts all stand in the body, one with a page number as a part, and some with one part of their own. A footer with words of its own.

**Expected:** The first three are reported as `headers_and_footers_not_extracted`; the other single ones are not. A header of several parts is reported only when one part does not stand in the text as the same phrase; a line break does not divide a part. A footer is judged as a header is. A text box is compared from one stored copy, and deleted or moved text is passed over. No header text is projected.

**Rationale:** If page numbers were reported, almost every document would be limited and the word would stop meaning anything.

### TEST-SAGE-AD-317: A damaged notes part is reported

**Artifact:** `DocxAdapter.project`
**Category:** error handling
**Precondition:** A document related to a footnotes part that is not well-formed XML.

**Expected:** The body is projected and `other_text_not_extracted` is reported.

### TEST-SAGE-AD-318: Word limitations reach the document's coverage without failing it

**Artifact:** `IngestionService.ingest`
**Category:** coverage, integration
**Precondition:** A document read in full, and one holding every kind of AD-315 with a header of its own words.

**Expected:** Both end `abstraction_complete`. The first is complete with no limitations. The second is limited with an unknown remainder, and its limitations are `adapter_projection_limited` and every kind.

**Rationale:** The coverage record refuses too many limitations or an overlong one, and a refusal there fails the whole document. An adapter-level test cannot see that.

### TEST-SAGE-AD-319: An earlier document gains its text when asked with a reason

**Artifact:** `IngestionService.recompute_pipeline`, `IngestionService.ingest`
**Category:** versioning, integration
**Precondition:** A Word document stored by the adapter one version back, with less of its text.

**Expected:** A recompute without a reason, and a forced ingest, are refused `processing_allowance_unavailable` with reason `changed`, and the document keeps its text and version. A recompute with a `reprocessing_decision`, or a forced ingest naming a configuration with another effect, gives it the new text, the current version and an abstract.

### TEST-SAGE-AD-320: A Word heading has the number Word shows for it

**Artifact:** `sage/source_adapters/docx_adapter.py` (_NumberingEngine)
**Category:** numbering
**Precondition:** Documents whose headings name a list on the paragraph, on the style, on the style it is based on, or on both; whose level is stated by the paragraph, by a style, or by the definition's tie to a style, with styles based on one tied to another level; one of whose headings is empty; whose list instances share one definition, override its start, or name a list style; and whose levels restart after no other level, show every level in decimal, show two digits, or are bullets.

**Expected:** Each heading's number is the one its list gives in document order. Instances of one definition share its count, and a start override applies at the instance's first use. A list id of 0 on the paragraph removes the number, and that paragraph does not count. A bullet shows nothing. A level the paragraph does not state comes from the nearest style that settles it. An empty heading is not listed and still counts.

**Rationale:** Most templates number headings through their style, so a reader sees "1 Scope" where the projection used to say "Scope". AD-048 to AD-052 hold for lists set on the paragraph and are unchanged.

### TEST-SAGE-AD-321: A numbered paragraph advances its list wherever it stands

**Artifact:** `sage/source_adapters/docx_adapter.py` (_NumberingEngine, DocxAdapter.project)
**Category:** numbering, containers
**Precondition:** Two headings of one list with a numbered paragraph of the same list in a table cell and another in a content control between them. Separately, three headings, with such a paragraph in a text box after the first and one in a note after the second.

**Expected:** The headings are numbered 1 and 4, and 1, 3 and 5. The paragraphs between show no number of their own.

### TEST-SAGE-AD-322: A PowerPoint shape stored in two copies is read once, in place

**Artifact:** `PptxAdapter.project`
**Category:** projection, compatibility wrappers
**Precondition:** A shape moved into `mc:AlternateContent`, an equation added to the newer copy and other words in the older one: a text box between two others, the slide's title, a member of a group, and the speaker notes. A fifth wrapper holds the older copy alone.

**Expected:** The newer copy's words are read where the shape stands, as title, body or notes, and the older copy's do not appear. Each deck reports the equation. The fifth reads the older copy and is complete.

**Rationale:** PowerPoint wraps a whole text box when it holds an equation. The library skips the wrapper, so the ordinary words were lost with the equation. The wrappers are built by hand in the shape PowerPoint uses.

### TEST-SAGE-AD-323: A chart gives its title and alt text

**Artifact:** `PptxAdapter.project`
**Category:** projection, charts
**Precondition:** Charts with a title, with alt text, with both, with both the same, and with neither; one whose title refers to a cell; one in the newer chart format; and three whose part is missing, external or damaged.

**Expected:** The title and the alt text are read, the title first, and the same words once. The cell's title reads as its stored value. A part that cannot be read gives no title and does not fail the deck. Every chart is reported as `chart_data_not_extracted`.

### TEST-SAGE-AD-324: PowerPoint content that is not read is named

**Artifact:** `PptxAdapter.project`
**Category:** coverage
**Precondition:** One deck each with a diagram, an embedded object, a comment, a chart and an equation; a two-slide deck with `max_slides` of 1; and a control deck of a text box, a table and notes.

**Expected:** Each deck is incomplete with exactly the limitation of its kind; the second with `max_slides`. The control is complete.

### TEST-SAGE-AD-325: PowerPoint limitations reach the deck's coverage without failing it

**Artifact:** `IngestionService.ingest`
**Category:** coverage, integration
**Precondition:** A deck holding every kind of AD-324 and a second slide past `max_slides`, and a deck read in full.

**Expected:** Both end `abstraction_complete`. The first is limited, with an unknown remainder and every kind among its limitations. The second is complete with none. A deck stored at the adapter's earlier version is recomputed only with a reason.

### TEST-SAGE-AD-326: A PDF page that gave no text is named

**Artifact:** `PdfAdapter.project`, `_holds_unread_content`
**Category:** coverage, pages
**Precondition:** PDFs of typed pages mixed with a scan, with curves, with a blank page and with a page of rules and a background; a page whose reading raises; one whose content stream does not decode; a scan whose recognition runs out of time; a scan with a blank page that is recognized; and a file longer than `max_pages`.

**Expected:** `pages_without_text` names the scanned, curved, failed and damaged pages by number, with neighbours as a range. Blank and ruled pages are not named, and neither are pages that recognition read. A file past the limit reports `max_pages`.

**Rationale:** Recognition runs only when no page has text, so a scanned page among typed ones was lost without a word, and a page that failed to read became an empty one.

### TEST-SAGE-AD-327: Form values and annotations of a PDF are reported

**Artifact:** `_has_form_values`, `_has_annotation_text`
**Category:** coverage, forms
**Precondition:** One field each: text, choice and tick box, filled and not, and a signature. One annotation each: a note, typed text, a highlight without text, a link, a note on a page past `max_pages`, and a note after a damaged annotation.

**Expected:** `form_values_not_extracted` for the filled fields and `annotations_not_extracted` for the notes on pages that are read and the typed text. The rest report neither.

### TEST-SAGE-AD-328: The list of unread pages fits its entry

**Artifact:** `_page_ranges`
**Category:** boundary
**Precondition:** 50 to 5,000 separate pages, starting from page numbers of one to five digits.

**Expected:** The whole entry is at most 512 characters, and the pages shown and the number said to be left out add up to the pages given.

**Rationale:** The coverage record refuses a longer entry, and the refusal would fail the document.

### TEST-SAGE-AD-329: PDF limitations reach the document's coverage without failing it

**Artifact:** `IngestionService.ingest`
**Category:** coverage, integration
**Precondition:** A PDF of 1,002 pages read up to page 1,001, in which every second page holds curves and the first a filled field and a note; and a PDF with one blank page.

**Expected:** Both end `abstraction_complete`. The first names all four limitations, the pages last. The second is complete with none. A PDF stored at the adapter's earlier version is recomputed only with a reason.

### TEST-SAGE-AD-330: Outline entries on one page have their own text

**Artifact:** `_distance_from_top`, `_entry_lines`, `_outline_sections`
**Category:** headings, geometry
**Precondition:** A page of four headings and an entry for each, whose destinations lie at the top of the heading, on its baseline, against the line above it, or give a height or an area alone; and the same page cropped, with its origin moved, turned by 90, 180 and 270 degrees, both turned and moved, and with the corners of its box in the other order.

**Expected:** Each entry's content is its own heading and the lines under it.

**Rationale:** The adapter kept only an entry's page, so of the entries that start on one page the last had the whole page and the others had nothing.

### TEST-SAGE-AD-331: Each line belongs to one outline entry

**Artifact:** `_outline_sections`
**Category:** headings, boundary
**Precondition:** Entries out of order; one that names no place, with and without an entry before it on the page; one with null places; two at one place; all at the page's corner; text above the first entry; an entry that ends partway down the next page; every entry past the page limit; and a page of two columns.

**Expected:** The headings' contents and the preamble hold every character of the text once. An entry that names no place starts at the top of its page, or has no text when an entry before it is on that page. Of two at one place the last has the text. Columns are divided straight across, as the page's lines are.

### TEST-SAGE-AD-332: Outline places need no more than the text

**Artifact:** `_entry_lines`, `PdfAdapter.project`
**Category:** headings, failure path
**Precondition:** A page whose text can be read and whose line positions cannot, or do not match the text, holding a NUL and an undecoded character; a page with a line that is only a NUL; a scan of two pages with an entry for each; a scanned page with two entries at places on it; and a typed and a blank page with an entry for each, whose line positions cannot be read.

**Expected:** The page keeps its text, without the NUL and with the character decoded, and its first entry has it. It is not reported as unread. The line of a NUL moves no place. The scans' entries have the text recognition gave for their pages and places. The blank page is not reported either, and its entry has no text.

### TEST-SAGE-AD-333: A symbol is read as the character it shows

**Artifact:** `_symbol_character`, `DocxAdapter.project`
**Category:** text extraction
**Precondition:** A paragraph and a table cell with a symbol between two runs: from Symbol, with its code as it is and moved to the private use area; from Wingdings; from a font known to show letters, with the code of one; and from another font, with a code past those of letters. The two tables of characters, whole.

**Expected:** The character the font shows stands in the text at that place. The projection is complete, with no limitation. The Symbol table agrees with another library's for every code, and each Wingdings mark has the Unicode name listed for it.

**Rationale:** The symbol was dropped and the document reported complete, so a dose in micrograms read as one in grams.

### TEST-SAGE-AD-334: A symbol with no known character is reported

**Artifact:** `_symbol_character`, `_unread`
**Category:** coverage
**Precondition:** A symbol from a picture font that is not mapped, whose code is that of a letter or in the private use area; the code of a letter in a font not known to show one, and with no font named; a code its font does not use; a control, a surrogate, an unassigned code, one past the last character, one that is not hexadecimal, and none; and a symbol in a tracked deletion.

**Expected:** The text around the symbol is kept and `symbols_not_extracted` is reported, alone. The deleted symbol is not reported.

### TEST-SAGE-AD-335: A header is compared with its symbols

**Artifact:** `_own_parts`, `_DocumentReader.limitations`
**Category:** coverage
**Precondition:** A header that holds a symbol, over a body that repeats the header's words with the symbol, or without it; and a header whose symbol has no known character.

**Expected:** The first is not reported. The second is reported as `headers_and_footers_not_extracted`, the third as `symbols_not_extracted`.

### TEST-SAGE-AD-336: Recognition on mixed PDF pages

**Artifact:** `PdfAdapter.project`
**Category:** coverage
**Precondition:** Native text, scanned pages, curves and blanks, with and without outline positions, signatures, tagging and a page limit.

**Expected:** Recognition requests every unread page within the limit. Native text stays intact. Recovered text appears once in page order and in its section. Coverage names only pages still unread. Recognition failure preserves native text, logs a warning and adds `text_recognition_failed`.
