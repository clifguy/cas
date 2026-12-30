"""Enumerations derived from the SAGE Core API OpenAPI specification.

`LifecycleStatus` and `LifecycleAction` are intentionally absent from this
module: vaults define domain-specific extensions to the base sets
(e.g., `filed` in Example Portfolio), so both surfaces are typed as `str` and
validated against vault config at the API boundary rather than at the
Python type system.
"""

from enum import StrEnum


class SourceType(StrEnum):
    """Source artifact format.

    Determines which source adapter processes the file during ingestion.
    """

    MARKDOWN = "markdown"
    DOCX = "docx"
    PDF = "pdf"
    EMAIL = "email"
    ONENOTE = "onenote"
    TEAMS_CHAT = "teams_chat"
    XLSX = "xlsx"
    PPTX = "pptx"
    STRUCTURED_DATA = "structured_data"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"


# Source types whose authoritative file is a binary container (a zipped OPC
# package, a PDF stream) rather than scannable text. A caller that receives
# the raw bytes of one of these and scans them for text tokens gets a
# confident false negative, because the readable content lives in the
# extracted-text projection, not the container bytes. The read path uses
# this partition to declare a body's form and to refuse handing back raw
# container bytes (CAS-ADR-039). A ``SourceType`` in neither this set nor
# ``MEDIA_SOURCE_TYPES`` is treated as text-form for body-form purposes.
BINARY_CONTAINER_SOURCE_TYPES: frozenset[SourceType] = frozenset(
    {
        SourceType.DOCX,
        SourceType.PDF,
        SourceType.XLSX,
        SourceType.PPTX,
    }
)

# Source types whose authoritative file is a media recording. Unlike a
# container, a recording's bytes are its content: no projection carries what
# it holds. The read path declares such a body as media, with its media type,
# and delivers it rather than refusing it (CAS-ADR-039, CAS-ADR-061).
MEDIA_SOURCE_TYPES: frozenset[SourceType] = frozenset(
    {
        SourceType.IMAGE,
        SourceType.AUDIO,
        SourceType.VIDEO,
    }
)


class EdgeType(StrEnum):
    """Names for relationships with built-in policies or special engine behavior.

    A vault can define other names (CAS-ADR-063). Each stored edge carries
    the policy governing chain-scoped resolution (CAS-ADR-017).

    `instantiated_from` models live-tracking derivation (e.g., a checklist
    instantiated from a template that should propagate template updates).
    `retracts` is a meta-edge pointing at an earlier edge instance that the
    retracting chain now disclaims. The retracting edge requires the
    `edge_id` of the edge it disclaims; that id is discoverable via
    ``search(target="edges", filters={"source_id": ..., "edge_type": ...})``.
    `merged_from` is a meta-edge recording that a successor chain
    absorbs predecessor chains, tombstoning their downstream edges.
    """

    SUPERSEDES = "supersedes"
    DERIVED_FROM = "derived_from"
    INSTANTIATED_FROM = "instantiated_from"
    COVERS = "covers"
    REFERENCES = "references"
    BUNDLES_WITH = "bundles_with"
    AUTHORITATIVE_FOR = "authoritative_for"
    DEPENDS_ON = "depends_on"
    SYNC_TARGET = "sync_target"
    RETRACTS = "retracts"
    MERGED_FROM = "merged_from"


class RationaleKind(StrEnum):
    """Typed discriminator for the provenance of an edge's `rationale` text.

    Promoted from the rationale-text prefix convention introduced in
    CAS-ADR-019 (auto edge inference may delete only its own edges) to a
    typed, indexed column on the edges table so chain-repair and
    future inference rules filter via SQL rather than Python `startswith()`.

    `manual` is the default for edges with no recognized rationale prefix
    (hand-curated via create_edge, legacy edges without a prefix, edges
    written before this column was added). The column is NOT NULL with
    DEFAULT 'manual' in storage.
    """

    VERSION_CHAIN = "version_chain"
    REFERENCES_MENTION = "references_mention"
    FILENAME_CODE_MATCH = "filename_code_match"
    MANUAL = "manual"


class ResolutionPolicy(StrEnum):
    """How the chain-scoped edge resolver treats an edge type during traversal (CAS-ADR-017).

    `none`: the edge is a lineage fact, not a propagating relationship: it is
    found only from the documents it names and is not inherited along a
    version chain. The meta-edges (supersedes, retracts, merged_from) have
    this policy, and a vault may declare an auxiliary type with it.

    `transitive_source`: the edge's source anchor must lie in the queried
    document's supersedes lineage; target endpoint is frozen at derivation
    (no target anchor; `target_valid_from_version` is null) (e.g.,
    `derived_from`).

    `transitive_target`: mirror of `transitive_source`. The edge's target
    anchor must lie in the queried document's supersedes lineage; source
    endpoint is frozen at derivation (no source anchor;
    `source_valid_from_version` is null).

    `transitive_both`: both source and target anchors must lie in their
    respective chains' lineages relative to the query document (e.g.,
    `covers`, `references`, `bundles_with`, `depends_on`,
    `instantiated_from`).

    `TBD`: policy not yet frozen. Any attempt to create or migrate an edge
    with a TBD policy raises a write-time error.
    """

    NONE = "none"
    TRANSITIVE_SOURCE = "transitive_source"
    TRANSITIVE_TARGET = "transitive_target"
    TRANSITIVE_BOTH = "transitive_both"
    TBD = "TBD"


class PipelineStatus(StrEnum):
    """Tracks progress of the three-stage ingestion pipeline.

    `abstraction_skipped` records skipped abstraction, including disabled
    generation or no admitted input. An enabled provider's runtime failure
    is reported as `failed`, not successful skipping. Publication-quality
    unavailability is separate from execution failure and does not imply
    that source or persistence work succeeded.

    `abstraction_interrupted` records abstraction work that was dropped
    before publication: its queue was stopped or an artifact rewrite
    superseded its attempt. It is not a success -- `pipeline_error` carries
    the cause. Unlike the other non-success terminal status it says nothing
    about the document or the provider, so the work is taken up again where
    `failed` is left alone: at once by the server that was running it when an
    edit superseded it, and otherwise by startup recovery.
    """

    PROJECTION_COMPLETE = "projection_complete"
    INDEXING_IN_PROGRESS = "indexing_in_progress"
    INDEXING_COMPLETE = "indexing_complete"
    ABSTRACTION_IN_PROGRESS = "abstraction_in_progress"
    ABSTRACTION_COMPLETE = "abstraction_complete"
    ABSTRACTION_SKIPPED = "abstraction_skipped"
    ABSTRACTION_INTERRUPTED = "abstraction_interrupted"
    FAILED = "failed"


class RetrievalMode(StrEnum):
    """Retrieval mode.

    Semantic returns ranked approximate results via vector + optional BM25
    fusion. Keyword returns BM25-only results, with terms conjunctive: a
    document matches only if it carries every term, though not necessarily
    together in one passage; a quoted phrase is the exception and must be
    satisfied within a single passage. Catalog returns all documents
    matching filter predicates via direct SQL query (no vector search, no
    chunk content, supports pagination via offset). Deterministic returns
    exact content by address.
    """

    SEMANTIC = "semantic"
    KEYWORD = "keyword"
    DETERMINISTIC = "deterministic"
    CATALOG = "catalog"


class RetrievalScope(StrEnum):
    """Controls which documents are eligible for retrieval, independent of mode."""

    ALL = "all"
    AUTHORITATIVE = "authoritative"
    SPECIFIC = "specific"
    FILTERED = "filtered"


class RetrievalTarget(StrEnum):
    """Discriminates what ``search`` enumerates: documents, edges, or facets.

    `documents` (default) preserves the historical surface: results are
    ``DiscoverHit`` rows backed by ``DocumentSummary``. `edges` switches
    the dispatch to first-class edge enumeration: results are ``EdgeHit``
    rows carrying ``edge_id``, endpoints, edge_type, anchor versions,
    rationale, and retraction state. `facets` switches to vocabulary
    aggregation: results are ``FacetHit`` rows carrying the requested
    facet fields' top distinct values with counts (every facet field
    when none are selected), each row capped to a per-field value limit
    and carrying the field's true distinct-value total, so the number of
    values returned stays bounded at any corpus size and tagging
    density; a response whose serialized bytes nonetheless exceed the
    MCP inline ceiling carries a facets budget hint naming a smaller
    facet_value_limit. `edges` and `facets` are only valid in
    combination with ``mode="catalog"``; other modes are rejected at
    request validation.
    """

    DOCUMENTS = "documents"
    EDGES = "edges"
    FACETS = "facets"


class FacetField(StrEnum):
    """The document metadata fields exposed for facet aggregation.

    The closed vocabulary of the ``facet_fields`` request parameter:
    ``search`` with ``target="facets"`` aggregates any subset of these,
    defaulting to the first five. The write-provenance fields are opt-in,
    so a request that names no fields gets the same rows it always has;
    an agent field aggregates by the agent's name (CAS-ADR-056).
    """

    DOC_TYPE = "doc_type"
    LIFECYCLE_STATUS = "lifecycle_status"
    SOURCE_TYPE = "source_type"
    PIPELINE_STATUS = "pipeline_status"
    TAGS = "tags"
    CREATED_BY = "created_by"
    LAST_MODIFIED_BY = "last_modified_by"
    CREATED_CLIENT = "created_client"
    LAST_MODIFIED_CLIENT = "last_modified_client"
    CREATED_AGENT = "created_agent"
    LAST_MODIFIED_AGENT = "last_modified_agent"


class DryRunValidator(StrEnum):
    """A check an ingest dry run completed before answering with an upload
    recipe. Each names a validator that reads no source bytes; a dry run
    whose source must first be uploaded reports which of them it ran, and
    the rest wait for the bytes."""

    REQUEST_SHAPE = "request_shape"
    SOURCE_TYPE = "source_type"
    ADAPTER = "adapter"
    EXPECTED_HEAD_VERSION = "expected_head_version"
    PREDECESSOR = "predecessor"
    DOC_TYPE = "doc_type"
    LANDING_STATE = "landing_state"
    ADAPTER_CONFIG = "adapter_config"
    TIER3_METADATA = "tier3_metadata"
    FORCE_PIN = "force_pin"


class ResponseMode(StrEnum):
    """Payload depth for ``search`` results.

    `light` returns identity columns only and omits rationale, retraction
    envelope, and other large fields. `full` returns the complete envelope.
    When unset, ``search`` applies a default-threshold rule
    (>5 results → light, otherwise full) so single-item calls keep their
    contextual richness while bulk enumerations stay inside the MCP inline
    budget. Canonical name across SAGE surfaces.
    """

    LIGHT = "light"
    FULL = "full"


# Shared threshold for the response_mode default-resolution rule. When a
# caller does not pass response_mode on a ``ResponseMode``-aware surface,
# result/batch size > this value defaults to LIGHT (so bulk enumerations
# stay inside the MCP inline-output budget); at or below it, default is
# FULL (so single-item-style calls keep their contextual richness).
#
# Originally tied to the edge-enumeration default; the same rule now
# extends to the bulk mutation tools (``bulk_update_metadata``
# and ``bulk_update_lifecycle``). The 5-item figure comes from
# field-use report (a 28-item bulk_update_metadata batch overflowed the
# MCP inline budget by returning a full ``semantic_abstract`` per item).
#
# The scope of this default is per-surface (see "Scope of the
# threshold-default stance" design note for why the rule is NOT applied
# to ``search`` document-target results).
LIGHT_DEFAULT_THRESHOLD = 5


class CatalogSortBy(StrEnum):
    """Sort key for catalog mode results. Ignored by other retrieval modes."""

    TITLE = "title"
    DOC_TYPE = "doc_type"
    DOCUMENT_DATE = "document_date"
    LIFECYCLE_STATUS = "lifecycle_status"


class SortOrder(StrEnum):
    """Sort direction for catalog mode results. Ignored by other modes."""

    ASC = "asc"
    DESC = "desc"


class TraversalDirection(StrEnum):
    """Edge traversal direction relative to the starting document."""

    OUTBOUND = "outbound"
    INBOUND = "inbound"
    BOTH = "both"


class ReabstractOutcome(StrEnum):
    """Per-document outcome categories in a ReabstractReport.

    `dispatch_failed`, `still_skipped`, `timeout` and `interrupted` count toward a
    report's `failed_count` -- the field counts documents that did not
    reach `abstraction_complete` -- but none of them is an
    `llm_failure`. A still-skipped document declined abstraction rather
    than attempting it; a timed-out one was abandoned by the waiter
    while the generation it was waiting on may still be running; an
    interrupted one had its work stopped or superseded before publication.
    Neither interruption cause establishes a provider failure. Folding any of
    them into `llm_failure` would attribute a provider failure the status
    does not establish. A dispatch failure records the exception from the dispatch
    call separately; it makes no claim about provider execution.

    `no_readable_text`, like `skipped_pdf`, is not a failure and is never
    dispatched: the document's recorded coverage says its projection holds no
    readable text, so there is nothing to abstract and every sweep reports it
    the same way. It counts toward `no_readable_text_count`.
    """

    SUCCESS = "success"
    SKIPPED_PDF = "skipped_pdf"
    LLM_FAILURE = "llm_failure"
    STILL_SKIPPED = "still_skipped"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    DISPATCH_FAILED = "dispatch_failed"
    NO_READABLE_TEXT = "no_readable_text"


class VaultUnavailableReason(StrEnum):
    """Why a vault that exists is not being served.

    The first four are settled at startup, when the vault is skipped; the last
    two are found by the listing, on a vault that did load. The failure's own
    text stays in the server log.
    """

    CONFIGURATION_MISSING = "configuration_missing"
    CONFIGURATION_INVALID = "configuration_invalid"
    STORAGE_OUTDATED = "storage_outdated"
    LOAD_FAILED = "load_failed"
    STORAGE_ABSENT = "storage_absent"
    STORAGE_ERROR = "storage_error"


class StalenessBasis(StrEnum):
    """Per-edge drift classification in a DriftReport.

    Used to discriminate why a `sync_target` / `derived_from` edge appears
    in the drift report. `content_drift` is the load-bearing "stale, act
    now" signal. `chain_advanced_no_content_change` and `recorded_null`
    are informational. `chain_nonlinear` is a data-quality flag, not a
    drift signal.
    """

    CONTENT_DRIFT = "content_drift"
    CHAIN_ADVANCED_NO_CONTENT_CHANGE = "chain_advanced_no_content_change"
    RECORDED_NULL = "recorded_null"
    CHAIN_NONLINEAR = "chain_nonlinear"


# Terminal pipeline statuses: pipeline has finished processing.
TERMINAL_PIPELINE_STATUSES: frozenset[PipelineStatus] = frozenset(
    {
        PipelineStatus.ABSTRACTION_COMPLETE,
        PipelineStatus.ABSTRACTION_SKIPPED,
        PipelineStatus.ABSTRACTION_INTERRUPTED,
        PipelineStatus.FAILED,
    }
)

# The passages are stored and the abstract that reads them is pending or running.
ABSTRACTION_UNDERWAY_STATUSES: frozenset[PipelineStatus] = frozenset(
    {PipelineStatus.INDEXING_COMPLETE, PipelineStatus.ABSTRACTION_IN_PROGRESS}
)

# The same set as raw ``pipeline_status`` strings. Every consumer that
# compares against a stored status wants these rather than the enum members,
# and each one deriving its own frozenset is how a restated subset drifts:
# a comparison that silently omits a terminal status leaves a poller waiting
# on a document that has already finished.
TERMINAL_PIPELINE_STATUS_VALUES: frozenset[str] = frozenset(
    s.value for s in TERMINAL_PIPELINE_STATUSES
)

# Terminal pipeline statuses that represent success: the pipeline finished
# without an error. ``pipeline_error`` records the most recent failure, so a
# document that reaches one of these carries no failure and the field must be
# cleared as part of the transition.
SUCCESSFUL_TERMINAL_PIPELINE_STATUSES: frozenset[PipelineStatus] = frozenset(
    {
        PipelineStatus.ABSTRACTION_COMPLETE,
        PipelineStatus.ABSTRACTION_SKIPPED,
    }
)
