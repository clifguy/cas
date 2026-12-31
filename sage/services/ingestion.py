"""Three-stage ingestion pipeline (BH-018 through BH-026, BH-068).

Stage 1 (projection): Reads source file, produces structured text.
Stage 2 (indexing): Chunks, embeds, stores in content store.
Stage 3 (abstraction): Generates semantic abstract via LLM.

A single-document ingest returns once Stage 1 and the document's record are
stored, and the vault's abstraction worker runs Stages 2-3 afterwards, one
document at a time (BH-130). Bulk ingest waits for each document's Stages 2-3
before it starts the next, keeping peak memory bounded to one document
(BH-026, BH-068).
"""

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import hmac
import json
import logging
import re
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from zoneinfo import ZoneInfo

import jsonschema

from sage.adapters.abstraction_utils import (
    collapse_unattested_acronym_glosses,
    compute_max_tokens,
    find_fabricated_cardinals,
    find_structure_echo,
    find_type_restating_opener,
    find_unattested_acronym_glosses,
    strip_type_restating_opener,
    trim_to_sentence_boundary,
)
from sage.adapters.interfaces import (
    HEADING_PATH_SEPARATOR,
    AbstractionProvider,
    BoundedEvidenceText,
    Chunk,
    ContentAlreadyHeld,
    ContentStore,
    DocumentSurface,
    EdgeEndpointMissing,
    EmbeddingProvider,
    EmbeddingScopeChangedError,
    GraphStore,
    NonRetryableAbstractionError,
    SourcePathHeld,
    SourcePathResolver,
    SourceRemovalPending,
    SourceReservation,
    source_path_key,
)
from sage.api.errors import (
    AdapterConfigInvalidError,
    AdapterNotFoundError,
    DocumentNotFoundError,
    DuplicateContentError,
    ExpectedHeadVersionRequiresPredecessorError,
    ForceReingestPathMismatchError,
    ForceReingestPinMismatchError,
    ForceReingestRetainedCopyError,
    ForceReingestSourceTypeMismatchError,
    IdenticalContentSupersedeError,
    InvalidDocTypeError,
    InvalidLifecycleTransitionError,
    InvalidParameterError,
    LifecycleStateNotApplicableError,
    NoProjectionError,
    PipelineWorkInFlightError,
    ProcessingAllowanceUnavailableError,
    ReabstractDocumentAlreadyInFlightError,
    ReabstractRequiresRecomputeError,
    RecomputePipelineAlreadyInFlightError,
    RelocationProvenanceMismatchError,
    RelocationSourceUndeliveredError,
    ReservedTransitionError,
    SAGEError,
    SourceDigestMismatchError,
    SourceFileNotFoundError,
    SourcePathSharedError,
    SourceTypeUnresolvedError,
    SourceUnreadableError,
    StaleChainHeadError,
    SupersedesEdgeExistsError,
    SupersedeTargetNotActiveError,
    Tier3SchemaViolationError,
    Tier3UniqueConstraintViolation,
    VaultMigrationInFlightError,
    VaultSourcePathRefusedError,
    VaultSourceStoreUnavailableError,
)
from sage.config import (
    INGESTION_PSEUDO_STATE,
    RELOCATED_STATE,
    RELOCATION_ACTION,
    VaultConfig,
    build_transition_table,
    document_scope,
)
from sage.instrumentation.performance import (
    clear_trace,
    current_trace,
    observe_operation,
    offload,
    span,
)
from sage.metadata_schema_references import describe_inapplicable
from sage.models.abstraction_evidence import reserve_generation
from sage.models.coverage import (
    EMPTY_READABLE_PROJECTION,
    MEDIA_RECORDING,
    TEXT_RECOGNITION_FAILED,
    CoverageDimension,
    ProcessingCoverage,
    ProcessingIdentity,
    canonical_configuration_hash,
    has_empty_readable_projection,
)
from sage.models.discovery import EvidencePackage, SelectionConfig
from sage.models.enums import (
    SUCCESSFUL_TERMINAL_PIPELINE_STATUSES,
    TERMINAL_PIPELINE_STATUS_VALUES,
    DryRunValidator,
    PipelineStatus,
    SourceType,
)
from sage.models.schemas import (
    INGEST_METADATA_SPELLINGS,
    Document,
    IngestPreview,
    IngestRequest,
    ParseFilenameResponse,
    SetLifecycleRequest,
    UploadRecipe,
    canonicalize_sha256,
    jsonb_storable_value,
)
from sage.request_identity import (
    IDENTITY_VARS,
    asserted_agent,
    attributed_writer,
    modifier_fields,
    provenance_fields,
    writer_name,
)
from sage.services import retained_copy as copies
from sage.services._dry_run import doc_type_requirements
from sage.services._tier3_uniqueness import (
    active_unique_fields,
    require_active_unique_keys,
    set_fields,
)
from sage.services.bounded_abstraction import (
    AbstractAllowanceUnavailable,
    AbstractionAllowanceExhausted,
    AbstractionRequest,
    abstraction_request,
)
from sage.services.caller_paths import caller_basename
from sage.services.cancellation import cancelled_once
from sage.services.deprecations import coverage_warnings, warnings_for
from sage.services.discovery_inspection import InspectionAttempt, publish_inspection
from sage.services.discovery_selection import select_discovery, selection_identity
from sage.services.document_surface import (
    compose_document_surface,
    embedding_text,
    index_follows_a_cancelled_change,
    settle_search_index,
)
from sage.services.filename_parser import FilenameParser, ParsedMetadata
from sage.services.graph_ops import supersedes_heads
from sage.services.identifier_mention_inference import infer_identifier_mentions_for_document
from sage.services.identity import generate_document_id
from sage.services.lifecycle import refuse_supersession_cycle, validate_relocation_landing
from sage.services.passage_division import divide_projection, redivide_stored
from sage.services.passage_split import (
    embedding_input,
    join_passages,
)
from sage.services.passage_structure import indexed_structure
from sage.services.selective_embedding import (
    TITLE_NOT_EMBEDDED,
    PassageSelection,
    PassageWork,
    StaleAttemptError,
    embed_selected,
    embedding_coverage,
    paragraphs_were_split,
    passage_division_mark,
    reindex_passages,
    restore_selected_vectors,
    select_passages,
    title_tokens,
    tokenizer_identity,
)
from sage.services.source_io import run_source_work, source_resolver
from sage.services.transfer import DeliveryDeclaration, caller_local_delivery
from sage.services.vault_source_errors import SourceRemovalRefused, report_refusal_as
from sage.source_adapters.base import (
    UNREADABLE_SOURCE_ERRNOS,
    AdapterConfigError,
    ProjectionResult,
    SourceAdapter,
    SourceReadError,
    discovery_configuration,
)
from sage.source_adapters.structure import FactLimits, check_projection_work
from sage.storage.locks import DocumentLockManager
from sage.storage.tier3_uniqueness import Tier3UniqueViolation
from sage.temporal import describe_violation

if TYPE_CHECKING:
    from sage.services.abstraction_publication import PublicationBudget
    from sage.vault_source_binding import VaultSourceStore

logger = logging.getLogger(__name__)

# The first version of each adapter that reports the text before a document's
# first heading. A document an earlier version projected may lack a passage for
# that text; one projected by this version or later cannot.
_PREAMBLE_SINCE_ADAPTER_VERSION: dict[SourceType, tuple[int, ...]] = {
    SourceType.MARKDOWN: (0, 6, 0),
    SourceType.DOCX: (0, 5, 0),
    SourceType.PDF: (0, 6, 0),
}

# The first version of each adapter that reads a heading with no text as no
# heading. An earlier version stored the text under such a heading at the empty
# path, or at a path with an empty segment.
_UNTITLED_HEADING_SINCE_ADAPTER_VERSION: dict[SourceType, tuple[int, ...]] = {
    SourceType.MARKDOWN: (0, 7, 0),
    SourceType.DOCX: (0, 6, 0),
    SourceType.PDF: (0, 7, 0),
}

# The first line of a section under a heading with no text: the heading mark that
# ingest writes ahead of every heading's content, followed by nothing.
_UNTITLED_HEADING_LINE = re.compile(r"#{1,6} ?")

# How a PDF adapter older than the first to read an untitled outline entry as none
# titled such an entry: with the representation of the outline object itself, which
# no authored title reproduces.
_UNTITLED_PDF_ENTRY_TITLE = "{'/Title': '',"


def _projected_before(adapter_version: str | None, since: tuple[int, ...]) -> bool:
    """Whether ``adapter_version`` predates ``since``; an unreadable version does.

    Components compare as integers, so ``0.10.0`` follows ``0.9.0``. A short
    spelling is read with its missing components as zero -- ``0.6`` is
    ``0.6.0``, not something older -- because tuple comparison would otherwise
    order a prefix before every extension of it.
    """
    try:
        parts = tuple(int(part) for part in (adapter_version or "").split("."))
    except ValueError:
        return True
    width = max(len(parts), len(since))
    return parts + (0,) * (width - len(parts)) < since + (0,) * (width - len(since))


# Provider-neutral abstraction latency records. Shares the logger name with
# the local provider's implementation-specific breakdown so one pipeline
# reads both; the two are joined on the input size they both carry.
abstraction_timing_logger = logging.getLogger("sage.abstraction.timing")

# Faithfulness records for the deterministic post-generation checks on the
# abstraction seam (CAS-ADR-020). Four finding classes share the channel,
# each in the posture its own measurement licenses: an unattested acronym
# gloss (clause (e)) is recorded and repaired; a type-restating opener
# (clause (f)) is recorded, and repaired where the excision is licensed;
# a structure echo (clause (k)) and a fabricated cardinal (clause (e), a
# separate finding class) are recorded only, the abstract stored
# unmodified, while their error rates await adjudicated measurement.
abstraction_faithfulness_logger = logging.getLogger("sage.abstraction.faithfulness")


# Projection parses the source in the adapter's own code, which blocks, so it
# runs on a worker thread rather than the event loop: a slow or large source
# then delays other projections but not the server's other requests. One
# worker keeps a single source parsed, and held in memory, at a time, the peak
# projection ran at when it shared the event loop.
_PROJECTION_EXECUTOR: ThreadPoolExecutor | None = None


def _projection_executor() -> ThreadPoolExecutor:
    global _PROJECTION_EXECUTOR
    if _PROJECTION_EXECUTOR is None:
        _PROJECTION_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sage-project")
    return _PROJECTION_EXECUTOR


async def _run_projection(
    adapter: "SourceAdapter",
    project_path: Path,
    config: dict | None,
    *,
    fact_limits: FactLimits | None = None,
) -> "ProjectionResult":
    """Run ``adapter.project`` on a projection worker thread and return its result.

    The adapter's coroutine is driven to completion on its own event loop in
    the worker, under a copy of the caller's context, so request-scoped
    context variables read the same there. Its exceptions propagate unchanged.
    """
    discovery_configuration(config)
    captured_config = deepcopy(config or {})

    def project() -> "ProjectionResult":
        configured = deepcopy(captured_config)
        _, configured_limits = discovery_configuration(configured)
        configured.pop("discovery_selection", None)
        configured.pop("discovery_facts", None)
        resolve = getattr(adapter, "effective_config", lambda value: value)
        effective = resolve(configured)
        limits = fact_limits or configured_limits
        if getattr(adapter, "NATIVE_FACTS", False):
            check_projection_work(project_path, limits)
        if limits != FactLimits():
            effective = {**effective, "discovery_facts": dataclasses.asdict(limits)}
        return asyncio.run(adapter.project(project_path, effective))

    result = await offload(_projection_executor(), "projection", project)
    trace = current_trace()
    if trace is not None:
        trace.count("projection.characters", len(result.text))
        try:
            trace.count("source.bytes", project_path.stat().st_size)
        except OSError:
            trace.count("source.size_unavailable", 1)
    return result


@dataclass(frozen=True)
class _InspectionSettings:
    """The effective configuration one source is projected and inspected under.

    A document's allowances are opened for this configuration, so every path
    that describes the processing of a retained source takes it from here:
    ingest, recompute, recovery of missing evidence, and migration.
    """

    adapter: SourceAdapter
    selection: SelectionConfig
    fact_limits: FactLimits
    effective: dict
    adapter_configuration: dict
    fact_configuration: dict

    @classmethod
    def resolve(cls, adapter: SourceAdapter, config: dict | None) -> "_InspectionSettings":
        selection, fact_limits = discovery_configuration(config)
        configured = deepcopy(config or {})
        configured.pop("discovery_selection", None)
        configured.pop("discovery_facts", None)
        effective = adapter.effective_config(configured)
        facts = dataclasses.asdict(fact_limits)
        if not adapter.NATIVE_FACTS:
            facts["narrative_input_bytes"] = selection.max_tokens
        return cls(adapter, selection, fact_limits, effective, deepcopy(effective), facts)

    def identity_arguments(self, adapter_version: str) -> dict:
        """What ``selection_identity`` and ``select_discovery`` both take."""
        return {
            "adapter_version": f"{type(self.adapter).__name__}:{adapter_version}",
            "tokenizer_identity": "utf8-byte-tokens:1",
            "config": self.selection,
            "adapter_configuration": self.adapter_configuration,
            "fact_configuration": self.fact_configuration,
        }

    def configuration(self) -> dict:
        """The configuration as an evidence package made under it records it."""
        identity = selection_identity(
            source_hash="sha256:" + "0" * 64, **self.identity_arguments(self.adapter.VERSION)
        )
        return json.loads(identity.configuration_json)


async def _run_inspected_projection(
    adapter: SourceAdapter,
    project_path: Path,
    config: dict | None,
    *,
    source_hash: str | None = None,
    retained_doc: Document | None = None,
    evidence_store: GraphStore | None = None,
    on_mismatch: Callable[[], None] | None = None,
) -> ProjectionResult:
    """Capture actual projection settings and settle bounded inspection off-loop.

    Selection uses conservative UTF-8 byte tokens, independently of production
    embedding token windows. It neither loads nor calls an inference provider.
    The frozen package travels with this projection through inline/queued work.
    """
    settings = _InspectionSettings.resolve(adapter, config)
    fact_limits = settings.fact_limits
    # Validate configuration identity before any source materializer runs.
    # Delivered provenance and inspected retained bytes are separate identities.
    try:
        selection_identity(
            source_hash=source_hash if source_hash is not None else "sha256:" + "0" * 64,
            inspected_source_hash="sha256:" + "0" * 64,
            **settings.identity_arguments(adapter.VERSION),
        )
    except (TypeError, ValueError) as exc:
        raise AdapterConfigError(
            "effective_configuration",
            "<configuration omitted: exceeds representation bounds>",
            str(exc),
        ) from exc
    projection = await _run_projection(
        adapter, project_path, settings.effective, fact_limits=fact_limits
    )

    retained_entry = None
    if (
        evidence_store is not None
        and retained_doc is not None
        and canonicalize_sha256(projection.content_hash) != copies.expected(retained_doc)
    ):
        retained_entry = await copies.evidence(evidence_store, False, retained_doc)

    def inspect() -> None:
        inspected = projection.content_hash
        if retained_doc is not None:
            if copies.holds_retained_copy(
                retained_doc,
                canonicalize_sha256(inspected),
                retained_entry,
                lambda: copies.compute(project_path),
            ):
                inspected = copies.expected(retained_doc)
            elif on_mismatch is not None:
                on_mismatch()
        projection.discovery_evidence = select_discovery(
            adapter.discover_facts(
                project_path,
                projection,
                fact_limits,
                narrative_input_bytes=settings.selection.max_tokens,
            ),
            source_hash=source_hash if source_hash is not None else projection.content_hash,
            inspected_source_hash=inspected,
            tokenizer=lambda text: len(text.encode("utf-8")),
            **settings.identity_arguments(projection.adapter_version),
        )

    await offload(_projection_executor(), "inspection", inspect)
    return projection


# Passage sizing shares a process-wide single worker across vaults. Neither a
# fresh ingest nor startup/migration work can run several tokenizers at once.
# Keep this separate from projection and inference so each expensive stage has
# its own bounded concurrency and cannot block lightweight requests.
_PASSAGE_EXECUTOR: ThreadPoolExecutor | None = None


_PassageWorkResult = TypeVar("_PassageWorkResult")


async def _run_passage_work(work: Callable[[], _PassageWorkResult]) -> _PassageWorkResult:
    """Run blocking passage construction and sizing off the loop, one at a time."""
    global _PASSAGE_EXECUTOR
    if _PASSAGE_EXECUTOR is None:
        _PASSAGE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sage-passage")
    result = await offload(_PASSAGE_EXECUTOR, "passages", work)
    trace = current_trace()
    if trace is not None and isinstance(result, list):
        trace.count("passages", len(result))
    return result


@dataclass
class IngestResult:
    """Result of an ingestion operation."""

    document: Document
    is_new: bool
    #: Caller-facing warnings: how the write was attributed, and a following
    #: search-index or coverage write that failed after the change was stored.
    warnings: list[str] = dataclasses.field(default_factory=list)


@contextlib.contextmanager
def _refuse_retention_as(source: str) -> Iterator[None]:
    """Report both ways a retention can be refused against the caller's spelling.

    The vault-source bindings refuse a write *target* for several distinct
    reasons, and raise their own ``ValueError`` subclass to say so -- they sit
    below the API layer and may not import its error hierarchy. Left to
    propagate, that reaches an MCP caller as a generic internal error and an
    HTTP caller as a bare 500 against a spec declaring neither, which describes
    a server fault rather than the refused input it actually is. The binding's
    message travels with the translation: only the binding knows which of its
    causes fired, and a fixed message here could describe at most one of them.

    The other way a retention fails -- the target was acceptable and the store
    declined the bytes anyway -- is already typed by the time it arrives, the
    binding being wrapped where it is resolved. What is left to do is name the
    right path. Retention is the one source-byte operation called with a path
    the caller never chose: an ingest hands it a staged copy under this
    process's temp tree, so the wrapper reports a location that names nothing
    the caller has. Both refusals therefore report ``source`` -- the caller's
    own spelling -- and they keep separate codes, having separate remedies:
    rewrite the path, or resolve something at the store.
    """
    from sage.vault_source_binding import SourceChangedError, VaultRootEscapeError

    try:
        with report_refusal_as(source):
            yield
    except SourceRemovalPending as exc:
        raise VaultSourceStoreUnavailableError(source, "retain source") from exc
    except SourceChangedError as exc:
        raise SourceDigestMismatchError(
            exc.found, source=source, declared_sha256=exc.hashed, changed=True
        ) from exc
    except VaultRootEscapeError as exc:
        raise VaultSourcePathRefusedError(source, str(exc)) from exc


@contextlib.contextmanager
def _refuse_adapter_config(source_type: SourceType) -> Iterator[None]:
    """Report an adapter's refusal of a config value as the caller's error.

    The adapter refuses a value it cannot use before reading the source, and
    raises its own ``ValueError`` subclass to say so -- it sits below the API
    layer and may not import its error hierarchy. Left to propagate, that
    reaches an MCP caller as a generic internal error and an HTTP caller as a
    bare 500, describing a server fault rather than the value the caller
    supplied. Every other projection failure passes through untouched: a source
    the adapter cannot read is not a config error, and keeps its reporting.
    """
    try:
        yield
    except AdapterConfigError as exc:
        raise AdapterConfigInvalidError(source_type.value, exc.key, exc.value, str(exc)) from exc


@contextlib.contextmanager
def _refuse_unreadable_source(source_type: SourceType, reported_source: str) -> Iterator[None]:
    """Report a source the adapter cannot read as the caller's error.

    The adapter says a source is unreadable by raising ``SourceReadError``, its
    own ``ValueError`` subclass, for the reason ``_refuse_adapter_config`` states.
    Entered outside ``_translate_projection_failure``, so the message it carries
    has already been respelled to the caller's own path. Any other failure passes
    through untouched: what the adapter did not call a read failure is not the
    caller's to fix.
    """
    try:
        yield
    except SourceReadError as exc:
        raise SourceUnreadableError(source_type.value, reported_source, str(exc)) from exc


@contextlib.contextmanager
def _translate_projection_failure(project_path: Path, reported_source: str) -> Iterator[None]:
    """Respell a projection failure's file reference as the caller's own.

    A source adapter that cannot read its input fails naming the path it was
    handed, and that text reaches a caller verbatim -- as this call's
    failure, and through the per-file error summary on the bulk legs. The
    path is always a location the service chose: the retained copy under the
    storage root, or a staging file the vault-source port pulled the bytes
    back into. Neither is anything the caller sent, and under a hosted
    profile the absolute form discloses the container's filesystem layout to
    anyone who trips a malformed file.

    Catches ``Exception`` rather than any narrower set. An adapter that wraps
    its library's failure chooses the type; one that lets the library's own
    exception through does not, and that second shape is the one a type list
    misses -- it is what a library raises today, not what this module knows
    about. ``BaseException`` cases (``KeyboardInterrupt``, ``SystemExit``,
    ``asyncio.CancelledError``) sit outside ``Exception`` and are unaffected,
    and anything whose message does not name the projected path passes
    through untouched by the guard below, so the breadth costs nothing.

    A substitution rather than a replacement, for the reason the refusal
    translation above states: only the adapter knows what went wrong, so a
    fixed message here could describe at most one of its causes. The
    location is the only part that changes.

    Scoped to the adapter call alone, not to the projection context that
    yields the path. The port's own failures name the vault-relative source,
    which is already the spelling a caller can relate to what it sent.

    Type-preserving, so the error's status and code contract is untouched:
    what was an untyped adapter failure stays one, respelled. A type that
    cannot be rebuilt from a single message re-raises unchanged, which is no
    worse than not translating it, and a message that does not name the
    projected path is left alone rather than guessed at.

    The rebuild's own failure is caught into a sentinel rather than re-raised
    from inside its handler, so the bare ``raise`` below runs with the
    original failure active again: it keeps that failure's ``__cause__`` --
    the library error an adapter chained onto it, which the operator log and
    any stamping site read -- and attaches no context from the rebuild
    attempt. Raising from within the inner handler cannot do both.
    """
    try:
        yield
    except Exception as exc:
        projected = str(project_path)
        message = str(exc)
        if projected not in message:
            raise
        try:
            translated = type(exc)(message.replace(projected, reported_source))
        except Exception:
            translated = None
        if translated is None:
            raise
        raise translated from exc


def _refuse_unstorable_text(request: IngestRequest) -> IngestRequest:
    """Refuse caller text the database cannot hold, before anything is written."""
    for name in ("created_by", "metadata", "tier3_metadata"):
        value = getattr(request, name)
        try:
            jsonb_storable_value(value)
        except ValueError as exc:
            raise InvalidParameterError(parameter=name, value=value, constraint=str(exc)) from exc
    return request


def _deep_merge_dicts(base: dict, override: dict) -> dict:
    """Recursively merge override into a copy of base.

    Override values replace base values at the same key, except when both
    sides hold dicts at the same key — those merge recursively.
    """
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


@dataclass
class _AbstractionJob:
    """A unit of abstraction work drained by the per-vault worker.

    ``projection`` is carried in memory for ingest-time and recompute jobs
    (Stage 2-3). When ``None`` the worker derives the input at processing
    time from the document's durable next-stage checkpoint. Queue reconstruction
    loses no operation intent; only pipeline_status selects pending documents.

    ``links_mentions`` is False for work asked to replace the abstract alone.
    ``restores_vectors`` marks a document whose indexing finished without every
    vector: it is indexed again if its source still allows, and otherwise only
    its abstract is generated.
    """

    document_id: str
    projection: ProjectionResult | None
    doc_type: str | None
    attempts: int = 0
    processing_attempt: int | None = None
    links_mentions: bool = True
    restores_vectors: bool = False
    queued_ns: int = dataclasses.field(default_factory=time.perf_counter_ns)


#: How often work is admitted on a fresh read of a document that keeps changing.
_ADMISSION_CHECKS = 3

#: Coverage that says an input was charged and its vector is not there. A budget
#: limit is not among them: indexing again would not lift it.
_LOST_VECTOR_LIMITATIONS: frozenset[str] = frozenset(
    {
        "embedding_failed",
        "embedding_interrupted",
        "embedding_consumed",
        "embedding_prior_uncertain_work",
        TITLE_NOT_EMBEDDED,
    }
)


@dataclass(frozen=True)
class _PreparedGeneration:
    """One generation's provider input and the upper bounds it reserves."""

    request: AbstractionRequest
    provider_text: str
    publication_budget: "PublicationBudget | None"
    calibration_refs: dict
    input_tokens: int
    target_tokens: int


@dataclass
class _InflightClaim:
    """A per-document reservation held while abstraction work is queued or in
    flight.

    One claim serializes the three entry points (ingest, reabstract,
    recompute) plus startup recovery so a document is never abstracted twice
    concurrently. ``pending`` counts outstanding jobs so the claim is released
    only when the last one terminates; ``start_time`` feeds the 409 raised
    when an external reabstract/recompute collides with an in-flight job.

    ``processing_attempt`` is the highest attempt admitted under the claim, so
    an older job that starts after a newer call does not hide the newer one
    from ``stop_worker``.
    """

    kind: str
    start_time: datetime
    pending: int = 1
    processing_attempt: int | None = None
    #: The last failure to generate an abstract under this claim, so a retry
    #: the allowance then refuses reports what went wrong, not the refusal.
    generation_error: Exception | None = None

    def admit(self, attempt: int | None) -> None:
        """Keep the highest attempt given, whichever job or call gives it first."""
        if attempt is not None and (
            self.processing_attempt is None or attempt > self.processing_attempt
        ):
            self.processing_attempt = attempt


@dataclass
class _SourceRetention:
    """Track the names reserved by one ingest and the file it actually created."""

    stack: contextlib.AsyncExitStack = dataclass_field(default_factory=contextlib.AsyncExitStack)
    confirm: SourceReservation | None = None
    resolve: SourcePathResolver | None = None
    created: tuple[str, str] | None = None
    store: "VaultSourceStore | None" = None
    root: Path | None = None
    #: This call's own copy of the delivered file, in a directory of its own.
    snapshot: Path | None = None

    def drop_snapshot(self) -> None:
        if self.snapshot is not None:
            shutil.rmtree(self.snapshot.parent, ignore_errors=True)
            self.snapshot = None

    def record(self, path: str, version: str) -> None:
        self.created = (path, version)

    async def safe_after_removal(self, vault_id: str, path: str, version: str) -> bool:
        store, root = self.store, self.root
        if store is None or root is None:
            return False
        return await run_source_work(
            lambda: store.safe_after_removal(vault_id, root, path, version)
        )

    async def release(self) -> None:
        await self.stack.aclose()
        self.confirm = None


@dataclass
class _HeldClaim:
    """One call's share of a document's claim, until its job is queued."""

    #: The document held. None before the call claims, and after its job has
    #: taken the share.
    document_id: str | None = None
    #: The attempt this call's own admission write produced. Set only from a
    #: write that landed.
    attempt: int | None = None
    #: The document's attempt as read for the admission write this call is
    #: about to make; 0 for a document that does not exist yet.
    before: int | None = None
    #: Whether that write may have been stored: set immediately before it, and
    #: cleared when it is known not to have landed.
    admitting: bool = False
    #: Whether a job queued for a cancelled call also links mentions.
    links_mentions: bool = True
    retention: _SourceRetention = dataclass_field(default_factory=_SourceRetention)


#: The statuses that say processing was begun and not finished, spelled out
#: because ``abstraction_interrupted`` is terminal and still among them.
_RECOVERABLE_STATUSES: frozenset[str] = frozenset(
    {
        PipelineStatus.PROJECTION_COMPLETE.value,
        PipelineStatus.INDEXING_IN_PROGRESS.value,
        PipelineStatus.INDEXING_COMPLETE.value,
        PipelineStatus.ABSTRACTION_IN_PROGRESS.value,
        PipelineStatus.ABSTRACTION_INTERRUPTED.value,
    }
)


def _raise_if_cancelled(cause: Exception | None = None) -> None:
    """End the running task when it was cancelled and the cancellation was lost.

    A cancellation reaches a coroutine as an exception, so an error raised while it
    unwinds, such as a lost connection, takes its place. The request stays recorded
    on the task.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        if cause is not None:
            # Whoever awaits the task sees only the cancellation.
            logger.error("work failed while it was being stopped", exc_info=cause)
        raise asyncio.CancelledError from cause


async def _finish_despite_cancellation(work: Coroutine[None, None, None]) -> None:
    """Run ``work`` to its end, however often the caller is cancelled meanwhile.

    A request's cancel scope delivers its cancellation again on every pass of
    the event loop, so one shield would hold for one pass. There is no time
    limit: the caller waits as long as ``work`` takes. An error ``work`` raises
    is logged, because the caller has a cancellation to deliver.
    """
    task = asyncio.create_task(work)
    while not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            # Unlike awaiting the task, this does not pass a cancellation on to it.
            await asyncio.wait({task})
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("work that outlived its cancelled caller failed", exc_info=error)


#: The metadata spellings that map straight to a document field of the same
#: name. The remainder of ``INGEST_METADATA_SPELLINGS`` -- ``date``, ``codes``
#: and ``tags`` -- is read for a different column, so subtraction keeps the
#: two halves from being restated and drifting apart.
_DIRECT_METADATA_FIELDS: frozenset[str] = INGEST_METADATA_SPELLINGS - {"date", "codes", "tags"}


# Read faults that are properties of the recorded path -- nothing is there, or
# the path names a directory -- and so recur on every run until the path or
# its source changes.
_PATH_BOUND_READ_FAULTS: tuple[type[OSError], ...] = (
    FileNotFoundError,
    IsADirectoryError,
    NotADirectoryError,
)


def _is_present(path: Path) -> bool:
    """Whether ``path`` names something, raising where the disk cannot say.

    ``Path.exists`` answers ``False`` to every error, which would report a fault
    of this server's disk as a missing file.
    """
    try:
        path.stat()
    except OSError as exc:
        if exc.errno in UNREADABLE_SOURCE_ERRNOS:
            return False
        raise
    except ValueError:
        # A path holding a null character.
        return False
    return True


def _hash_delivered_source(
    source_path: Path, reported_source: str, snapshot: Path | None = None
) -> str:
    """Hash a caller's file, refusing one that is not a readable file.

    With ``snapshot`` the file is copied there first and the copy is hashed, so
    that the digest describes bytes the caller can no longer change.

    A path that is missing, is a directory or may not be read is the caller's to
    correct, and is refused under the spelling the caller used. Any other file
    error is this server's and passes unchanged.
    """
    from sage.vault_source_binding import hash_file

    try:
        if snapshot is not None:
            shutil.copyfile(source_path, snapshot)
        return hash_file(snapshot or source_path)
    except OSError as exc:
        if exc.errno in UNREADABLE_SOURCE_ERRNOS:
            raise SourceFileNotFoundError(reported_source) from exc
        raise


def _path_taken(held: SourcePathHeld, reingested: str | None = None) -> SourcePathSharedError:
    """The refusal of a write whose file a document of other bytes names."""
    return SourcePathSharedError(
        "reingest" if reingested else "ingest", held.source_path, held.document_ids, reingested
    )


def _carries_hash(doc: Document, content_hash: str) -> bool:
    """Whether a document holds these bytes, as delivered or as its retained copy.

    The two digests differ where the vault-source binding rewrites its copy at
    rest (CAS-ADR-043), and bytes downloaded from such a vault hash to the
    stored one. The same rule the bulk hash lookup answers under.
    """
    return content_hash in (doc.source_content_hash, doc.stored_content_hash)


def _is_momentary_read_fault(exc: BaseException) -> bool:
    """Whether a failed source read may succeed on a later attempt.

    A store binding that classifies its own refusals says so with
    ``VaultSourceStoreUnavailableError``. A binding that reads in place raises
    the operating system's error instead, and every one of those but the
    path-bound faults -- a permission, a busy or locked file, an I/O error --
    describes the moment rather than the document.

    The classification reads the exception as it arrives, so it covers only a
    fault that reaches here as one of those. A fault a layer below re-raises as
    something else -- a missing-source refusal from an existence check that a
    permission defeated, an adapter reporting an unreadable file as a content
    error -- is recorded like any other failure, and restoring the source
    clears that record.
    """
    if isinstance(exc, VaultSourceStoreUnavailableError):
        return True
    return isinstance(exc, OSError) and not isinstance(exc, _PATH_BOUND_READ_FAULTS)


@dataclass(frozen=True)
class _ReprojectionRefused:
    """Why a document's retained source could not be re-projected as it was indexed.

    ``adapter_version`` is the version of the adapter that tried, or None when
    none is registered for the format. ``record`` is false for a read that
    failed for a reason of the moment, which a later run may not meet.
    """

    adapter_version: str | None
    reason: str
    record: bool = True


class _SupersededProcessing(RuntimeError):
    """The durable publication fence belongs to a different attempt."""


class IngestionService:
    def __init__(
        self,
        graph_store: GraphStore,
        lock_manager: DocumentLockManager,
        content_store: ContentStore,
        embedding_provider: EmbeddingProvider,
        abstraction_provider: AbstractionProvider,
        config: VaultConfig,
        source_adapters: dict[SourceType, SourceAdapter] | None = None,
        lifecycle_service: object | None = None,
        graph_ops_service: object | None = None,
    ) -> None:
        self._store = graph_store
        self._locks = lock_manager
        self._content_store = content_store
        content_store.bind_processing_store(graph_store)
        self._embedding = embedding_provider
        self._abstraction = abstraction_provider
        self._config = config
        self._adapters = source_adapters or {}
        self._lifecycle_service = lifecycle_service
        # Built from the vault config rather than read off the lifecycle
        # service: the supersede pre-validation below must consult the same
        # transition table the lifecycle service enforces against, and the
        # lifecycle service is optional in this constructor while the config
        # is not.
        self._transition_table = build_transition_table(config)
        # Identifier_mention inference runs inside the per-document
        # pipeline so all ingest pathways (bulk and ingest_document) honor the
        # vault's declared rules. Optional in the constructor signature so
        # legacy call sites that don't yet pass it still construct; inference
        # silently no-ops when absent.
        self._graph_ops_service = graph_ops_service

        # Unified per-document in-flight claim for the abstraction queue. One
        # claim governs ingest, reabstract, recompute_pipeline and startup
        # recovery. The two recompute calls are refused while anything holds it;
        # an ingest joins it, and the attempt its write raises decides whose
        # result is kept. An ingest takes its share at the write that stores the
        # document, the two recompute calls before theirs. ``_claim_until_queued``
        # releases a share that queued nothing; the worker releases a job's share
        # when the job ends.
        self._inflight: dict[str, _InflightClaim] = {}

        # See ``exclude_pipeline_work``. An ingest counts from entry: it projects
        # before it stores anything, and claims only at its store write.
        self._migration_started_at: datetime | None = None
        self._ingests_running = 0

        # In-memory abstraction work queue drained by a single per-vault worker.
        # The queue is created lazily on first enqueue (so it binds to the
        # running loop) and is NOT itself durable: durability comes from the
        # graph store's pipeline_status, which the worker re-derives pending
        # work from on startup (recover_incomplete_documents). The single
        # long-lived worker task is the strong reference that closes the GC
        # "task disappears mid-execution" silent-loss window.
        self._abstraction_queue: asyncio.Queue[_AbstractionJob] | None = None
        self._worker_task: asyncio.Task | None = None

        # Build the vault's FilenameParser once per service instance (CAS-ADR-015).
        # Only active when the vault's metadata_extraction block declares a
        # filename_extraction.pattern; otherwise filename parsing is skipped
        # and the adapter's ProjectionResult.title is preserved (ME-004).
        self._filename_parser: FilenameParser | None = None
        me = getattr(config, "metadata_extraction", None) or {}
        fe = (me or {}).get("filename_extraction") or {}
        if fe.get("pattern"):
            doc_types_raw = [
                {
                    "value": dt.value,
                    "label": dt.label,
                    "source_types": dt.source_types,
                }
                for dt in config.document_types.doc_types
            ]
            self._filename_parser = FilenameParser(me, doc_types=doc_types_raw)

    @property
    def registered_adapters(self) -> dict[SourceType, SourceAdapter]:
        """Return the runtime adapter registry."""
        return dict(self._adapters)

    # ------------------------------------------------------------------
    # Persistent off-loop abstraction queue
    # ------------------------------------------------------------------

    def _try_claim(
        self, document_id: str, kind: str, *, allow_join: bool = False
    ) -> _InflightClaim | None:
        """Synchronously reserve abstraction work for a document.

        Returns ``None`` when the caller now holds (or has joined) the claim
        and may enqueue. Returns the EXISTING claim when one is already held
        and ``allow_join`` is False, so the caller can reject (the external
        reabstract/recompute 409). ``allow_join`` is for the ingest path,
        whose freshly-inserted document id effectively never collides but must
        never raise on the rare force-reingest race -- it joins the existing
        claim instead, and the serial worker keeps the two jobs from
        overlapping. Check-and-set runs in one scheduling slice (no await), so
        two callers cannot both pass.
        """
        existing = self._inflight.get(document_id)
        if existing is not None:
            if allow_join:
                existing.pending += 1
                return None
            return existing
        self._inflight[document_id] = _InflightClaim(
            kind=kind, start_time=datetime.now(timezone.utc)
        )
        return None

    @property
    def migration_started_at(self) -> datetime | None:
        """When the migration holding ``exclude_pipeline_work`` began, or None."""
        return self._migration_started_at

    def refuse_during_migration(self) -> None:
        """Raise ``VaultMigrationInFlightError`` while ``migrate_vault`` runs; never awaits."""
        if self._migration_started_at is not None:
            raise VaultMigrationInFlightError(self._config.vault.id, self._migration_started_at)

    def refuse_replacement(self) -> None:
        """Raise while a migration or a call holds this vault's services; never awaits.

        Queued work does not refuse: closing the services settles it at
        ``abstraction_interrupted``. The count is this process's.
        """
        self.refuse_during_migration()
        if self._service_holds:
            raise PipelineWorkInFlightError(self._config.vault.id)

    @property
    def _service_holds(self) -> int:
        return self._locks.service_holds

    @contextlib.contextmanager
    def hold_services(self) -> Iterator[None]:
        """Keep this vault installed through the shared document lock manager."""
        with self._locks.hold_services():
            yield

    @contextlib.contextmanager
    def exclude_pipeline_work(self) -> Iterator[None]:
        """Hold the vault free of pipeline work for a migration, however the block ends.

        Check and hold happen with no await between them. The state is this
        process's, which suffices only while the deployment pins one replica and
        no separate job (a scheduled reabstract sweep) runs pipeline work beside
        it; otherwise the exclusion would have to move to the store.
        """
        self.refuse_during_migration()
        if self._inflight or self._ingests_running:
            raise PipelineWorkInFlightError(self._config.vault.id)
        self._migration_started_at = datetime.now(timezone.utc)
        try:
            yield
        finally:
            self._migration_started_at = None

    @contextlib.contextmanager
    def exclude_migration(self) -> Iterator[None]:
        """Keep ``migrate_vault`` from starting, and the services, until the block ends.

        For work outside the pipeline that writes a retained file, which a
        migration reads. Check and hold happen with no await between them.
        """
        self.refuse_during_migration()
        self._ingests_running += 1
        try:
            with self.hold_services():
                yield
        finally:
            self._ingests_running -= 1

    def is_processing(self, document_id: str) -> bool:
        """Whether this service still has work queued or running for a document.

        An ingest counts from the write that stores the document, whether or not
        its caller waits for the processing.

        A document an edit just interrupted reads as settled until its job
        resumes it; this tells the two apart.
        """
        return document_id in self._inflight

    def _release_claim(self, document_id: str) -> None:
        """Decrement a document's in-flight claim, dropping it when the last
        queued/in-flight job terminates."""
        claim = self._inflight.get(document_id)
        if claim is None:
            return
        claim.pending -= 1
        if claim.pending <= 0:
            del self._inflight[document_id]

    @contextlib.asynccontextmanager
    async def _claim_until_queued(self) -> AsyncIterator[_HeldClaim]:
        """Own a call's share of a claim until its job is queued.

        The call takes the share inside the block with ``_take_claim`` and gives
        it to its job with ``_hand_over``. Every other way out of the block
        releases it. A cancellation first queues the document when the call had
        recorded the start of its processing; any other failure leaves it. The
        vault's services are held for the whole block.
        """
        held = _HeldClaim()
        with self.hold_services():
            try:
                try:
                    yield held
                except asyncio.CancelledError:
                    if held.document_id is not None and held.admitting:
                        await _finish_despite_cancellation(self._queue_cancelled_start(held))
                    raise
            finally:
                if held.document_id is not None:
                    self._release_claim(held.document_id)
                    held.document_id = None

    def _take_claim(
        self, held: _HeldClaim, document_id: str, kind: str, *, allow_join: bool = False
    ) -> _InflightClaim | None:
        """Take a share for ``held``; returns what ``_try_claim`` returns.

        Asking again for the document already held changes nothing.
        """
        if held.document_id == document_id:
            return None
        if held.document_id is not None:
            raise RuntimeError(f"a call holding {held.document_id} cannot claim {document_id}")
        existing = self._try_claim(document_id, kind, allow_join=allow_join)
        if existing is None:
            held.document_id = document_id
        return existing

    def _record_admission(self, held: _HeldClaim, attempt: int | None) -> None:
        """Record the attempt of an admission write that landed, on the call and its claim."""
        claim = self._inflight.get(held.document_id) if held.document_id is not None else None
        if claim is None:
            raise RuntimeError("an admission was recorded without a share of a claim")
        held.attempt = attempt
        claim.admit(attempt)

    def _hand_over(self, held: _HeldClaim, job: _AbstractionJob) -> None:
        """Queue ``job`` and give it the call's share. Refused without a share."""
        claim = self._inflight.get(job.document_id)
        if held.document_id != job.document_id or claim is None:
            raise RuntimeError(f"no share of a claim on {job.document_id} to hand over")
        claim.admit(job.processing_attempt)
        self._enqueue_abstraction_job(job)
        held.document_id = None

    async def _queue_cancelled_start(self, held: _HeldClaim) -> None:
        """Queue the document of a cancelled call whose admission write was stored.

        The write may have been stored without the call learning its attempt, so
        the stored document decides. A document that finished, that the call
        never wrote, or that another holder or newer work accounts for is left
        alone. If the store cannot be reached, startup recovery takes it up.
        """
        document_id = held.document_id
        try:
            doc = await self._store.get_document(document_id)
            if doc is None or doc.pipeline_status not in _RECOVERABLE_STATUSES:
                return
            stored = doc.processing_coverage.attempt
            if held.attempt is None and stored == held.before:
                return
            claim = self._inflight.get(document_id)
            claimed = claim.processing_attempt if claim is not None else None
            shared = claim is not None and claim.pending > 1
            # A sole holder can be cancelled inside its own resume write: the
            # claim then names the stored attempt and the call does not yet.
            if shared and stored == claimed and stored != held.attempt:
                return
            if (
                held.attempt is not None
                and stored not in (held.attempt, claimed)
                and doc.pipeline_status != PipelineStatus.ABSTRACTION_INTERRUPTED
            ):
                return
            job = await self._requeue_from_checkpoint(doc, links_mentions=held.links_mentions)
            if job is not None:
                self._hand_over(held, job)
        except Exception:
            logger.exception(
                "could not queue document %s after its call was cancelled", document_id
            )

    def _enqueue_abstraction_job(self, job: _AbstractionJob) -> None:
        """Put a job on the queue and ensure the single worker is draining.

        The caller is responsible for having claimed ``job.document_id`` first
        (so an external reabstract/recompute is rejected while the job pends).
        """
        queue = self._ensure_worker_running()
        queue.put_nowait(job)

    def _ensure_worker_running(self) -> "asyncio.Queue[_AbstractionJob]":
        """Lazily create the queue and start the single drain worker, bound to
        the running event loop. Idempotent; restarts the worker if a prior one
        was stopped (stop_worker) or died. Returns the queue."""
        if self._abstraction_queue is None:
            self._abstraction_queue = asyncio.Queue()
        if self._worker_task is None or self._worker_task.done():
            # The worker is started from inside whichever request first enqueues
            # work and outlives it, so it runs without that request's identity.
            context = contextvars.copy_context()
            context.run(clear_trace)
            for var in IDENTITY_VARS:
                context.run(var.set, None)
            self._worker_task = asyncio.create_task(self._abstraction_worker(), context=context)
        return self._abstraction_queue

    async def _abstraction_worker(self) -> None:
        """Drain the abstraction queue one job at a time.

        A single worker per vault, combined with the process-wide generation
        lock in the abstraction provider, keeps inference one-at-a-time and
        within the RAM budget. The worker is the durable strong reference to
        in-flight work; queued jobs are plain data, immune to the GC
        "task disappears mid-execution" class.
        """
        queue = self._abstraction_queue
        if queue is None:
            return
        while True:
            job = await queue.get()
            try:
                await self._process_abstraction_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "abstraction worker: unhandled error for document %s",
                    job.document_id,
                )
            finally:
                queue.task_done()
            # Whatever became of the job, a stopped worker takes no other.
            _raise_if_cancelled()

    @observe_operation("pipeline")
    async def _process_abstraction_job(self, job: _AbstractionJob) -> None:
        """Run one job until it settles, resuming it after each edit that stops it.

        The claim is held throughout and released when the job terminates,
        whether it succeeded, exhausted its attempts or gave way to newer work.
        """
        try:
            source_hash = await self._source_before_work(job.document_id)
            while not await self._attempt_job(job):
                if not await self._resume_after_edit(job, source_hash):
                    return
        finally:
            self._release_claim(job.document_id)

    async def _attempt_job(self, job: _AbstractionJob) -> bool:
        """Run one job with bounded retry.

        On terminal failure (after ``max_attempts``) stamp a structured
        ``pipeline_error`` rather than stranding the document.

        Returns:
            False when the processing attempt was superseded.
        """
        document_id = job.document_id
        if (claim := self._inflight.get(document_id)) is not None:
            # Left by an earlier job that shared this claim.
            claim.generation_error = None
        max_attempts = min(
            self._config.abstraction.max_attempts, self._config.abstraction.max_generation_calls
        )
        last_exc: Exception | None = None
        try:
            for attempt in range(1, max_attempts + 1):
                try:
                    trace = current_trace()
                    if trace is not None:
                        trace.count("pipeline.attempts", 1)
                    with span("pipeline.attempt"):
                        await self._run_job_work(job)
                    return True
                except asyncio.CancelledError:
                    raise
                except _SupersededProcessing:
                    raise
                except AbstractAllowanceUnavailable as exc:
                    # Reserved after a check that found room, so either this
                    # run spent the rest or the work was admitted without one.
                    claim = self._inflight.get(document_id)
                    cause = claim.generation_error if claim is not None else None
                    if cause is not None:
                        await self._stamp_abstraction_failed(
                            document_id,
                            attempt - 1,
                            cause,
                            expected_attempt=job.processing_attempt,
                        )
                        return True
                    failure: Exception = exc
                    try:
                        if await self._keep_served_abstract(
                            document_id, job.processing_attempt, exc
                        ):
                            return True
                    except _SupersededProcessing:
                        raise
                    except Exception as lost:
                        logger.exception("could not keep the abstract of %s", document_id)
                        failure = lost
                    await self._stamp_abstraction_failed(
                        document_id,
                        attempt,
                        failure,
                        retried=False,
                        expected_attempt=job.processing_attempt,
                    )
                    return True
                except (NonRetryableAbstractionError, EmbeddingScopeChangedError) as exc:
                    # Deterministic in the input: every remaining attempt would
                    # reproduce it identically, so the budget is spent here
                    # rather than on a delay that changes nothing.
                    logger.warning(
                        "abstraction attempt %d/%d failed for %s and will not be retried: %s",
                        attempt,
                        max_attempts,
                        document_id,
                        exc,
                    )
                    await self._stamp_abstraction_failed(
                        document_id,
                        attempt,
                        exc,
                        retried=False,
                        expected_attempt=job.processing_attempt,
                    )
                    return True
                except Exception as exc:
                    # Unwinding can fail in its turn, and that failure is not one
                    # to retry.
                    _raise_if_cancelled(exc)
                    last_exc = exc
                    logger.warning(
                        "abstraction attempt %d/%d failed for %s: %s",
                        attempt,
                        max_attempts,
                        document_id,
                        exc,
                    )
                    if attempt < max_attempts:
                        await self._sleep_for_backoff(self._compute_backoff(attempt))
            await self._stamp_abstraction_failed(
                document_id, max_attempts, last_exc, expected_attempt=job.processing_attempt
            )
            return True
        except _SupersededProcessing:
            # Invalidation settled the interrupted work transactionally, or a
            # newer live attempt owns the status. Neither permits an old stamp.
            logger.info("processing attempt superseded for document %s", document_id)
            return False

    async def _source_before_work(self, document_id: str) -> str | None:
        """The source a job starts on, or None when it cannot be read.

        Only a resumption needs it, so an unreadable record is left for the work
        itself to report.
        """
        try:
            doc = await self._store.get_document(document_id)
        except Exception:
            logger.warning("could not read %s before processing", document_id, exc_info=True)
            return None
        return doc.source_content_hash if doc is not None else None

    async def _resume_after_edit(self, job: _AbstractionJob, source_hash: str | None) -> bool:
        """Admit a superseded job again when an edit, not newer work, stopped it.

        An edit leaves the document ``abstraction_interrupted`` with no owner.
        Newer work gives it a status of its own, and this job gives way to it.
        The resumed job starts from the stored checkpoint, never from the
        projection it was carrying. If that fails the document stays interrupted,
        and startup recovery takes it up.
        """
        try:
            admitted = await self._readmit_interrupted(job.document_id, source_hash)
        except Exception:
            logger.exception("could not resume processing of document %s", job.document_id)
            return False
        if admitted is None:
            return False
        doc, attempt, restores_vectors = admitted
        logger.info("processing resumed after an edit for document %s", doc.id)
        job.projection = None
        job.doc_type = doc.doc_type
        job.processing_attempt = attempt
        # Indexing again also links mentions, so an abstract asked for alone waits
        # for a recompute to restore the vectors.
        job.restores_vectors = restores_vectors and job.links_mentions
        return True

    async def _readmit_interrupted(
        self, document_id: str, source_hash: str | None
    ) -> tuple[Document, int, bool] | None:
        """Admit a document an edit left interrupted, unless something else has it.

        Another edit can land between the read and the write that depends on it,
        and leaves the document as much without an owner as the first did, so it
        is read again.

        Returns:
            The document as read, and what ``_readmit`` returns; None when newer
            work has it, its source changed or it keeps changing.
        """
        for _ in range(_ADMISSION_CHECKS):
            doc = await self._store.get_document(document_id)
            if (
                doc is None
                or doc.pipeline_status != PipelineStatus.ABSTRACTION_INTERRUPTED
                or doc.source_content_hash != source_hash
            ):
                return None
            try:
                return doc, *await self._readmit(doc)
            except _SupersededProcessing:
                logger.info("%s changed while it was being resumed", document_id)
        return None

    async def _requeue_from_checkpoint(
        self, doc: Document, *, links_mentions: bool = True
    ) -> _AbstractionJob | None:
        """Admit unfinished work again and return the job that finishes it.

        None when the document finished or was taken since it was read. The
        caller queues the job, under a claim it already holds.
        """
        try:
            attempt, restores_vectors = await self._readmit(doc)
        except _SupersededProcessing:
            # Finished or taken since it was read, or only edited.
            admitted = await self._readmit_interrupted(doc.id, doc.source_content_hash)
            if admitted is None:
                return None
            doc, attempt, restores_vectors = admitted
        return _AbstractionJob(
            document_id=doc.id,
            projection=None,
            doc_type=doc.doc_type,
            processing_attempt=attempt,
            links_mentions=links_mentions,
            restores_vectors=restores_vectors and links_mentions,
        )

    async def _readmit(self, doc: Document) -> tuple[int, bool]:
        """Admit unfinished work again from its stored checkpoint.

        One conditional write against ``doc`` as it was read, so a document that
        finished or was admitted elsewhere in the meantime is left alone. The
        document's claim names the attempt before it is written, so that a stop
        which cancels this after the write can still settle the document.

        Returns:
            The admitted attempt, and whether its lost vectors are to be restored.

        Raises:
            _SupersededProcessing: the document is no longer as it was read.
        """
        indexed = await self._indexed_projection_is_current(doc.id)
        lost = _LOST_VECTOR_LIMITATIONS.intersection(
            doc.processing_coverage.passage_embeddings.limitations
        )
        status, extra = PipelineStatus(doc.pipeline_status), {}
        if status == PipelineStatus.ABSTRACTION_INTERRUPTED:
            # No longer interrupted: it has an owner again.
            status = (
                PipelineStatus.INDEXING_COMPLETE if indexed else PipelineStatus.PROJECTION_COMPLETE
            )
            extra = {"pipeline_error": None}
        read = doc.processing_coverage.attempt
        claim = self._inflight.get(doc.id)
        if claim is not None:
            claim.processing_attempt = read + 1
        try:
            attempt = await self._stamp_pipeline_status(
                doc.id,
                status,
                extra,
                processing_stage="abstraction" if indexed else "indexing",
                expected_admission_attempt=read,
                expected_admission_status=doc.pipeline_status,
            )
        except _SupersededProcessing:
            if claim is not None:
                claim.processing_attempt = read
            raise
        return attempt, indexed and bool(lost)

    async def _run_job_work(self, job: _AbstractionJob) -> None:
        """Execute a single job attempt, dispatching by available input:
        in-memory projection (Stage 2-3), current indexed projection (Stage 3
        only), or re-projection from source (Stage 1 then Stage 2-3).

        Stage 3 alone may follow a run that stopped between indexing and linking
        the documents it mentions, so it links them first; the edges that exist
        are kept as they are."""
        document_id = job.document_id
        if job.processing_attempt is None:
            job.processing_attempt = await self._content_store.begin_processing_attempt(document_id)
        claim = self._inflight.get(document_id)
        if claim is not None:
            claim.admit(job.processing_attempt)
        if (
            job.projection is not None
            and await self._store.get_processing_stage(document_id) != "abstraction"
        ):
            await self._execute_pipeline_stages(
                document_id, job.projection, job.doc_type, job.processing_attempt
            )
            return
        if await self._indexed_projection_is_current(document_id):
            projection = await self._project_to_restore(job) if job.restores_vectors else None
            if projection is None:
                if job.links_mentions:
                    await self._infer_identifier_mention_edges(document_id)
                await self._execute_abstract_from_chunks(
                    document_id, job.doc_type, job.processing_attempt
                )
                return
        else:
            projection = await self._reproject_from_source(document_id, job.processing_attempt)
        await self._execute_pipeline_stages(
            document_id, projection, job.doc_type, job.processing_attempt
        )

    async def _project_to_restore(self, job: _AbstractionJob) -> ProjectionResult | None:
        """Project a document again only to restore its lost vectors.

        Tried once. The checkpoint stays past indexing until the projection is in
        hand, so a source that can no longer be processed under the document's
        scope, or read at all, still leaves the abstract to be generated.
        """
        job.restores_vectors = False
        try:
            return await self._reproject_from_source(
                job.document_id, job.processing_attempt, checkpoint=False
            )
        except _SupersededProcessing:
            raise
        except Exception:
            logger.warning("lost vectors of %s not restored", job.document_id, exc_info=True)
            return None

    async def _indexed_projection_is_current(self, document_id: str) -> bool:
        """Reuse passages only after indexing the latest source projection.

        Retained passages may belong to an earlier projection. The existing
        durable next-stage checkpoint preserves the admitted operation across
        interruption, independently of scheduling status and served coverage.
        Timestamps are only compatibility evidence for pre-checkpoint rows.
        """
        stage = await self._store.get_processing_stage(document_id)
        if stage is not None:
            return stage == "abstraction" and await self._content_store.has_chunks(document_id)
        # Compatibility for rows admitted before durable checkpoints existed.
        # Unknown historical facts are not backfilled into coverage or a stage.
        doc = await self._store.get_document(document_id)
        return bool(
            doc is not None
            and (
                doc.projected_at is None
                or (doc.indexed_at is not None and doc.indexed_at >= doc.projected_at)
            )
            and await self._content_store.has_chunks(document_id)
        )

    def _compute_backoff(self, attempt: int) -> float:
        """Exponential backoff with a configured cap: the delay before retry
        ``attempt`` (1-indexed) is min(base * 2**(attempt-1), max)."""
        cfg = self._config.abstraction
        return min(
            cfg.retry_backoff_base_seconds * (2 ** (attempt - 1)),
            cfg.retry_backoff_max_seconds,
        )

    async def _sleep_for_backoff(self, seconds: float) -> None:
        """Indirection over asyncio.sleep so tests can observe or skip backoff."""
        with span("abstraction.retry_backoff"):
            await asyncio.sleep(seconds)

    async def _stamp_pipeline_status(
        self,
        document_id: str,
        status: PipelineStatus,
        extra: dict | None = None,
        *,
        expected_attempt: int | None = None,
        processing_stage: str | None = None,
        expected_admission_attempt: int | None = None,
        expected_admission_status: str | None = None,
    ) -> int | None:
        """Write a pipeline_status transition under the document lock.

        Execution-driven transitions go through here; artifact invalidation
        settles superseded work in its own transaction. Reaching a successful
        terminal status clears
        ``pipeline_error``. The field records the most recent failure, and a
        document that has since completed (or skipped) abstraction has no
        failure to report -- a stale string there reads as a live failure to
        any health surface keyed on the field rather than on the status.

        ``extra`` carries the fields a particular transition also writes
        (``semantic_abstract``, ``indexed_at``, or the failure message
        itself). The clear is applied after ``extra`` so the invariant cannot
        be defeated by a caller that passes a ``pipeline_error`` alongside a
        successful status. Failure transitions pass their message through
        ``extra`` and replace whatever was recorded before; nothing appends.
        """
        trace = current_trace()
        if trace is not None:
            trace.count("status." + status.value, 1)
            if status == PipelineStatus.FAILED:
                trace.mark_failed()
        updates: dict = {
            "pipeline_status": status.value,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            updates.update(extra)
        if status in SUCCESSFUL_TERMINAL_PIPELINE_STATUSES:
            updates["pipeline_error"] = None
        async with self._locks.lock(document_id):
            if expected_attempt is not None:
                if not await self._content_store.update_processing_status(
                    document_id,
                    expected_attempt,
                    updates,
                    **(
                        {"processing_stage": processing_stage}
                        if processing_stage is not None
                        else {}
                    ),
                ):
                    raise _SupersededProcessing("stale processing observation")
            else:
                doc = await self._store.update_document(
                    document_id,
                    updates,
                    advance_version=False,
                    **(
                        {"processing_stage": processing_stage}
                        if processing_stage is not None
                        else {}
                    ),
                    **(
                        {"expected_processing_attempt": expected_admission_attempt}
                        if expected_admission_attempt is not None
                        else {}
                    ),
                    **(
                        {"expected_pipeline_status": expected_admission_status}
                        if expected_admission_status is not None
                        else {}
                    ),
                )
                if processing_stage is not None:
                    if doc is None:
                        if expected_admission_attempt is not None:
                            raise _SupersededProcessing("stale processing admission")
                        raise DocumentNotFoundError(document_id)
                    return doc.processing_coverage.attempt
        return None

    async def _stamp_abstraction_failed(
        self,
        document_id: str,
        attempts: int,
        exc: Exception | None,
        *,
        retried: bool = True,
        expected_attempt: int | None = None,
    ) -> None:
        """Record a terminal, structured failure surfaced via get_document.

        ``retried=False`` marks a failure the worker declined to retry, so the
        recorded message reports the single attempt it actually made rather
        than implying a budget it never spent.
        """
        detail = f"{type(exc).__name__}: {exc}" if exc is not None else "unknown error"
        if retried:
            message = f"abstraction failed after {attempts} attempts; last error: {detail}"
        else:
            message = (
                f"abstraction failed on attempt {attempts} and was not retried; error: {detail}"
            )
        await self._stamp_pipeline_status(
            document_id,
            PipelineStatus.FAILED,
            {"pipeline_error": message},
            expected_attempt=expected_attempt,
        )

    async def _stamp_if_non_terminal(
        self,
        document_id: str,
        status: PipelineStatus,
        extra: dict | None = None,
        expected_attempt: int | None = None,
    ) -> bool:
        """Stamp ``status`` only when the stored status is still non-terminal.

        The read and the write share one hold of the document lock, so a
        document that reaches a terminal status between them cannot be
        overwritten. Distinct from ``_stamp_pipeline_status``, whose callers
        know the transition they are making; this one is for a caller
        reconciling state it may have raced -- a document it believed pending
        may have settled on its own.

        Returns True when the stamp was written.
        """
        updates: dict = {
            "pipeline_status": status.value,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            updates.update(extra)
        if status in SUCCESSFUL_TERMINAL_PIPELINE_STATUSES:
            updates["pipeline_error"] = None
        async with self._locks.lock(document_id):
            doc = await self._store.get_document(document_id)
            if doc is None or doc.pipeline_status in TERMINAL_PIPELINE_STATUS_VALUES:
                return False
            attempt = (
                expected_attempt
                if expected_attempt is not None
                else doc.processing_coverage.attempt
            )
            return await self._content_store.update_processing_status(document_id, attempt, updates)

    async def stop_worker(self, *, restamp: bool = True) -> None:
        """Cancel and await the drain worker, settling the work it was carrying.

        Safe to call when no worker is running (idempotent). Cancellation
        drops every queued job and interrupts the one in flight, and neither
        stamps a terminal status of its own, so a caller that stopped the
        worker would otherwise leave those documents at a non-terminal status
        with nothing running to advance them. A dropped queued job is released
        from its in-flight claim here; the interrupted one releases its own
        while unwinding. Both are stamped ``abstraction_interrupted`` unless
        ``restamp`` is False -- terminal, so nothing waits on one forever, and
        recoverable, so the next startup re-enqueues it.

        The claim snapshot over-approximates "queued or in flight".
        ``reabstract`` and ``recompute_pipeline`` claim a document before they
        enqueue and await in between -- ``recompute_pipeline`` for the whole
        of Stage 1. An ingest holds its claim from its store write until its
        job is queued, or for its whole run when the caller waits. A stop
        landing in such a window names a document whose owner is still live and
        about to advance it. The cost is a transient wrong status, not a lost
        outcome: the owner's own write follows.
        Narrowing it would mean tracking queued and running job ids apart from
        the claim registry, which buys precision in a window nothing waits on.

        Pass ``restamp=False`` when the documents are about to cease to exist:
        the stamp would be written to a store that is being torn down, and the
        record it leaves would never be read.

        Stamping is best-effort. Callers run this immediately before releasing
        the storage handle, so an error escaping here would leak the pool it
        was about to close; the cause is logged instead.
        """
        task = self._worker_task
        self._worker_task = None
        # Snapshot before cancelling: an interrupted job releases its own claim
        # while unwinding, so a claim read afterwards no longer names it.
        pending = {
            document_id: claim.processing_attempt for document_id, claim in self._inflight.items()
        }
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._drain_abandoned_jobs()
        if not restamp or not pending:
            return
        try:
            await self._restamp_interrupted(pending)
        except Exception:
            logger.exception("abstraction worker: could not settle interrupted work")

    def _drain_abandoned_jobs(self) -> None:
        """Empty the queue of jobs no worker will run, releasing their claims.

        A queued job never enters ``_process_abstraction_job``, so it never
        reaches the ``finally`` that releases its claim. Left in place the
        claim outlives the work it guarded and rejects the next operation on
        that document as already in flight.
        """
        queue = self._abstraction_queue
        if queue is None:
            return
        while True:
            try:
                job = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            queue.task_done()
            self._release_claim(job.document_id)

    async def _restamp_interrupted(self, document_ids: dict[str, int | None]) -> None:
        """Settle each document whose abstraction work was dropped.

        Only documents still non-terminal are stamped: one that finished
        between the snapshot and the cancellation carries a real outcome, and
        replacing it with an interruption would report work that did happen as
        work that did not.

        Each document is settled independently. One that cannot be written --
        its row already gone, its lock held elsewhere -- strands only itself;
        letting it end the pass would make the number of documents settled
        depend on where in the batch the first bad one happened to fall.
        """
        message = (
            "abstraction work was dropped before it completed: the queue draining it was stopped"
        )
        settled = 0
        for document_id in sorted(document_ids):
            try:
                stamped = await self._stamp_if_non_terminal(
                    document_id,
                    PipelineStatus.ABSTRACTION_INTERRUPTED,
                    {"pipeline_error": message},
                    expected_attempt=document_ids[document_id],
                )
            except Exception:
                logger.exception(
                    "abstraction worker: could not settle interrupted document %s",
                    document_id,
                )
                continue
            if stamped:
                settled += 1
        if settled:
            logger.info(
                "abstraction worker stopped: settled %d document(s) as interrupted",
                settled,
            )

    async def recover_incomplete_documents(self) -> int:
        """Re-derive pending abstraction work from pipeline_status and enqueue it.

        Called at process startup (from the FastAPI lifespan, which owns the
        vault lifecycle) so a document left mid-pipeline by a crash is
        recovered rather than stranded. ``abstraction_complete``,
        ``abstraction_skipped`` and ``failed`` are left alone: each records
        an outcome the pipeline actually reached, and skip and failed are
        deliberate operator territory.

        ``abstraction_interrupted`` is the exception among terminal statuses.
        It records only that work was dropped, so re-running it neither repeats
        a decision nor overrides one. Returns the number of documents enqueued.
        """
        documents = await self._store.list_all_documents()
        enqueued = 0
        for doc in documents:
            if doc.pipeline_status not in _RECOVERABLE_STATUSES:
                continue
            # Skip documents a live operation already claimed.
            if self._try_claim(doc.id, "recovery") is not None:
                continue
            try:
                job = await self._requeue_from_checkpoint(doc)
                if job is None:
                    self._release_claim(doc.id)
                    continue
                self._enqueue_abstraction_job(job)
                enqueued += 1
            except BaseException:
                self._release_claim(doc.id)
                raise
        return enqueued

    def infer_source_type(self, source: str) -> SourceType | None:
        """Return the source type whose adapter claims ``source``'s extension.

        Driven by the registered adapters' own ``EXTENSIONS`` declarations
        rather than a separate table, so a vault that registers a subset of
        adapters infers only into the ones it actually has, and a new
        adapter needs no change here.

        Returns ``None`` when no registered adapter claims the extension --
        including for adapters that declare none at all. Callers keep their
        existing "source type could not be resolved" error rather than
        receiving a guess, because routing bytes to the wrong adapter is a
        worse outcome than an explicit failure.
        """
        suffix = Path(source).suffix.lower()
        if not suffix:
            return None
        for source_type, adapter in self._adapters.items():
            extensions = getattr(adapter, "EXTENSIONS", None) or ()
            if any(suffix == ext.lower() for ext in extensions):
                return source_type
        return None

    def _resolve_source_type(self, request: IngestRequest) -> IngestRequest:
        """Return ``request`` with its source type settled: explicit, then extension.

        Resolved here, beneath every request surface and both delivery shapes,
        so an omitted type is inferred on the same terms wherever the ingest
        came from (CAS-ADR-052). ``request.source`` is by now the path the
        bytes are read from -- for a two-phase delivery the staged file, which
        carries the caller's own basename -- so the extension read is that of
        the content actually being ingested. An explicit value is returned
        untouched even when it disagrees with the extension, because the caller
        may know better than the filename does.

        Raises:
            SourceTypeUnresolvedError: the type was omitted and no registered
                adapter claims the extension.
        """
        if request.source_type is not None:
            return request
        inferred = self.infer_source_type(request.source or "")
        if inferred is None:
            raise SourceTypeUnresolvedError(
                Path(request.source or "").suffix.lower() or None,
                sorted(source_type.value for source_type in self._adapters),
                {
                    source_type.value: list(adapter.EXTENSIONS)
                    for source_type, adapter in self._adapters.items()
                },
            )
        return request.model_copy(update={"source_type": inferred})

    def _merge_adapter_config(
        self, source_type: SourceType, request_config: dict | None
    ) -> dict | None:
        """Return adapter config with vault-level base merged with per-request override.

        Looks up the vault's ``adapter_defaults`` entry for ``source_type``.
        If present, it is the base; ``request_config`` overrides on
        collision via recursive merge (request keys override vault keys;
        nested dicts merge key-by-key, e.g. ``heading_style_map``
        accumulates entries from both sources). Returns ``None`` when both
        are absent so adapters that branch on ``config is None`` keep their
        legacy fast path.

        Every path that re-projects a stored document passes the request config
        the document's ingest recorded, so a re-projected source is shaped the
        way it was at ingest while still picking up any change to the vault's
        defaults. A document ingested with no request config has none recorded,
        and re-projects from the vault's defaults alone.
        """
        defaults = self._config.adapter_defaults
        vault_config: dict | None = None
        if isinstance(defaults, dict):
            entry = defaults.get(source_type.value)
            if isinstance(entry, dict):
                vault_config = entry
        # Refuse excessive raw trees before recursive merge or any deep copy.
        discovery_configuration(vault_config)
        discovery_configuration(request_config)
        if vault_config is None and request_config is None:
            return None
        if vault_config is None:
            merged = dict(request_config) if request_config else None
        elif not request_config:
            merged = dict(vault_config)
        else:
            merged = _deep_merge_dicts(vault_config, request_config)
        # This merge runs in the existing pre-retention adapter validation path.
        discovery_configuration(merged)
        return merged

    @cancelled_once
    @observe_operation("ingest")
    async def ingest(
        self,
        request: IngestRequest,
        wait_for_pipeline: bool = True,
        caller_source: str | None = None,
    ) -> IngestResult | IngestPreview:
        """Execute Stage 1 synchronously and run Stages 2-3 sync or async.

        Returns an ``IngestPreview`` instead of an ``IngestResult`` when
        ``request.dry_run`` is set. The two are disjoint by construction:
        a preview describes what a real run would do and never carries a
        document, because no document was made.

        ``caller_source`` is the path the *caller* named, for a caller that put
        something else in ``request.source``. Only one does: a delivery that
        moves the bytes to the server first substitutes the server-side location
        they were staged at. This is the single home for why that matters, and
        the rest of the ingest path refers back here rather than restating it.

        A refused source path is reported back so the caller can act on it, and
        every spelling the service holds by the time a refusal is raised is one
        the caller cannot: joined onto the storage root for a vault-relative
        input, realpath'd for an external one, or replaced outright by a staging
        location for a two-phase delivery. None of those can be matched against
        what the caller sent, none names anything it can go fix, and the last two
        disclose a server-side filesystem layout that a hosted caller has no
        business seeing. So the reported spelling is carried separately from the
        resolved one; it reaches the refusal messages only, and never affects
        where anything is read from or written to. Left unset, ``request.source``
        stands, which is what every caller that names its own file wants.

        Deliberately a parameter rather than a request field: it describes how
        this call was made, not what to ingest, and a caller supplying it
        alongside a different ``source`` on the request contract would be
        expressing a disagreement the contract has no answer for.

        When `wait_for_pipeline` is True (default), Stages 2-3 (embedding,
        abstraction) are awaited inline; memory use is bounded to one
        document at a time across successive calls (BH-068). This is the
        mode the batch ingest service uses to preserve memory discipline
        during bulk runs.

        When `wait_for_pipeline` is False, the document is claimed and
        Stages 2-3 are handed to the vault's abstraction queue, whose
        single worker runs them with bounded retry; the call returns after
        projection, record insertion, metadata application, and the
        supersede lifecycle transition (if requested) have committed.
        This is how every single-document ingest a caller requests runs,
        by :meth:`ingest_from_caller`. The supersede transition runs synchronously
        regardless of this flag (BH-129): the version chain must be
        complete when the call returns.

        Dry run (``request.dry_run``):
        Returns an ``IngestPreview`` and persists nothing. The source is
        located and hashed where it stands but never retained, so no
        projection, indexing or abstraction runs and the vault's import
        area is untouched. The preview reports the resolved doc_type,
        the delivered content hash, the duplicate verdict naming the
        document already holding those bytes, whether the ingest would
        supersede, and the resolved doc_type's declared requirement set
        -- the last on every preview, not only a refusal, so a caller
        need not provoke an error to learn the shape. Two limits follow
        from not projecting and are reported rather than hidden: the
        adapter's own ``tier3_metadata`` extraction cannot be consulted,
        so ``tier3_validated`` is false when the caller supplied no
        payload, a real run that creates a document may still raise
        ``Tier3SchemaViolationError`` for those fields, and a forced dry
        run that changes a document's type may raise it where the real
        run, with those fields, would not; and a source resident in the
        store with no prior document record has no digest to inherit,
        so its hash and duplicate verdict come back null and a force
        pin on it goes unchecked. Every
        validator that runs does so in real-run order and raises the
        real-run error: ``AdapterNotFoundError``,
        ``ExpectedHeadVersionRequiresPredecessorError``,
        ``DocumentNotFoundError``, ``SupersedeTargetNotActiveError``,
        ``ReservedTransitionError``, ``SourceFileNotFoundError``, ``Tier3SchemaViolationError`` and
        ``IdenticalContentSupersedeError`` all reach a dry-run caller.
        ``DuplicateContentError`` is the exception, by design: a
        duplicate is a verdict a preview exists to report, so it comes
        back as ``would_create=false`` rather than as a raise.

        A preview does not exhaust the refusals a real run can raise.
        A forced preview checks the predecessor again and raises
        ``SupersedesEdgeExistsError`` for an existing edge. An edge
        created after that check can still block the real commit.
        Forced reuse checks the expected head before updating the document.
        The lifecycle service then validates the supersede again without
        repeating the token check. If it refuses, the update stands and
        the error names the document and ``recompute_pipeline``.
        Other possible refusals include a
        ``Tier3UniqueConstraintViolation``, which the insert
        transaction raises and which cannot be settled outside it -- a
        preview reporting no collision could still collide before the
        real call arrives; a ``ForceReingestPathMismatchError``, which
        turns on the colliding record's own source path; and a
        ``StaleChainHeadError`` on an ``expected_head_version`` that no
        longer matches the head. A clean preview is not a promise that
        the real run commits.

        Trio-field inheritance on supersede (CAS-ADR-021):
        When ``request.predecessor_id`` is set and the caller omits any
        of ``doc_type``, ``project``, or ``authority_scope`` from
        ``request.metadata``, the omitted fields silently inherit from
        the predecessor's value (when non-None). A caller who wants to
        change one of these trio fields on a supersede must pass the
        new value explicitly in ``metadata``; otherwise the
        predecessor's value carries forward without comment. No error
        is raised either way — inheritance is the documented default,
        override is the opt-in.

        Tier3 uniqueness (CAS-ADR-031):
        Doc types declaring a ``unique`` constraint in their
        ``metadata_schema`` (see
        ``document_types.doc_types[].metadata_schema`` in vault config)
        enforce per-vault uniqueness on the named tier3 field at ingest
        time. Uniqueness is checked in the same database transaction as
        the row insert, so a collision leaves the existing document
        undisturbed and raises ``Tier3UniqueConstraintViolation`` with
        ``doc_type``, ``field``, ``colliding_value``, and
        ``existing_document_id`` in the detail envelope. The check is
        independent of content-hash deduplication: ``request.force=True``
        does NOT override a tier3 uniqueness violation.

        Adapter config is merged, not validated:
        ``request.config`` is deep-merged over the vault's
        ``adapter_defaults`` entry for the resolved source type -- request
        keys win on collision, nested dicts merge key-by-key -- and the
        result is handed to the adapter's projection. Nothing validates
        the merged dict. No adapter declares a config schema and no
        validator runs against one, so a key an adapter does not
        recognize, including a misspelling of one it does, is ignored
        rather than refused: the projection runs with that parameter at
        its default and reports nothing. What an adapter accepts is a
        property of the adapter; the vault's ``adapter_defaults`` entry
        is the nearest thing to a written record of it.

        ``pipeline_status`` terminal-state outcomes (CAS-ADR-021):
        The terminal status a caller ultimately observes on the document
        depends on vault config and runtime outcome.
        ``PipelineStatus.abstraction_complete`` is the happy path:
        projection + indexing + abstraction all succeed and
        ``metadata_confirmed=True`` is set per caller-authoritative
        semantics. ``PipelineStatus.abstraction_skipped`` is the
        deferred-abstraction branch: the vault has
        ``abstraction.enabled=False`` in its config (or the projection
        produced empty text), so Stages 1-2 ran but Stage 3 was
        bypassed. ``PipelineStatus.failed`` is the catch-all for any
        Stage-1/2/3 exception; the document persists with
        ``pipeline_error`` populated. Inspect ``abstraction.enabled``
        in vault config to know which terminal state to expect.

        Returns:
            IngestResult with the document and whether it was newly created.
            When `wait_for_pipeline` is False the document's
            pipeline_status will typically be non-terminal (indexing_in_progress
            or projection_complete); callers wait for a terminal state on the
            document, as a single bounded wait rather than one status read per
            unit of caller work.

        Raises:
            DuplicateContentError: Same content hash exists anywhere in vault
                (BH-018, BH-066), unless force flag set.
            ForceReingestPathMismatchError: ``force=True`` and the content-hash
                match resolves to a document stored at a different
                ``source_path`` than the incoming file, without a ``document_id``
                confirming the intended target. Guards against silently
                overwriting an unrelated byte-identical document. Raised
                before anything is stored.
            SourcePathSharedError: a document made from other bytes names the
                file this one would record: another write took the name first,
                ``source`` is that stored file, or ``force=True`` came without
                the ``document_id`` of a document that already shares its
                file. Nothing is recorded.
            ForceReingestPinMismatchError: ``force=True`` and ``document_id``
                names a document that does not carry the delivered content
                hash, or no document at all. A pin may select any document
                delivered these bytes, never a record holding other bytes.
            ForceReingestRetainedCopyError: ``force=True`` and the delivered
                bytes resolve only to a retained copy: the pinned record
                holds them only as its copy, or, unpinned, no record was
                delivered them and one keeps them as its copy.
            SourceTypeUnresolvedError: ``request.source_type`` is omitted and
                no registered adapter claims the source's extension; raised
                before anything is read or retained, and by a dry run.
            AdapterNotFoundError: No adapter for requested source type.
            AdapterConfigInvalidError: the source adapter refused a value in
                the merged config; raised before the source is retained, and by
                a dry run.
            DocumentNotFoundError: `predecessor_id` does not exist, and
                nothing is created; or the document went missing while the
                call ran: the one a forced re-ingest had selected to reuse,
                and none is created in its place, or a new one removed just
                after it was stored.
            SupersedeTargetNotActiveError: the vault's lifecycle
                transition table does not permit ``supersede`` from the
                predecessor's current state. Which states it does permit
                is the table's to say, and is carried on the error as
                ``allowed_states``.
            ReservedTransitionError: ingest would land in relocated, or a
                predecessor was named and a supersede rule from a document
                state lands there, even in another document type's scope.
            SupersedesEdgeExistsError: an existing edge blocks forced
                re-ingest before the reused row changes. If another writer
                adds the edge between check and commit, the message reports
                the update and names ``recompute_pipeline`` to finish it.
            IdenticalContentSupersedeError: new content matches predecessor.
            SourceFileNotFoundError: ``request.source`` does not resolve to
                a readable source on the vault-source store -- neither on the
                local tree nor in the backing store.
            Tier3UniqueConstraintViolation: ``tier3_metadata`` carried a
                value already in use on a doc_type with a ``unique``
                constraint (CAS-ADR-031). ``force=True`` does
                not override.
            InvalidDocTypeError: ``request.metadata["doc_type"]`` is empty or
                names a value the vault's ``document_types`` vocabulary does not
                declare. Scoped to the caller-named value; the fallback,
                a predecessor's inherited value, and a filename-inferred
                value are each admitted.
            Tier3SchemaViolationError: ``request.tier3_metadata`` failed
                validation against the resolved doc_type's
                ``metadata_schema``, or the doc_type has no
                ``metadata_schema`` declared and a non-empty payload was
                supplied; or a forced re-ingest changes the doc_type and the
                stored typed metadata does not fit the new one. A real run
                judges it with the fields the adapter reads from the
                filename, a dry run without them.
            ProcessingAllowanceUnavailableError: the processing allowance of the
                document a forced re-ingest reuses does not cover this call, as
                the document is when the call writes it. The document's content
                and metadata are unchanged.
            VaultSourceStoreUnavailableError: the vault-source store declined to
                serve a read or a write just now, or other work on the document a
                forced re-ingest reuses was accepted before each of its writes. A
                retry may succeed; in the second case the document's content and
                metadata were not changed.
            VaultMigrationInFlightError: ``migrate_vault`` is running on the
                vault. Raised before anything else, dry runs included.
            ValueError: the request carries a ``transfer_token`` or no
                ``source``. This entry ingests a path already resolved; a
                request naming its delivery goes through
                :meth:`ingest_from_request`, which settles it first.
        """
        if request.transfer_token is not None:
            raise ValueError(
                "ingest takes a resolved source; a request carrying transfer_token "
                "must be delivered through ingest_from_request"
            )
        if request.source is None:
            raise ValueError(
                "ingest takes a resolved source; a request naming no source must be "
                "delivered through ingest_from_request"
            )
        self.refuse_during_migration()
        self._ingests_running += 1
        try:
            # Every write this ingest makes is attributed to the agent the
            # request names, where it names one (CAS-ADR-056).
            with asserted_agent(request.agent):
                async with self._claim_until_queued() as held:
                    try:
                        return await self._ingest(request, wait_for_pipeline, caller_source, held)
                    except BaseException:
                        await _finish_despite_cancellation(
                            self._discard_failed_source(held.retention)
                        )
                        raise
                    finally:
                        held.retention.drop_snapshot()
        finally:
            self._ingests_running -= 1

    async def _discard_failed_source(self, retention: _SourceRetention) -> None:
        vault_id = self._config.vault.id
        try:
            await retention.release()
            if retention.created is None or retention.store is None or retention.root is None:
                return
            path, version = retention.created
            store, root = retention.store, retention.root

            async def remove() -> None:
                try:
                    await run_source_work(
                        lambda: store.remove_created_source(vault_id, root, path, version)
                    )
                except (OSError, SourceRemovalRefused) as exc:
                    if not store.has_local_tree and not isinstance(exc, SourceRemovalRefused):
                        raise
                    # A definite refusal leaves no external operation running.
                    # An uncertain response instead keeps the marker in place.
                    logger.exception(
                        "Could not clean up failed ingest source %s/%s", vault_id, path
                    )

            with store.removal_guard(root):
                await self._store.remove_unheld_source(path, version, remove, retention.resolve)
        except Exception:
            path = retention.created[0] if retention.created else "<reservation>"
            logger.exception("Could not clean up failed ingest source %s/%s", vault_id, path)

    async def ingest_from_request(
        self, request: IngestRequest
    ) -> IngestResult | IngestPreview | UploadRecipe:
        """Ingest a request that names its source by either delivery shape.

        The request-contract entry point: ``request.source`` or
        ``request.transfer_token``, exactly one, settled by
        :meth:`ingest_from_caller`. Every other field of the request carries
        through to the ingest unchanged.

        Raises:
            AmbiguousIngestSourceError: both delivery shapes were supplied.
            MissingIngestSourceError: neither was supplied.
            TransferTokenInvalidError: the token is unknown, expired, spent,
                or scoped to another vault.
            TransferNotStagedError: the token's bytes have not been delivered.
            SourceFileNotFoundError: ``request.source`` does not resolve to a
                readable source.
            Every refusal :meth:`ingest` raises.
        """
        return await self.ingest_from_caller(
            DeliveryDeclaration(
                source=request.source,
                transfer_token=request.transfer_token,
                sha256=request.sha256,
            ),
            lambda path: request.model_copy(update={"source": path, "transfer_token": None}),
            dry_run=request.dry_run,
        )

    async def ingest_from_caller(
        self,
        declaration: DeliveryDeclaration,
        build_request: Callable[[str], IngestRequest],
        *,
        dry_run: bool = False,
    ) -> IngestResult | IngestPreview | UploadRecipe:
        """Apply the caller-local delivery gate, then ingest what it resolves.

        Whether this process can read the caller's filesystem is a property of
        where the two sit, which callers of every request surface share, so the
        gate is applied here rather than by each surface (CAS-ADR-052). An
        absolute caller path this process cannot reach returns an
        ``UploadRecipe`` in place of an ingest; a ``transfer_token`` redeems the
        bytes a recipe's upload leg delivered.

        ``build_request`` turns the resolved, server-readable path into the
        request to ingest. It runs only after the gate has resolved the
        delivery, so a caller that derives anything from the path -- the staged
        file carries the caller's own basename -- derives it from the bytes
        actually being ingested. The path the caller named reaches the refusal
        messages through :meth:`ingest`'s ``caller_source``.

        The call returns once the document is stored, with a requested
        supersession complete and Stages 2-3 handed to the vault's abstraction
        worker. That is decided here, for the same reason the gate is, and no
        surface can ask for anything else: processing can outlast the timeout a
        caller's transport imposes, and a stored document can already be read,
        patched, linked and superseded. The document's ``pipeline_status`` is
        where a later failure, or completion, is reported.

        A dry run reads redeemed bytes without spending the token, so the real
        ingest it previews can still redeem it. A dry run the gate answers with
        a recipe first runs every validator that reads no bytes, so a caller
        can check a request before paying for the byte leg; the recipe names
        the validators that ran. Outside a dry run the recipe comes first,
        since the ingest it defers will run them all. A failure after redemption
        returns the token with its staged bytes, so a retry repeats the ingest
        rather than the upload.

        Raises:
            VaultMigrationInFlightError: ``migrate_vault`` is running on the
                vault. Raised before the gate, so no recipe is minted for an
                ingest that could not complete.
            AmbiguousIngestSourceError: both delivery shapes were supplied.
            MissingIngestSourceError: neither was supplied.
            TransferTokenInvalidError: the token is unknown, expired, spent,
                or scoped to another vault.
            TransferNotStagedError: the token's bytes have not been delivered.
            TransferEndpointNotConfiguredError: a recipe is due but the
                deployment declares no public base URL.
            Every refusal :meth:`ingest` raises.
        """
        self.refuse_during_migration()
        with caller_local_delivery(
            self._config.vault.id, [declaration], consume=not dry_run
        ) as plan:
            if plan.recipe is not None:
                if dry_run:
                    ran = await self.validate_without_bytes(
                        _refuse_unstorable_text(build_request(declaration.source))
                    )
                    (leg,) = plan.recipe.uploads
                    return plan.recipe.model_copy(
                        update={"uploads": [leg.model_copy(update={"dry_run_validated": ran})]}
                    )
                return plan.recipe
            (delivery,) = plan.resolved
            request = _refuse_unstorable_text(build_request(delivery.path))
            result = await self.ingest(
                request,
                wait_for_pipeline=False,
                caller_source=delivery.declared_source,
            )
            if isinstance(result, IngestResult):
                result.warnings.extend(warnings_for("ingest_document", request))
                result.warnings.extend(
                    warning
                    for warning in coverage_warnings("ingest_document", result.document)
                    if warning not in result.warnings
                )
            return result

    async def _validate_without_bytes(
        self, request: IngestRequest
    ) -> tuple[IngestRequest, SourceAdapter, Document | None, list[DryRunValidator]]:
        """Run the ingest validators that read no source bytes, in order.

        Returns the request with its source type settled, the adapter that
        will read it, the supersede predecessor if one was named, and the
        validators that had something to check. Each raises the refusal a
        real ingest would, so a caller hears it before any byte is retained
        -- or, on a dry run the delivery gate answers with a recipe, before
        any byte is sent.
        """
        ran = [DryRunValidator.SOURCE_TYPE]
        request = self._resolve_source_type(request)
        adapter = self._adapters.get(request.source_type)
        if adapter is None:
            raise AdapterNotFoundError(request.source_type)
        ran.append(DryRunValidator.ADAPTER)

        # CAS-ADR-038 Primitive C: expected_head_version is bound to the
        # chain head identified by predecessor_id. Without a predecessor
        # the token has no defined meaning; reject the caller bug loudly
        # rather than silently dropping the parameter.
        if request.expected_head_version is not None:
            if request.predecessor_id is None:
                raise ExpectedHeadVersionRequiresPredecessorError()
            ran.append(DryRunValidator.EXPECTED_HEAD_VERSION)

        # Pre-validate the supersede predecessor BEFORE running projection
        # (BH-121, BH-122, BH-124). Fail-fast keeps pipeline work behind
        # cheap validity checks. The identical-content check happens
        # post-projection, once the new file's hash is known.
        #
        # The predicate is the transition table's, not a literal: the
        # authoritative check under the predecessor lock below asks the
        # table whether `supersede` is legal from the predecessor's state,
        # and a fail-fast that asked a different question would shadow it.
        # A vault that declares supersede from a further state would then
        # get a configured transition this check refused before the table
        # was ever consulted.
        predecessor: Document | None = None
        if request.predecessor_id:
            predecessor = await self._store.get_document(request.predecessor_id)
            if predecessor is None:
                raise DocumentNotFoundError(request.predecessor_id)
            transition = self._transition_table.validate_transition(
                predecessor.lifecycle_status, "supersede", document_scope(predecessor.doc_type)
            )
            if transition is None:
                raise SupersedeTargetNotActiveError(
                    request.predecessor_id,
                    predecessor.lifecycle_status,
                    self._transition_table.states_allowing(
                        "supersede", document_scope(predecessor.doc_type)
                    ),
                )
            validate_relocation_landing(predecessor.lifecycle_status, "supersede", transition[0])
            # Retention precedes the locked re-read. A concurrent writer
            # can change either state or doc_type in between, so a check
            # of just the selected row can orphan a newly retained file.
            # Examine every scope, skipping the pseudo-state excluded by
            # TransitionTable. Report the actual landing first, above.
            for row in self._config.lifecycle.transitions:
                if row.from_state != "(new)" and row.action == "supersede":
                    validate_relocation_landing(row.from_state, row.action, row.to_state)
            ran.append(DryRunValidator.PREDECESSOR)

        # The doc_type vocabulary gate reads only the caller's metadata and
        # the vault configuration, so it belongs above the first
        # irreversible act rather than below it. Left where it first
        # landed -- after retention -- a misspelled doc_type copied the
        # bytes into the import area and then refused, leaving a retained
        # file with no row, which only the opt-in unreferenced file audit finds.
        self._validate_caller_doc_type(request)
        if (request.metadata or {}).get("doc_type"):
            ran.append(DryRunValidator.DOC_TYPE)
        self._validate_ingest_landing_state()
        ran.append(DryRunValidator.LANDING_STATE)
        # A config value the adapter cannot use is refused here, among the checks
        # that read and write nothing, for the reason the relocation guard sits
        # above retention: refused below it, a novel external file would be
        # copied into the vault and then declined, leaving a retained file with
        # no row. Here too a preview reports the refusal the ingest would raise.
        with _refuse_adapter_config(request.source_type):
            adapter.check_config(self._merge_adapter_config(request.source_type, request.config))
        ran.append(DryRunValidator.ADAPTER_CONFIG)
        return request, adapter, predecessor, ran

    async def validate_without_bytes(self, request: IngestRequest) -> list[DryRunValidator]:
        """Check a request whose source has not been delivered, and name the
        checks that ran.

        For a dry run whose source must be uploaded first. Runs every
        validator that reads no bytes against the request as the caller named
        it, raising the refusal a real ingest would. The Tier-3 payload is
        checked against the doc_type the ingest would resolve; a filename
        parse reads only the name the caller gave, which is the name the
        staged upload will carry. The request's own shape was validated when
        it was built, so it heads the list.

        A force re-ingest resolves through the record it reuses, which the
        run finds by the delivered bytes' hash. Before the bytes exist that
        record is found through the ``document_id`` pin, else the declared
        ``sha256``. With neither, and no caller or filename doc_type ranking
        above it, the doc_type cannot be known here, so the Tier-3 check is
        left to the call that delivers the bytes and is not named as run.
        """
        request, _adapter, predecessor, ran = await self._validate_without_bytes(request)
        ran.insert(0, DryRunValidator.REQUEST_SHAPE)
        # A declared digest stands for the bytes, so the record a force
        # re-ingest acts on is resolved from it here exactly as the run
        # resolves it from the delivered hash: a pin naming no document or
        # another document's bytes, and a record holding them only as its
        # retained copy, are refused before the upload. Without a digest the
        # refusal waits for the bytes: it reports the hash the pin failed to
        # match.
        force_target: Document | None = None
        if request.force and request.sha256 is not None:
            force_target = await self._resolve_force_target(request, request.sha256)
            if request.document_id is not None:
                ran.append(DryRunValidator.FORCE_PIN)
        if request.tier3_metadata is not None:
            parsed = (
                self._parse_source_filename(
                    Path(caller_basename(request.source, "upload")), request.source_type
                )
                if request.needs_review
                else None
            )
            reused: Document | None = None
            caller_doc_type = (request.metadata or {}).get("doc_type")
            if request.force and not caller_doc_type and not (parsed and parsed.doc_type):
                if request.sha256 is not None:
                    reused = force_target
                elif request.document_id is not None:
                    reused = await self._store.get_document(request.document_id)
                    if reused is None:
                        # Reached only without a digest, which the refusal
                        # above needs; the run refuses this pin once the
                        # bytes arrive, and there is nothing to resolve.
                        return ran
                else:
                    return ran
            resolved_doc_type = self._resolve_ingest_doc_type(
                request=request, parsed=parsed, predecessor=predecessor, reused=reused
            )
            self._validate_tier3_payload(resolved_doc_type, request.tier3_metadata)
            await require_active_unique_keys(
                self._store, self._config, resolved_doc_type, set_fields(request.tier3_metadata)
            )
            ran.append(DryRunValidator.TIER3_METADATA)
        return ran

    async def _ingest(
        self,
        request: IngestRequest,
        wait_for_pipeline: bool,
        caller_source: str | None,
        held: _HeldClaim,
    ) -> IngestResult | IngestPreview:
        """The body of ``ingest``, run once the call is admitted.

        ``held`` takes its share of the document's claim at the write that
        stores the document. ``ingest`` releases what is not handed to a job.
        """
        request, adapter, predecessor, _ran = await self._validate_without_bytes(request)
        # Admit the exact frozen configuration before source retention or graph
        # mutation. Later stages consume this same snapshot, not mutable defaults.
        with _refuse_adapter_config(request.source_type):
            merged_config = deepcopy(
                self._merge_adapter_config(request.source_type, request.config)
            )
            try:
                ProcessingIdentity.from_effective_configuration(
                    source_hash="sha256:" + "0" * 64,
                    adapter=f"{request.source_type.value}:{adapter.VERSION}",
                    policy="coverage-v1",
                    configuration=merged_config or {},
                    tokenization="unknown",
                )
            except (TypeError, ValueError) as exc:
                raise AdapterConfigError(
                    "effective_configuration",
                    "<configuration omitted: exceeds representation bounds>",
                    str(exc),
                ) from exc

        # A preview stops here, before the source is read into the vault.
        # Everything above is a validator that reads nothing and writes
        # nothing; everything below retains the caller's bytes, which is
        # the first irreversible act of an ingest and the one a preview is
        # asked not to perform.
        if request.dry_run:
            # Under the same refusal translation as the real path, so a source
            # the containment check refuses reaches a dry-run caller as the
            # typed refusal rather than an internal error.
            with _refuse_retention_as(caller_source or request.source):
                return await self._preview_ingest(request, predecessor, caller_source)

        # Resolve the source through the vault-source store, not a raw local
        # Path.exists() gate (CAS-ADR-043). Under a non-filesystem binding the
        # retained bytes live in the backing store and are never mirrored on
        # this process's local tree, so a relative source that names an
        # already-retained document must resolve through the port even when
        # nothing sits at storage_root/<source> on local disk.
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        source_input = Path(request.source)

        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        vault_source_store = resolve_stack_vault_source_store(get_stack_config())
        retention = held.retention
        retention.store, retention.root = vault_source_store, storage_root
        retention.resolve = source_resolver(vault_source_store, storage_root)

        # Hash of the bytes the caller delivered, taken from the local file
        # before it is retained. This is the document's provenance hash: it
        # identifies the content the caller handed over, so a caller holding the
        # original can match it whatever the store did to its copy. It cannot
        # be read back off the store instead -- a binding may
        # rewrite its copy at rest (CAS-ADR-043), and such a rewrite is not
        # reproducible, so the delivered digest is recoverable only here, while
        # the caller's file is still in hand. None when there is no delivered
        # file: a source already resident in the backing store is re-projected,
        # not re-delivered.
        delivered_hash: str | None = None
        # Whether this call actually wrote the source to the store. Only a write
        # can have changed the retained copy, so only a write licenses refreshing
        # the as-stored digest below.
        retained = False
        # Whether the bytes were already on the store and are only being
        # re-projected. The retain phase below has nothing to do on that
        # branch, and the relocation guard reads it to tell "nothing was
        # delivered this call" from "something was, and it did not match".
        resident = False
        # What a refusal names back at the caller. Every path below this point is
        # a location the service resolved or was staged at; this is the one
        # spelling the caller would recognize as its own.
        reported_source = caller_source or request.source

        # Wrapped around the whole resolution rather than at each retain call,
        # so a refusal cannot reach a caller untranslated on one branch while
        # being typed on another -- including a branch added later, which is the
        # part a shared helper could not have covered. The branches differ in how
        # they reach a retain, not in what a refusal means to the caller.

        with _refuse_retention_as(reported_source):
            # Locate and hash first, retain second, with the relocation
            # guard between them. Retention is the first irreversible act
            # of an ingest, so a refusal that depends only on the caller's
            # request and the digest of its own bytes belongs above it --
            # left below, a refused relocation would copy a novel file into
            # the import area and then decline to record it, leaving a
            # retained file with no row. The two
            # sibling digest refusals further down are exempt from that
            # reasoning rather than an argument against it: both mean the
            # bytes are already in the vault, so retention reuses the
            # existing copy and orphans nothing.
            if source_input.is_absolute():
                # External file import: copy the caller's file into the vault,
                # retaining it on the active profile's store (BH-053 through
                # BH-057) so the copy is binding-agnostic.
                if not _is_present(source_input):
                    raise SourceFileNotFoundError(reported_source)
                source_path = source_input.resolve()
                if not vault_source_store.has_local_tree and vault_source_store.keeps_verbatim(
                    source_path.name
                ):
                    # The bytes projected below are then the ones hashed here and
                    # sent to the store, whatever becomes of the caller's file.
                    staging = Path(tempfile.mkdtemp(prefix="sage-delivered-"))
                    retention.snapshot = staging / source_path.name
                delivered_hash = await run_source_work(
                    lambda: _hash_delivered_source(source_path, reported_source, retention.snapshot)
                )
                source_path = retention.snapshot or source_path
            else:
                # Relative source: a vault-relative path into the store. When the
                # bytes are present on the local tree, retain in place / upload as
                # usual; otherwise resolve presence through the port so a
                # backend-resident source (the post-restart cloud condition) is
                # projected rather than rejected as missing.
                source_path = storage_root / request.source
                if "\0" in request.source:
                    raise SourceFileNotFoundError(reported_source)
                retention.confirm = await retention.stack.enter_async_context(
                    self._store.reserve_source_names(
                        [request.source],
                        functools.partial(retention.safe_after_removal, self._config.vault.id),
                        retention.resolve,
                    )
                )
                local_source = self._contained_local_source(
                    vault_source_store, storage_root, request.source, reported_source
                )
                if local_source is not None:
                    source_path = local_source
                    delivered_hash = await run_source_work(
                        lambda: _hash_delivered_source(source_path, reported_source)
                    )
                elif await run_source_work(
                    lambda: vault_source_store.source_exists(
                        self._config.vault.id, storage_root, request.source
                    )
                ):
                    # Normalized rather than stored as given: this is the one
                    # branch that records the caller's string verbatim, and a
                    # path carrying ``.`` or ``..`` segments would be accepted by
                    # the read side while the write-time guard refuses it -- a
                    # record whose own source_path cannot be written back to.
                    # The rule lives beside that guard so the two cannot
                    # drift; this is a refusal of the path rather than by the
                    # store, so it never reaches the binding, and the enclosing
                    # ``_refuse_retention_as`` is what carries it to the
                    # caller-facing code.
                    from sage.vault_source_binding import normalize_vault_relative

                    resident = True
                    vault_relative = normalize_vault_relative(request.source)
                    # Nothing was delivered this call -- the bytes were already
                    # on the store and are only being re-projected. The
                    # provenance of this path was established at the ingest that
                    # put them there, so it is read back from that record rather
                    # than re-derived from the stored copy: a binding that
                    # rewrote its copy at rest holds bytes that no longer hash to
                    # what produced them, and taking the stored digest as
                    # provenance here would silently give the re-projection a
                    # different identity from the document it is re-projecting --
                    # which duplicate detection would then miss, landing a second
                    # document on the same stored file. Absent a record (bytes on
                    # the store that were never ingested) there is no prior
                    # provenance to inherit, and the stored digest stands in, as
                    # it does for any first sight of a file.
                    #
                    # Looked up under both spellings: a record written before the
                    # normalization above stored the caller's string verbatim, so
                    # a dotted path that still resolves on the store would miss
                    # its own provenance under the normalized form alone -- and a
                    # miss here is not an error, it silently falls back to the
                    # stored digest and lands a second document on the same
                    # stored file.
                    by_path = await self._store.find_documents_by_source_paths(
                        [vault_relative, request.source]
                    )
                    delivered_hash = by_path.get(vault_relative) or by_path.get(request.source)
                    if request.force and delivered_hash is not None:
                        await self._refuse_shared_resident(
                            vault_relative, delivered_hash, request.document_id
                        )
                else:
                    raise SourceFileNotFoundError(reported_source)

            self._validate_relocation_provenance(request, delivered_hash, reported_source)
            self._validate_declared_digest(request, delivered_hash, reported_source)
            # Above retention for the reason the relocation guard is: the
            # record a force re-ingest acts on is judged against the digest of
            # the caller's own bytes, and bytes no document holds would
            # otherwise be copied in and then refused, leaving a retained file
            # with no row. Retention then reuses that record's own file. With
            # nothing delivered there is no digest yet and nothing to retain,
            # so the resolution waits for the projection's.
            force_target = (
                await self._resolve_force_target(request, canonicalize_sha256(delivered_hash))
                if delivered_hash is not None
                else None
            )

            # Parse filename per vault config (CAS-ADR-015) only when the caller
            # opts in to review (CAS-ADR-021). Default ingests are caller-
            # authoritative: filename inference does not run and the adapter's
            # ProjectionResult.title remains the title fallback. When
            # needs_review is True, current filename-inference behavior is
            # preserved end-to-end.
            parsed = (
                self._parse_source_filename(source_path, request.source_type)
                if request.needs_review
                else None
            )

            # What the request alone rules out is refused before its bytes are
            # retained, for the reason given above. The later checks stay the
            # authority: this one cannot see metadata the adapter extracts or a
            # write that lands while the source is projected. A forced
            # re-ingest that reuses a document normally reuses its copy too, and
            # is judged against that document, once, further down.
            if not request.force or (delivered_hash is not None and force_target is None):
                if request.tier3_metadata is not None:
                    resolved_dt = self._resolve_ingest_doc_type(
                        request=request, parsed=parsed, predecessor=predecessor
                    )
                    self._validate_tier3_payload(resolved_dt, request.tier3_metadata)
                    await require_active_unique_keys(
                        self._store, self._config, resolved_dt, set_fields(request.tier3_metadata)
                    )
                if predecessor is not None:
                    await self._refuse_stale_head(request, predecessor)

            if resident:
                # Nothing to retain: the bytes are already on the store and
                # this call only re-projects them.
                pass
            elif source_input.is_absolute():
                vault_relative, retained = await self._retain_or_reuse(
                    vault_source_store,
                    storage_root,
                    source_path,
                    delivered_hash,
                    request=request,
                    retention=retention,
                    predecessor=predecessor,
                    force_target=force_target,
                )
            else:
                # Retained without consulting the reuse short-circuit. A
                # relative source names a location the caller chose, not
                # merely bytes to get in, so reusing some other path holding
                # the same content would override that choice -- silently
                # refusing the re-home a caller performs by re-ingesting a
                # moved file from its new path (BH-067), and hiding the
                # different-path collision the force-reingest guard exists to
                # raise. The binding is already the cheap answer here: a
                # source inside the vault is retained in place, with no copy
                # to avoid.
                vault_relative, retained = await self._retain_or_reuse(
                    vault_source_store,
                    storage_root,
                    source_path,
                    delivered_hash,
                    request=request,
                    retention=retention,
                    predecessor=predecessor,
                    force_target=force_target,
                    location_chosen=True,
                )

        # Whether the file projected below is the very file hashed above, and not
        # a copy of it: a file of the vault's own tree, however the caller named it.
        in_place = (
            not resident
            and vault_source_store.has_local_tree
            and (storage_root / vault_relative).resolve() == source_path.resolve()
        )

        # Stage 1: Projection (synchronous). Merge vault-level adapter config
        # with the per-request config; per-request keys override vault keys
        # on collision. The vault's adapter_defaults entry is the authority
        # for adapter behavior across all ingests; the request override is
        # recorded on the document, so a later re-projection of this source
        # shapes its passages the way this call did.
        #
        # A copy the store keeps verbatim, and this call made, was confirmed as it
        # was retained, so the delivered bytes stand in for it. Any other is read
        # back: it may hold something else, and its digest is what gets recorded.
        if (
            retained
            and retention.snapshot is not None
            and vault_source_store.keeps_verbatim(vault_relative)
        ):
            # Under the retained name, which a title or typed metadata may come from.
            retention.snapshot = retention.snapshot.rename(
                retention.snapshot.with_name(Path(vault_relative).name)
            )
            to_project = contextlib.nullcontext(retention.snapshot)
        else:
            to_project = self._project_source(vault_source_store, storage_root, vault_relative)
        async with to_project as project_path:
            with (
                _refuse_unreadable_source(request.source_type, reported_source),
                _translate_projection_failure(project_path, reported_source),
                _refuse_adapter_config(request.source_type),
            ):
                record_package = (
                    retained
                    and not vault_source_store.has_local_tree
                    and request.source_type in copies.OFFICE
                )
                package = (
                    await run_source_work(lambda: copies.compute(project_path))
                    if record_package
                    else None
                )
                reused_doc = force_target if request.force and not retained else None
                projection = await _run_inspected_projection(
                    adapter,
                    project_path,
                    merged_config,
                    source_hash=delivered_hash,
                    retained_doc=reused_doc,
                    evidence_store=None if vault_source_store.has_local_tree else self._store,
                )
                retained_source_size = project_path.stat().st_size
        # Not needed again, and what follows may include a long abstraction.
        retention.drop_snapshot()
        projected_hash = canonicalize_sha256(projection.content_hash)
        if in_place and projected_hash != delivered_hash:
            # No copy was made of it, so only the projection's own read can tell.
            raise SourceDigestMismatchError(
                projected_hash,
                source=reported_source,
                declared_sha256=delivered_hash,
                changed=True,
            )

        # Resolve tier3_metadata with caller-precedence over adapter
        # extraction (CAS-ADR-021). The markdown adapter may surface
        # filename-derived tier3 fields (e.g. ``adr_id`` from
        # ``cas-adr-NNN_*``) via ``ProjectionResult.metadata
        # ["adapter_tier3_metadata"]``; caller-supplied
        # ``request.tier3_metadata`` wins on conflict.
        adapter_tier3 = projection.metadata.get("adapter_tier3_metadata") or None
        final_tier3 = (
            request.tier3_metadata if request.tier3_metadata is not None else adapter_tier3
        )

        # Validate the resolved tier3_metadata against the resolved
        # doc_type's metadata_schema. Done before any side effects (the
        # adapter projection runs above but is read-only on disk). A None
        # validator (doc_type has no metadata_schema declared) is a hard 400
        # per the strict no-loose-mode decision.
        #
        # A force re-ingest waits until the record it reuses is known,
        # below: that record's own doc_type is a rung of the chain, and
        # validating without it would check the payload against a doc_type
        # the write never carries.
        if final_tier3 is not None and not request.force:
            resolved_dt = self._resolve_ingest_doc_type(
                request=request, parsed=parsed, predecessor=predecessor
            )
            self._validate_tier3_payload(resolved_dt, final_tier3)
            await require_active_unique_keys(
                self._store, self._config, resolved_dt, set_fields(final_tier3)
            )

        # Resolve title with precedence: caller > filename parse > adapter.
        # The adapter's ProjectionResult.title is a content-extraction
        # candidate and loses to filename-parsed title when the vault has
        # declared a filename convention (ME-003). When no filename pattern
        # is configured, the adapter title is preserved (ME-004).
        caller_title = (request.metadata or {}).get("title") if request.metadata else None
        resolved_title = (
            caller_title or (parsed.title if parsed and parsed.title else None) or projection.title
        )

        # Canonicalize the adapter-computed content hash before it is used.
        # Adapters emit raw hex from hashlib.sha256(...).hexdigest(), and
        # ProjectionResult.content_hash is a plain str, so nothing upstream
        # constrains its spelling. The identical-content comparison and the
        # dedup lookup below are exact-string matches against canonically
        # stored values, and both run before this value crosses the
        # typed-alias boundary -- so a non-canonical spelling here would miss
        # silently (a duplicate document) rather than raise.
        # Idempotent: an already-canonical hash passes through unchanged.
        #
        # Two hashes, two jobs. The adapter hashed whatever bytes it was handed:
        # the retained copy's, read through the vault-source port, or delivered
        # bytes that copy was confirmed to hold. Either way this is the
        # *retained* copy's digest, which is what the integrity audit must later
        # compare a re-read against. Provenance is the digest of what the caller
        # delivered, captured before retention; the two differ only where a
        # binding rewrites its copy at rest (CAS-ADR-043). With nothing delivered
        # this ingest -- a source already resident in the store, re-projected --
        # there is no separate provenance to record and the retained digest
        # stands for both.
        stored_hash = canonicalize_sha256(projection.content_hash)
        provenance_hash = delivered_hash or stored_hash

        # Supersede identical-content check (BH-123). Fires before the
        # generic duplicate-detection path so the caller gets a distinct
        # error code signalling "no-op edit" rather than "already ingested
        # somewhere in the vault". Only applies when a supersede target
        # was provided and its hash matches the new file's hash.
        if predecessor is not None and _carries_hash(predecessor, provenance_hash):
            raise IdenticalContentSupersedeError(predecessor.id, provenance_hash)

        # Duplicate detection (BH-018, BH-019, BH-066, BH-067). Several
        # documents may carry the hash, so the lookup states which one
        # represents it: a version a supersession has not retired outranks one
        # it has. Being sent to a retired predecessor as the reason an ingest
        # was refused reads as a defect in the engine rather than as a
        # duplicate.
        hash_matches = await self._store.find_documents_by_hashes(
            [provenance_hash],
            prefer_lifecycle_statuses=self._config.lifecycle.supersession_surviving_states(),
        )

        now = datetime.now(timezone.utc)

        source_modified_at_str = projection.metadata.get("source_modified_at")
        source_modified_at = (
            datetime.fromisoformat(source_modified_at_str) if source_modified_at_str else None
        )

        if hash_matches and not request.force:
            # Hash-only check: identical content already in vault (BH-066)
            raise await self._duplicate_content(hash_matches[provenance_hash], provenance_hash)

        # Branch detection: force-reingest reuses an existing record;
        # otherwise this is a new-doc insert (with or without predecessor).
        reused: tuple[Document, ProcessingIdentity] | None = None
        # The record a force re-ingest acts on was resolved above retention
        # when bytes were delivered, and is resolved here otherwise, before
        # any branch can fall back to a record the caller did not name. A
        # holder that appeared since the earlier resolution found none is
        # resolved again rather than taken from the lookup, so it is held to
        # the same rules: a record keeping these bytes only as its copy is
        # refused here too.
        if delivered_hash is None or (hash_matches and request.force and force_target is None):
            force_target = await self._resolve_force_target(request, provenance_hash)
        # The writer this call is attributed to: the
        # authenticated principal where the request carries one, otherwise the
        # caller's created_by, otherwise the vault owner.
        writer, attribution_warnings = attributed_writer(
            request.created_by, self._config.vault.owner
        )
        warnings = list(attribution_warnings)

        # A pin names one record, so losing it is refused and never creates another.
        if force_target is not None and (hash_matches or request.document_id is not None):
            # Check what can be refused before changing the reused document.
            # The token applies to this check only. The ordinary lifecycle
            # operation below acquires the same non-reentrant lock itself.
            if predecessor is not None and self._lifecycle_service is not None:
                async with self._locks.lock(predecessor.id):
                    fresh_pred = await self._store.get_document(predecessor.id)
                    if fresh_pred is None:
                        raise DocumentNotFoundError(predecessor.id)
                    await self._refuse_stale_head(request, fresh_pred)
                    await self._prepare_forced_supersede(
                        fresh_pred, force_target.id, provenance_hash, modified_by=writer
                    )

            reused = await self._write_reused_document(
                request,
                force_target.id,
                projection,
                held,
                vault_relative=vault_relative,
                provenance_hash=provenance_hash,
                stored_hash=stored_hash if retained else None,
                parsed=parsed,
                resolved_title=resolved_title,
                predecessor=predecessor,
                adapter_tier3=adapter_tier3,
                merged_config=merged_config,
                source_modified_at=source_modified_at,
                writer=writer,
                now=now,
            )

        if reused is not None:
            doc, identity = reused
            is_new = False

            if predecessor is not None and self._lifecycle_service is not None:
                try:
                    await self._lifecycle_service._set_lifecycle(
                        predecessor.id,
                        SetLifecycleRequest(action="supersede", successor_id=doc.id),
                        modified_by=writer,
                        index_warnings=warnings,
                    )
                except SAGEError as exc:
                    # Retain the ingest error vocabulary and the lifecycle
                    # service's typed details. Only late refusals need recovery.
                    refusal = exc
                    if isinstance(exc, InvalidLifecycleTransitionError):
                        refusal = SupersedeTargetNotActiveError(
                            predecessor.id,
                            exc.detail["current_state"],
                            self._transition_table.states_allowing(
                                "supersede", document_scope(predecessor.doc_type)
                            ),
                        )
                    if (
                        isinstance(exc, DocumentNotFoundError)
                        and exc.detail["document_id"] == doc.id
                    ):
                        refusal.message += (
                            ". The updated document is gone. recompute_pipeline cannot run on it."
                        )
                    else:
                        if not refusal.message.endswith((".", "!", "?")):
                            refusal.message += "."
                        refusal.message += (
                            f" Document {doc.id} was updated before this refusal."
                            " If it still exists, run recompute_pipeline on it."
                        )
                    refusal.args = (refusal.message,)
                    if refusal is exc:
                        raise
                    raise refusal from exc
        else:
            # The force re-ingest's tier3 validation, deferred from above until
            # it was known that no record is reused.
            if final_tier3 is not None and request.force:
                resolved_dt = self._resolve_ingest_doc_type(
                    request=request, parsed=parsed, predecessor=predecessor
                )
                self._validate_tier3_payload(resolved_dt, final_tier3)
                await require_active_unique_keys(
                    self._store, self._config, resolved_dt, set_fields(final_tier3)
                )
            # Composed before the insert so that no partly described document
            # is ever stored.
            field_updates = self._compute_metadata_field_updates(
                baseline={},
                parsed=parsed,
                caller_metadata=request.metadata,
                predecessor=predecessor,
                adapter_tags=list(projection.metadata.get("adapter_tags") or []),
                adapter_tag_prefixes=list(projection.metadata.get("adapter_tag_prefixes") or []),
                needs_review=request.needs_review,
                source_modified_at=source_modified_at,
                vault_timezone=self._config.vault.timezone,
            )
            # New document. When a predecessor is being superseded the
            # doc insert + predecessor lifecycle flip + supersedes edge
            # commit as a single database transaction (BH-136). This
            # eliminates the orphan class where a successor record exists
            # but the predecessor was never archived. Without a
            # predecessor it is a single-row insert. The pre-merged
            # field_updates carry the full metadata into the atomic
            # insert.
            created_by = writer
            doc_id = generate_document_id(vault_relative, now.isoformat(), resolved_title)
            base = dict(
                id=doc_id,
                title=resolved_title,
                source_type=request.source_type,
                source_path=vault_relative,
                lifecycle_status=self._transition_table.ingest_landing_state(),
                source_content_hash=provenance_hash,
                stored_content_hash=stored_hash,
                adapter_version=projection.adapter_version,
                created_by=created_by,
                created_by_name=writer_name(created_by),
                created_at=now,
                **provenance_fields("created"),
                **modifier_fields(created_by),
                updated_at=now,
                projected_at=now,
                source_modified_at=source_modified_at,
                pipeline_status=PipelineStatus.PROJECTION_COMPLETE,
                tier3_metadata=final_tier3,
                adapter_config=request.config or None,
                relocated_from=request.relocated_from,
            )
            # Intrinsic properties are system-populated (CAS-ADR-061): applied
            # after the caller's fields, which have no way to name them.
            doc = Document(
                **{**base, **field_updates, "media_properties": projection.media_properties}
            )
            self._split_for_type(projection, doc.doc_type)
            identity = self._coverage_identity(doc, merged_config)
            # New admission stores its first fence in the same INSERT as the
            # checkpoint/status. Keep this own token across all later awaits.
            doc = doc.model_copy(
                update={
                    "processing_coverage": doc.processing_coverage.model_copy(update={"attempt": 1})
                }
            )
            self._take_claim(held, doc.id, "ingest", allow_join=True)
            if predecessor is not None and self._lifecycle_service is not None:
                # CAS-ADR-038 Primitive C: serialize same-predecessor
                # supersedes under a per-predecessor lock so the fresh
                # re-read + expected_head_version check + atomic insert
                # form one critical section. Without the lock, two
                # parallel supersedes could each pass the pre-validation
                # and both reach insert_with_supersede_atomic on the
                # still-active predecessor, forking the supersedes chain
                # into a tree and violating CAS-ADR-023's linear-chain
                # invariant.
                async with (
                    self._locks.lock(predecessor.id),
                    index_follows_a_cancelled_change(
                        self._store, self._content_store, predecessor.id
                    ),
                ):
                    # Re-read the predecessor inside the lock to catch a
                    # concurrent archive (or version bump) that happened
                    # after pre-validation. prepare_supersede consults
                    # the transition table without writing.
                    fresh_pred = await self._store.get_document(predecessor.id)
                    if fresh_pred is None:
                        raise DocumentNotFoundError(predecessor.id)
                    # Optimistic-concurrency check (Primitive C). Only
                    # fires when the caller opts in; omission preserves
                    # the pre-Primitive-C contract (with the side-benefit
                    # that the lock above still prevents silent forks).
                    await self._refuse_stale_head(request, fresh_pred)
                    transition = self._lifecycle_service.prepare_supersede(
                        fresh_pred, doc.id, modified_by=writer
                    )
                    held.before, held.admitting = 0, True
                    try:
                        doc, _updated_pred = await self._store.insert_with_supersede_atomic(
                            doc,
                            fresh_pred.id,
                            transition.predecessor_updates,
                            transition.edge,
                            processing_stage="indexing",
                            refuse_duplicate=not request.force,
                            refuse_shared_path=True,
                            confirm_source=held.retention.confirm,
                        )
                    except ContentAlreadyHeld as exc:
                        raise await self._late_duplicate(exc) from exc
                    except SourcePathHeld as exc:
                        raise _path_taken(exc) from exc
                    except EdgeEndpointMissing as exc:
                        raise DocumentNotFoundError(exc.document_id) from exc
                    except Tier3UniqueViolation as exc:
                        raise Tier3UniqueConstraintViolation(
                            doc_type=exc.doc_type,
                            field=exc.field,
                            colliding_value=exc.colliding_value,
                            existing_document_id=exc.existing_document_id,
                        ) from exc
                    self._record_admission(held, doc.processing_coverage.attempt)
                    # Sync the predecessor's new lifecycle_status to its
                    # chunks. insert_with_supersede_atomic commits the flip
                    # directly in SQL (BH-136 atomicity), bypassing
                    # LifecycleService._set_lifecycle's chunk-sync hook.
                    # pre-filter pushdown requires the chunk-level
                    # lifecycle_status column to stay aligned with the
                    # document's current state.
                    new_pred_lifecycle = transition.predecessor_updates.get("lifecycle_status")
                    if new_pred_lifecycle is not None:
                        warnings += await settle_search_index(
                            self._content_store.update_chunk_metadata(
                                fresh_pred.id, {"lifecycle_status": new_pred_lifecycle}
                            ),
                            fresh_pred.id,
                        )
            else:
                held.before, held.admitting = 0, True
                try:
                    await self._store.insert_document(
                        doc,
                        processing_stage="indexing",
                        refuse_duplicate=not request.force,
                        refuse_shared_path=True,
                        confirm_source=held.retention.confirm,
                    )
                except ContentAlreadyHeld as exc:
                    raise await self._late_duplicate(exc) from exc
                except SourcePathHeld as exc:
                    raise _path_taken(exc) from exc
                except Tier3UniqueViolation as exc:
                    raise Tier3UniqueConstraintViolation(
                        doc_type=exc.doc_type,
                        field=exc.field,
                        colliding_value=exc.colliding_value,
                        existing_document_id=exc.existing_document_id,
                    ) from exc
                self._record_admission(held, doc.processing_coverage.attempt)
            is_new = True

        retention.created = None
        await retention.release()
        if record_package:
            await copies.record(self._store, doc.id, stored_hash, package)
        admitted_attempt = doc.processing_coverage.attempt
        retention_warnings: list[str] = []
        if retained or is_new:
            try:
                # Refused when the attempt has moved, which the read below shows.
                await self._content_store.publish_processing(
                    doc.id,
                    admitted_attempt,
                    {
                        "source_retention": CoverageDimension(
                            scope="complete",
                            identity=identity,
                            unknown_remainder=False,
                            counts=[
                                {
                                    "unit": "bytes",
                                    "observed": retained_source_size,
                                    "represented": retained_source_size,
                                    "total": retained_source_size,
                                }
                            ],
                        ),
                    },
                )
            except Exception:
                logger.warning(
                    "source retention was not recorded for document %s", doc.id, exc_info=True
                )
                retention_warnings.append(
                    f"Document {doc.id} is stored and will be processed, but the record that its "
                    "source was retained could not be confirmed; its processing_coverage may "
                    "report source_retention as unknown."
                )
        current = await self._store.get_document(doc.id)
        if current is None:
            raise DocumentNotFoundError(doc.id)
        doc = current
        # An edit leaves the document interrupted with no owner, and the job below
        # resumes it. Under any other status newer work has it and will finish it.
        if (
            doc.processing_coverage.attempt != admitted_attempt
            and doc.pipeline_status != PipelineStatus.ABSTRACTION_INTERRUPTED
        ):
            logger.info("processing attempt superseded for document %s", doc.id)
            return IngestResult(document=doc, is_new=is_new, warnings=warnings)
        warnings += retention_warnings

        # The supersede lifecycle transition was bundled into the same
        # database transaction as the new-document insert above (BH-129,
        # BH-136). The version chain is therefore complete here for both
        # the new-document and force-reingest branches.

        # Stages 2-3 (indexing, abstraction) run sync or async per the
        # caller's wait_for_pipeline choice (BH-026, BH-130). Sequential
        # execution (wait_for_pipeline=True) caps peak memory at one
        # document's embeddings and abstraction context -- the bulk ingest
        # path -- and keeps fail-fast semantics. Fire-and-forget
        # (wait_for_pipeline=False) hands Stage 2-3 to the abstraction queue:
        # a single worker drains it one job at a time with bounded retry, and
        # durability comes from the graph store's pipeline_status, re-derived
        # on startup by recover_incomplete_documents.
        if wait_for_pipeline:
            await self._run_background_pipeline(
                doc.id, projection, doc.doc_type, attempt=admitted_attempt, held=held
            )
            doc = await self._store.get_document(doc.id) or doc
        else:
            self._hand_over(
                held,
                _AbstractionJob(
                    document_id=doc.id,
                    projection=projection,
                    doc_type=doc.doc_type,
                    processing_attempt=admitted_attempt,
                ),
            )

        return IngestResult(document=doc, is_new=is_new, warnings=warnings)

    async def _duplicate_content(
        self, existing_id: str, content_hash: str
    ) -> DuplicateContentError:
        """The refusal of bytes that ``existing_id`` already holds."""
        existing = await self._store.get_document(existing_id)
        # The lookup answers on either digest; the refusal says which, so
        # a caller can tell a downloaded retained copy from a re-delivered
        # original. Read only on this refusal path.
        matched_field = (
            "stored_content_hash"
            if existing is not None and existing.source_content_hash != content_hash
            else "source_content_hash"
        )
        return DuplicateContentError(existing_id, content_hash, matched_field)

    async def _late_duplicate(self, held: ContentAlreadyHeld) -> DuplicateContentError:
        """The refusal of an insert that found its content held.

        Looks the holder up as a later call would, so both name the same one.
        A holder purged in between is named as the store saw it.
        """
        matches = await self._store.find_documents_by_hashes(
            [held.content_hash],
            prefer_lifecycle_statuses=self._config.lifecycle.supersession_surviving_states(),
        )
        if held.content_hash in matches:
            return await self._duplicate_content(matches[held.content_hash], held.content_hash)
        return DuplicateContentError(
            held.existing_document_id, held.content_hash, held.matched_hash_field
        )

    async def _refuse_stale_head(self, request: IngestRequest, predecessor: Document) -> None:
        """Refuse a supersede whose ``expected_head_version`` no longer matches."""
        token = request.expected_head_version
        if token is None or predecessor.version_token == token:
            return
        head = await self._stale_chain_head(predecessor)
        raise StaleChainHeadError(
            predecessor_id=predecessor.id,
            expected_head_version=token,
            current_head_id=head.id,
            current_head_version=head.version_token,
        )

    async def _stale_chain_head(self, predecessor: Document) -> Document:
        """The chain head a stale supersede of ``predecessor`` should name.

        A version mismatch has two causes: a write to the predecessor,
        which leaves it the head, or a supersede that has archived it. The
        head reachable forward is named either way, so the caller can
        supersede it next. A walk that finds no single head (a fork or a
        cycle, which the linear-chain invariant of CAS-ADR-023 excludes)
        names the predecessor rather than choosing between branches.
        """
        heads = await supersedes_heads(self._store, predecessor.id)
        if len(heads) != 1 or heads[0] == predecessor.id:
            return predecessor
        head = await self._store.get_document(heads[0])
        return head if head is not None else predecessor

    async def _prepare_forced_supersede(
        self,
        predecessor: Document,
        successor_id: str,
        provenance_hash: str,
        *,
        modified_by: str | None,
    ) -> None:
        """Check a reused successor against a freshly read predecessor without writing.

        The answer is one of stored state. An overlapping request can still close a
        loop, or supersede the predecessor, before the supersession is written.
        """
        if predecessor.id == successor_id:
            raise IdenticalContentSupersedeError(predecessor.id, provenance_hash)
        self._lifecycle_service.prepare_supersede(
            predecessor, successor_id, modified_by=modified_by
        )
        existing = await self._store.find_edge_by_natural_key(
            successor_id, predecessor.id, "supersedes"
        )
        if existing is not None:
            raise SupersedesEdgeExistsError(
                predecessor.id, successor_id, existing.id, predecessor.lifecycle_status
            )
        await refuse_supersession_cycle(self._store, predecessor.id, successor_id)

    async def _write_reused_document(
        self,
        request: IngestRequest,
        document_id: str,
        projection: ProjectionResult,
        held: _HeldClaim,
        *,
        vault_relative: str,
        provenance_hash: str,
        stored_hash: str | None,
        parsed: ParsedMetadata | None,
        resolved_title: str | None,
        predecessor: Document | None,
        adapter_tier3: dict | None,
        merged_config: dict | None,
        source_modified_at: datetime | None,
        writer: str | None,
        now: datetime,
    ) -> tuple[Document, ProcessingIdentity] | None:
        """Write a forced re-ingest onto the document it reuses.

        The request is checked against the row it replaces, under the document's
        lock, and the write lands only if the attempt and the status are those
        the allowance was checked at. Otherwise other work was accepted
        meanwhile and everything is checked again. The lock covers a read, the
        check and the write; nothing that reads the source store, projects or
        records an allowance runs inside it.

        ``stored_hash`` is None when this call retained no bytes.

        Returns:
            The written document and the identity its coverage is recorded
            under, or None when there is no document left to reuse and the
            caller neither pinned one nor names a predecessor.
        """
        must_exist = request.document_id is not None or (
            predecessor is not None and self._lifecycle_service is not None
        )
        reason: str | None = None
        for _ in range(_ADMISSION_CHECKS):
            checked = await self._store.get_document(document_id)
            if checked is None:
                if must_exist:
                    raise DocumentNotFoundError(document_id)
                return None
            # Once read, a document that goes missing was removed under the call.
            must_exist = True
            compose = functools.partial(
                self._compose_reuse,
                request,
                projection,
                vault_relative=vault_relative,
                provenance_hash=provenance_hash,
                parsed=parsed,
                predecessor=predecessor,
                adapter_tier3=adapter_tier3,
                source_modified_at=source_modified_at,
            )
            retyped = (await compose(checked)).get("doc_type", checked.doc_type)
            self._split_for_type(projection, retyped)
            if reason is None:
                # One reason for the whole call, so checking again opens nothing
                # more. The attempt tells a config set again later from a retry.
                reason = (
                    f"forced ingest of {checked.source_content_hash} under config "
                    f"{canonical_configuration_hash(request.config or {})} after attempt "
                    f"{checked.processing_coverage.attempt}"
                )
            if (
                (request.config or None) != checked.adapter_config
                and self._config_changes_effect(checked, projection)
            ) or (
                retyped != checked.doc_type
                and projection.split_paragraphs
                != paragraphs_were_split(checked.processing_coverage)
            ):
                # Naming another configuration for this document, or a type whose
                # paragraphs are split otherwise, is the decision to process it
                # again. An adapter upgrade alone is not, nor is another spelling
                # of the configuration it already has, nor a type's changed setting.
                await self._open_allowances(document_id, reason)
            try:
                await self._refuse_uncovered_indexing(checked, projection, written_hash=stored_hash)
            except ProcessingAllowanceUnavailableError:
                # A row that is gone reads as an allowance for another scope.
                if await self._store.get_document(document_id) is None:
                    raise DocumentNotFoundError(document_id) from None
                raise
            async with self._locks.lock(document_id):
                current = await self._store.get_document(document_id)
                if current is None:
                    raise DocumentNotFoundError(document_id)
                attempt = checked.processing_coverage.attempt
                if (current.processing_coverage.attempt, current.pipeline_status) != (
                    attempt,
                    checked.pipeline_status,
                ):
                    continue
                field_updates = await compose(current)
                if (
                    self._splits(projection, field_updates.get("doc_type", current.doc_type))
                    != projection.split_paragraphs
                ):
                    # Given another type since, for which nothing was checked.
                    continue
                updates: dict[str, object] = {
                    "pipeline_status": PipelineStatus.PROJECTION_COMPLETE.value,
                    "pipeline_error": None,
                    "projected_at": now.isoformat(),
                    "adapter_version": projection.adapter_version,
                    # The waits before this write may have outlasted another edit.
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "source_modified_at": projection.metadata.get("source_modified_at"),
                    # Replaced rather than kept: the passages about to be written
                    # are shaped by this call's config, and by nothing else.
                    "adapter_config": request.config or None,
                    **modifier_fields(writer),
                }
                if stored_hash is not None:
                    # source_content_hash is left as it is: it records what was
                    # delivered at the original ingest, and a re-delivered retained
                    # copy is not that -- but this call wrote the source again, and
                    # a binding that rewrites its copy at rest produced a fresh one,
                    # so the as-stored digest is taken from this projection. Skipped
                    # when nothing was written: re-recording a digest for bytes this
                    # call did not store would silently adopt an out-of-band change
                    # as the expected state -- exactly the drift the integrity audit
                    # exists to report.
                    updates["stored_content_hash"] = stored_hash
                    if request.source_type in copies.OFFICE:
                        updates["retained_package"] = None
                updates.update(field_updates)
                # System-populated from the bytes just projected (CAS-ADR-061), and
                # written even when null, so a re-ingest never keeps a record that
                # describes the previous source.
                updates["media_properties"] = projection.media_properties
                # A force-reingest that names where the document came from is
                # restating that fact. Absent from the call, the stored pointer
                # stands -- an ordinary re-ingest of a relocated document is not an
                # undo of the move.
                if request.relocated_from is not None:
                    updates["relocated_from"] = request.relocated_from
                # When the filename contributed, the title follows it, in case the
                # filename changed between ingestions.
                if parsed is not None and resolved_title:
                    updates["title"] = resolved_title
                # A different path is reached only when the caller confirmed this
                # record via document_id (BH-067).
                if vault_relative != current.source_path:
                    updates["source_path"] = vault_relative
                identity = self._coverage_identity(
                    current.model_copy(update={"adapter_version": projection.adapter_version}),
                    merged_config,
                )
                # Joins work already queued or running for the document. This write
                # raises the attempt, so what that work still holds is refused.
                self._take_claim(held, document_id, "ingest", allow_join=True)
                held.before, held.admitting = attempt, True
                try:
                    doc = await self._store.update_document(
                        document_id,
                        updates,
                        processing_stage="indexing",
                        expected_processing_attempt=attempt,
                        expected_pipeline_status=checked.pipeline_status.value,
                        refuse_shared_path=True,
                        confirm_source=held.retention.confirm,
                    )
                except SourcePathHeld as exc:
                    raise _path_taken(exc, document_id) from exc
                except Tier3UniqueViolation as exc:
                    raise Tier3UniqueConstraintViolation(
                        doc_type=exc.doc_type,
                        field=exc.field,
                        colliding_value=exc.colliding_value,
                        existing_document_id=exc.existing_document_id,
                    ) from exc
                if doc is None:
                    held.admitting = False
                    continue
                self._record_admission(held, doc.processing_coverage.attempt)
                return doc, identity
        last = await self._store.get_document(document_id)
        if last is None:
            raise DocumentNotFoundError(document_id)
        raise VaultSourceStoreUnavailableError(
            last.source_path, "update a document that other work kept changing"
        )

    async def _compose_reuse(
        self,
        request: IngestRequest,
        projection: ProjectionResult,
        current: Document,
        *,
        vault_relative: str,
        provenance_hash: str,
        parsed: ParsedMetadata | None,
        predecessor: Document | None,
        adapter_tier3: dict | None,
        source_modified_at: datetime | None,
    ) -> dict:
        """The metadata a forced re-ingest writes on ``current``, or its refusal."""
        # Cross-document collision guard: force-reingest keys its target by
        # content hash alone, so a hash match stored at a *different* path
        # may be an unrelated document that merely shares content bytes.
        # Overwriting it would silently discard that document's identity
        # (source_path, and title when filename inference contributed it).
        # Refuse unless the caller confirmed this record via document_id.
        # Same-path re-ingest (BH-019) never trips this.
        if current.source_path != vault_relative and request.document_id != current.id:
            raise ForceReingestPathMismatchError(
                resolved_id=current.id,
                resolved_source_path=current.source_path,
                incoming_source_path=vault_relative,
                content_hash=provenance_hash,
            )
        tier3 = await self._resolve_reused_tier3(
            request,
            current,
            self._resolve_ingest_doc_type(
                request=request, parsed=parsed, predecessor=predecessor, reused=current
            ),
            adapter_tier3,
        )
        field_updates = self._compute_metadata_field_updates(
            baseline=current.model_dump(),
            parsed=parsed,
            caller_metadata=request.metadata,
            predecessor=predecessor,
            adapter_tags=list(projection.metadata.get("adapter_tags") or []),
            adapter_tag_prefixes=list(projection.metadata.get("adapter_tag_prefixes") or []),
            needs_review=request.needs_review,
            source_modified_at=source_modified_at,
            vault_timezone=self._config.vault.timezone,
        )
        self._refuse_retype_out_of_scope(current, field_updates.get("doc_type", current.doc_type))
        # Absent, the stored typed metadata stands.
        if tier3 is not None:
            field_updates["tier3_metadata"] = tier3
        return field_updates

    async def _resolve_reused_tier3(
        self,
        request: IngestRequest,
        current: Document,
        doc_type: str,
        adapter_tier3: dict | None,
    ) -> dict | None:
        """The typed metadata a forced re-ingest writes on ``current``; None leaves it.

        A caller's payload replaces the stored one. Otherwise the stored payload
        stands. The adapter's fields fill only what it lacks, and are left out
        when the result does not fit the type. A stored payload is checked only
        when the document changes type.
        """
        if request.tier3_metadata is not None:
            self._validate_tier3_payload(doc_type, request.tier3_metadata)
            await require_active_unique_keys(
                self._store, self._config, doc_type, set_fields(request.tier3_metadata)
            )
            return request.tier3_metadata
        stored = current.tier3_metadata or {}
        filled = {**(adapter_tier3 or {}), **stored}
        payload: dict | None = None
        if filled != stored:
            with contextlib.suppress(Tier3SchemaViolationError):
                self._validate_tier3_payload(doc_type, filled)
                payload = filled
        if stored and doc_type != current.doc_type:
            if payload is None:
                self._validate_tier3_payload(doc_type, stored)
            governed = payload or stored
        else:
            governed = {k: v for k, v in (payload or {}).items() if k not in stored}
        await require_active_unique_keys(self._store, self._config, doc_type, set_fields(governed))
        return payload

    async def _preview_ingest(
        self,
        request: IngestRequest,
        predecessor: Document | None,
        caller_source: str | None,
    ) -> IngestPreview:
        """Report what a real ingest would do, without reading the source in.

        Reached only from ``ingest`` under ``dry_run``, after the adapter,
        the ``expected_head_version`` guard and the predecessor's
        transition-table check have already run and raised. What is left
        to settle is everything that depends on the caller's bytes or on
        the vault's document-type declarations, and none of that needs
        the bytes to be retained first.

        The source is located and hashed where it stands. It is not
        retained, which is why no projection runs: projection reads
        through the vault-source port, off the retained copy, so a
        preview that wanted a projection would have to write one in
        first. Two consequences follow and are reported rather than
        hidden. The adapter's own ``tier3_metadata`` extraction cannot be
        consulted, so a caller that supplied no payload gets
        ``tier3_validated=False``. And a source already resident in the
        store that carries no prior document record has no delivered
        digest to inherit and none to compute, so its hash and duplicate
        verdict come back null rather than guessed.
        """
        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        source_input = Path(request.source)
        vault_source_store = resolve_stack_vault_source_store(get_stack_config())
        reported_source = caller_source or request.source

        # Locate and hash in the same three-branch order the real path
        # resolves in, minus every retain. Divergence here would make the
        # preview answer for a source the real run would not have found.
        source_path: Path | None = None
        delivered_hash: str | None = None
        if source_input.is_absolute():
            if not _is_present(source_input):
                raise SourceFileNotFoundError(reported_source)
            source_path = source_input.resolve()
            delivered_hash = await run_source_work(
                lambda: _hash_delivered_source(source_path, reported_source)
            )
        else:
            local_candidate = self._contained_local_source(
                vault_source_store, storage_root, request.source, reported_source
            )
            if local_candidate is not None:
                source_path = local_candidate
                delivered_hash = await run_source_work(
                    lambda: _hash_delivered_source(source_path, reported_source)
                )
            elif await run_source_work(
                lambda: vault_source_store.source_exists(
                    self._config.vault.id, storage_root, request.source
                )
            ):
                from sage.vault_source_binding import normalize_vault_relative

                vault_relative = normalize_vault_relative(request.source)
                # Provenance is inherited from the record that put the bytes
                # there, exactly as the real path inherits it, and is absent
                # for bytes that were never ingested. The real path falls back
                # to the projected digest there; a preview has none, and says
                # so rather than substituting a different identity.
                by_path = await self._store.find_documents_by_source_paths(
                    [vault_relative, request.source]
                )
                delivered_hash = by_path.get(vault_relative) or by_path.get(request.source)
                # Named for the parse below even though no local file sits
                # there. The parser reads the stem and never opens the
                # path, and the real run parses on this branch too, so
                # leaving it unset would resolve the doc_type differently
                # in a preview than in the ingest it previews -- under a
                # non-filesystem binding, which is exactly where a caller
                # most wants to look before spending a byte leg.
                source_path = storage_root / vault_relative
            else:
                raise SourceFileNotFoundError(reported_source)

        # Asked here, in the same position relative to the hash that the
        # real path asks it in, so a preview and the run it previews reach
        # the same verdict. The guard keys on the delivered digest rather
        # than on a projected one, which is what makes that possible: a
        # preview projects nothing, so it has no as-stored digest to fall
        # back on, and a check written against the fallback would go quiet
        # on exactly the branch the real path refuses.
        self._validate_relocation_provenance(request, delivered_hash, reported_source)
        self._validate_declared_digest(request, delivered_hash, reported_source)

        parsed = (
            self._parse_source_filename(source_path, request.source_type)
            if request.needs_review and source_path is not None
            else None
        )

        # A force re-ingest validates once the record it reuses is known,
        # below, in the position the real run validates it in.
        if request.tier3_metadata is not None and not request.force:
            preview_doc_type = self._resolve_ingest_doc_type(
                request=request, parsed=parsed, predecessor=predecessor
            )
            self._validate_tier3_payload(preview_doc_type, request.tier3_metadata)
            await require_active_unique_keys(
                self._store, self._config, preview_doc_type, set_fields(request.tier3_metadata)
            )

        provenance_hash = canonicalize_sha256(delivered_hash) if delivered_hash else None

        duplicate_of: str | None = None
        reused: Document | None = None
        if provenance_hash is not None:
            if predecessor is not None and _carries_hash(predecessor, provenance_hash):
                raise IdenticalContentSupersedeError(predecessor.id, provenance_hash)
            # The same rule the refusal asks under, so a preview and the run
            # it previews name the same document.
            hash_matches = await self._store.find_documents_by_hashes(
                [provenance_hash],
                prefer_lifecycle_statuses=self._config.lifecycle.supersession_surviving_states(),
            )
            if hash_matches:
                duplicate_of = next(iter(hash_matches.values()))
            # Resolved, and refused, exactly as the real run resolves it. The
            # record a re-ingest acts on can differ from the document that
            # represents the bytes, so ``duplicate_of`` is left as resolved.
            reused = await self._resolve_force_target(request, provenance_hash)

        if reused is not None and predecessor is not None and self._lifecycle_service is not None:
            fresh_pred = await self._store.get_document(predecessor.id)
            if fresh_pred is None:
                raise DocumentNotFoundError(predecessor.id)
            await self._prepare_forced_supersede(
                fresh_pred, reused.id, provenance_hash, modified_by=None
            )

        # One resolution serves the reported field, the tier3 check and the
        # retype guard, so none of them can answer for a different doc_type
        # than the run writes.
        resolved_doc_type = self._resolve_ingest_doc_type(
            request=request, parsed=parsed, predecessor=predecessor, reused=reused
        )
        if reused is not None:
            # The fields a filename would add are unknown here: only the
            # adapter reads them. So a type change that they would complete is
            # refused here and accepted by the run.
            await self._resolve_reused_tier3(request, reused, resolved_doc_type, None)
        elif request.tier3_metadata is not None and request.force:
            self._validate_tier3_payload(resolved_doc_type, request.tier3_metadata)
            await require_active_unique_keys(
                self._store, self._config, resolved_doc_type, set_fields(request.tier3_metadata)
            )
        if reused is not None:
            self._refuse_retype_out_of_scope(reused, resolved_doc_type)

        return IngestPreview(
            dry_run=True,
            # ``force`` is what makes a hash collision a re-ingest rather than
            # a refusal, so the verdict follows it as the real path does.
            would_create=duplicate_of is None or request.force,
            resolved_doc_type=resolved_doc_type,
            resolved_source_type=request.source_type,
            source_content_hash=provenance_hash,
            duplicate_of=duplicate_of,
            predecessor_id=request.predecessor_id,
            would_supersede=predecessor is not None,
            tier3_validated=request.tier3_metadata is not None,
            requirements=doc_type_requirements(self._config, resolved_doc_type).model_copy(
                update={
                    "active_unique_tier3_fields": await active_unique_fields(
                        self._store, self._config, resolved_doc_type
                    )
                }
            ),
        )

    async def _run_background_pipeline(
        self,
        document_id: str,
        projection: ProjectionResult,
        doc_type: str | None,
        *,
        attempt: int | None = None,
        held: _HeldClaim | None = None,
    ) -> None:
        """Run Stages 2-3 inline for the wait_for_pipeline=True path.

        Fail-fast: a stage failure stamps pipeline_status=failed with no
        retry. Queued work runs the same stages through the worker
        (``_process_abstraction_job``), which layers bounded retry on top of
        ``_execute_pipeline_stages``. An edit that stops the run is not a
        failure: the run resumes from its checkpoint, as queued work does.
        ``held`` is the caller's share of the claim, told each resumed attempt.
        """
        if attempt is None:
            attempt = await self._content_store.begin_processing_attempt(document_id)
        source_hash = await self._source_before_work(document_id)
        job = _AbstractionJob(document_id, None, doc_type, processing_attempt=attempt)
        work = self._execute_pipeline_stages(document_id, projection, doc_type, attempt)
        while not await self._attempt_inline(job, work):
            if not await self._resume_after_edit(job, source_hash):
                return
            if held is not None:
                held.attempt = job.processing_attempt
            work = self._run_job_work(job)

    async def _attempt_inline(
        self, job: _AbstractionJob, work: Coroutine[None, None, None]
    ) -> bool:
        """Await one inline run and stamp its failure; False when superseded."""
        document_id = job.document_id
        try:
            try:
                await work
            except AbstractAllowanceUnavailable as exc:
                if not await self._keep_served_abstract(document_id, job.processing_attempt, exc):
                    raise
        except _SupersededProcessing:
            logger.info("processing attempt superseded for document %s", document_id)
            return False
        except Exception as exc:
            logger.exception("Pipeline failed for document %s", document_id)
            try:
                await self._stamp_pipeline_status(
                    document_id,
                    PipelineStatus.FAILED,
                    {"pipeline_error": str(exc)},
                    expected_attempt=job.processing_attempt,
                )
            except _SupersededProcessing:
                logger.info("processing attempt superseded for document %s", document_id)
                return False
        return True

    @observe_operation("pipeline.execute")
    async def _execute_pipeline_stages(
        self,
        document_id: str,
        projection: ProjectionResult,
        doc_type: str | None,
        attempt: int | None = None,
    ) -> None:
        """Stage 2 (indexing) then Stage 3 (abstraction), raising on failure.

        The raising contract lets the queue worker own the terminal status: it
        retries before stamping FAILED. The inline wrapper
        (``_run_background_pipeline``) catches and stamps FAILED itself.
        Abstraction is skipped (terminal ``abstraction_skipped``) when the
        vault disables it or the projection text is empty (BH-025, BH-134).
        """
        if attempt is None:
            attempt = await self._content_store.begin_processing_attempt(document_id)
        await self._stage2_indexing(document_id, projection, attempt)

        # Run vault-declared identifier_mention inference after Stage 2
        # (chunks materialized in the content store) and before Stage 3
        # (abstraction). Placement here -- rather than after abstraction --
        # ensures inferred edges appear even when abstraction is disabled or
        # skipped on empty text.
        await self._infer_identifier_mention_edges(document_id)

        # BH-025: abstraction disabled -> abstraction_skipped.
        if not self._config.abstraction.enabled:
            await self._stamp_pipeline_status(
                document_id, PipelineStatus.ABSTRACTION_SKIPPED, expected_attempt=attempt
            )
            return

        if not projection.text.strip():
            if not await self._content_store.publish_processing(
                document_id,
                attempt,
                {
                    "abstraction_evidence": CoverageDimension(
                        scope="not_applicable", limitations=[EMPTY_READABLE_PROJECTION]
                    )
                },
            ):
                raise _SupersededProcessing("stale empty abstraction outcome")
            await self._stamp_pipeline_status(
                document_id, PipelineStatus.ABSTRACTION_SKIPPED, expected_attempt=attempt
            )
            return

        await self._stage3_abstraction(document_id, projection, doc_type, attempt)

    async def _infer_identifier_mention_edges(self, document_id: str) -> None:
        """Run identifier_mention inference for the just-indexed doc.

        Reads chunks from the content store (Stage 2 must have completed),
        invokes ``infer_identifier_mentions_for_document``, and lets it
        write Tier-1 ``references`` edges directly via the graph_ops
        service. Errors here are swallowed -- inference is an enrichment,
        not a precondition for terminal pipeline status.
        """
        if self._graph_ops_service is None:
            return
        edge_inference_cfg = getattr(self._config, "edge_inference", None)
        if not edge_inference_cfg:
            return
        try:
            chunks = await self._content_store.get_all_chunks(document_id)
            body_text = join_passages(chunks, separator="\n")
            if not body_text:
                return
            await infer_identifier_mentions_for_document(
                source_doc_id=document_id,
                body_text=body_text,
                edge_inference_config=edge_inference_cfg,
                graph_store=self._store,
                graph_ops_service=self._graph_ops_service,
                resolution_states=self._config.lifecycle.supersession_surviving_states(),
            )
        except Exception:
            logger.exception(
                "identifier_mention inference failed for %s; "
                "pipeline continues without inferred edges",
                document_id,
            )

    def _coverage_identity(
        self, doc: Document, effective_config: dict | None
    ) -> ProcessingIdentity:
        return ProcessingIdentity.from_effective_configuration(
            source_hash=doc.source_content_hash,
            adapter=f"{doc.source_type.value}:{doc.adapter_version}",
            policy="coverage-v1",
            configuration=effective_config or {},
            tokenization="unknown",
        )

    async def _publish_abstract(
        self,
        document_id: str,
        abstract: str | None,
        attempt: int,
        *,
        quality=None,
        candidate: dict | None = None,
    ) -> None:
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)
        surface = compose_document_surface(
            document_id, doc.model_copy(update={"semantic_abstract": abstract})
        )
        published = await self._content_store.publish_processing(
            document_id,
            attempt,
            {"abstraction_evidence": doc.processing_coverage.abstraction_evidence},
            surface=surface,
            semantic_abstract=abstract,
            **(
                {"abstraction_quality": quality, "abstraction_candidate": candidate}
                if quality is not None
                else {}
            ),
        )
        if not published:
            raise _SupersededProcessing("stale processing publication")

    async def _stage2_indexing(
        self,
        document_id: str,
        projection: ProjectionResult,
        attempt: int | None = None,
        *,
        reprocessing_decision: str | None = None,
    ) -> None:
        """Stage 2: Chunk projection, embed, store in content store.
        Sets indexed_at on completion (BH-008).
        """
        if attempt is None:
            attempt = await self._content_store.begin_processing_attempt(document_id)
        await self._stamp_pipeline_status(
            document_id,
            PipelineStatus.INDEXING_IN_PROGRESS,
            expected_attempt=attempt,
            processing_stage="indexing",
        )

        # A legacy generated vector indexes display labels as authored text.
        # Fail through the existing durable pipeline-failure protocol before
        # publishing a new cell generation; REST and MCP share this stage.
        if (
            projection.passages is not None
            and not await self._content_store.passage_vector_is_current()
        ):
            raise RuntimeError(
                "keyword_index_migration_required: run migrate_vault before processing "
                "a source whose adapter supplies authored passages"
            )

        # Inspection settles before inference. The exact package was captured
        # while the retained source was open; current mutable defaults cannot
        # reconstruct its provenance. The storage fence rejects delayed work.
        package = projection.discovery_evidence
        if package is not None:
            if not await self._content_store.save_abstraction_evidence(
                document_id, attempt, package
            ):
                raise _SupersededProcessing("stale abstraction evidence capture")
            captured = InspectionAttempt(
                document_id, attempt, package.identity.processing_identity().model_dump_json()
            )
            if not await publish_inspection(self._content_store, captured, package):
                raise _SupersededProcessing("stale inspection publication")

        # Build body chunks from the projection. Document-identity signals
        # live on the document surface (CAS-ADR-049), not inlined into
        # chunk[0].
        doc = await self._store.get_document(document_id)
        body_chunks = await _run_passage_work(
            lambda: self._chunk_projection(document_id, projection)
        )

        # The passage surface holds authored passages only (CAS-ADR-049);
        # document-level text goes to its own surface, written below.
        chunks: list[Chunk] = list(body_chunks)

        if doc is None:
            raise _SupersededProcessing("processing document disappeared")
        selection = await _run_passage_work(
            lambda: select_passages(
                chunks,
                projection,
                self._embedding,
                doc.source_content_hash,
                title=compose_document_surface(document_id, doc).matchable,
            )
        )
        if reprocessing_decision is not None:
            if not await self._content_store.authorize_reprocessing(
                document_id, attempt, reprocessing_decision
            ):
                raise _SupersededProcessing("stale reprocessing decision")
        prior_embedding = doc.processing_coverage.passage_embeddings
        if any(
            reason in prior_embedding.limitations
            for reason in (
                "embedding_failed",
                "embedding_interrupted",
                "embedding_prior_uncertain_work",
            )
        ):
            selection = dataclasses.replace(
                selection,
                recovery_limitations=("embedding_prior_uncertain_work",),
            )
        tags = projection.metadata.get("adapter_tags", [])
        projection_limited = (
            projection.projection_complete is False
            or (doc.source_type.value == "xlsx" and projection.projection_complete is None)
        ) or any(str(t).endswith(":truncated") for t in tags)
        projected = CoverageDimension(
            scope="limited" if projection_limited else "complete",
            identity=selection.identity,
            counts=[
                {
                    "unit": "passages",
                    "observed": len(chunks),
                    "represented": len(chunks),
                    "total": None if projection_limited else len(chunks),
                }
            ],
            limitations=(
                ["adapter_projection_limited", *projection.projection_limitations]
                if projection_limited
                else []
            ),
            unknown_remainder=projection_limited,
        )
        # Reconcile the candidate before publishing under the same lock as
        # metadata writers. Post-publication maintenance writes would invalidate
        # this attempt's newly served evidence and fence its own completion.
        async with self._locks.lock(document_id):
            current = await self._store.get_document(document_id)
            if current is not None:
                for chunk in chunks:
                    chunk.doc_type = current.doc_type
                    chunk.lifecycle_status = current.lifecycle_status
                    chunk.project = current.project
                    chunk.indexed_structure = indexed_structure(chunk.heading_path, current.title)
                fresh_surface = compose_document_surface(document_id, current)
                surface = fresh_surface
            else:
                raise _SupersededProcessing("processing document disappeared")
            published_metadata = (
                current.title,
                tuple(current.tags or ()),
                current.doc_type,
                current.lifecycle_status,
                current.project,
            )
            await restore_selected_vectors(self._content_store, document_id, selection, chunks)
            keyword_characters = 0
            for chunk in chunks:
                size = len(chunk.authored_content) + len(chunk.indexed_structure or "")
                chunk.keyword_indexed = (
                    selection.config.max_keyword_characters is None
                    or keyword_characters + size <= selection.config.max_keyword_characters
                )
                if chunk.keyword_indexed:
                    keyword_characters += size
            keyword_passages = sum(c.keyword_indexed for c in chunks)
            keyword_limited = projection_limited or keyword_passages < len(chunks)
            keyword = CoverageDimension(
                scope="limited" if keyword_limited else "complete",
                identity=selection.identity,
                counts=[
                    {
                        "unit": "passages",
                        "observed": len(chunks),
                        "represented": keyword_passages,
                        "total": None if projection_limited else len(chunks),
                    }
                ],
                limitations=(["keyword_character_budget"] if keyword_passages < len(chunks) else [])
                + projected.limitations,
                unknown_remainder=projection_limited,
            )
            evidence = {
                "projection": projected,
                "keyword_indexing": keyword,
                "passage_embeddings": embedding_coverage(selection, chunks, ["embedding_pending"]),
            }
            if not projection.text_bearing:
                # A recording has no text dimensions: a declared absence, not
                # a projection that ran and found nothing (CAS-ADR-061).
                evidence = {
                    name: CoverageDimension(scope="not_applicable", limitations=[MEDIA_RECORDING])
                    for name in evidence
                }
            if not await self._content_store.publish_processing(
                document_id,
                attempt,
                evidence,
                chunks=chunks,
                surface=surface,
                indexing_complete=False,
            ):
                raise _SupersededProcessing("stale processing publication")

        # The title comes before the passages, so they cannot spend its share
        # and an interruption here still resumes as unfinished indexing.
        embedded: dict[str, list[float]] = {}
        if not await self._embed_title(document_id, attempt, surface, selection, embedded):
            selection = dataclasses.replace(selection, document_limitations=(TITLE_NOT_EMBEDDED,))
        if projection.text_bearing:
            await self._embed_chunks(PassageWork(chunks, document_id, attempt, selection, embedded))
        async with self._locks.lock(document_id):
            current = await self._store.get_document(document_id)
            if current is None:
                raise _SupersededProcessing("processing document disappeared")
            latest_metadata = (
                current.title,
                tuple(current.tags or ()),
                current.doc_type,
                current.lifecycle_status,
                current.project,
            )
            edited = latest_metadata != published_metadata
            if edited:
                for chunk in chunks:
                    chunk.doc_type = current.doc_type
                    chunk.lifecycle_status = current.lifecycle_status
                    chunk.project = current.project
                    chunk.indexed_structure = indexed_structure(chunk.heading_path, current.title)
                coverage, _ = await self._content_store.read_processing_snapshot(document_id)
                # The edited title has yet to be tried.
                coverage.passage_embeddings.limitations = [
                    x for x in coverage.passage_embeddings.limitations if x != TITLE_NOT_EMBEDDED
                ]
                surface = compose_document_surface(document_id, current)
                if not await self._content_store.publish_processing(
                    document_id,
                    attempt,
                    {
                        name: getattr(coverage, name)
                        for name in ("projection", "keyword_indexing", "passage_embeddings")
                    },
                    chunks=chunks,
                    surface=surface,
                ):
                    raise _SupersededProcessing("stale metadata reconciliation")
        if edited:
            await self._embed_title(document_id, attempt, surface, selection, embedded)

        # Mark indexing complete (BH-008). Passage embedding records the
        # checkpoint itself; a recording has none to embed.
        await self._stamp_pipeline_status(
            document_id,
            PipelineStatus.INDEXING_COMPLETE,
            None
            if projection.text_bearing
            else {"indexed_at": datetime.now(timezone.utc).isoformat()},
            expected_attempt=attempt,
            processing_stage=None if projection.text_bearing else "abstraction",
        )

    async def _embed_title(
        self,
        document_id: str,
        attempt: int,
        surface: DocumentSurface,
        selection: PassageSelection,
        embedded: dict[str, list[float]],
    ) -> bool:
        """Give the title and tags a vector, and record it when they get none.

        Title/tags remain authored document-level evidence. Derived discovery
        prose never becomes an independent semantic admission vector.

        Args:
            surface: The document's row as last published. A vector made from
                its present text stands, and costs nothing.
            embedded: Vectors made in this attempt by input text; added to.

        Returns:
            Whether the title and tags have a vector, or have no text.
        """
        try:
            while surface.matchable and not (
                surface.embedding is not None and surface.authored_embedding
            ):
                text = surface.matchable
                if text not in embedded:
                    if not await self._admit_title(
                        document_id, attempt, text, selection.identity, selection.config
                    ):
                        await self._record_title_gap(document_id, attempt)
                        return False
                    [embedded[text]] = await self._embedding.embed([text])
                async with self._locks.lock(document_id):
                    # The text may have been edited while it was embedded.
                    current = await self._store.get_document(document_id)
                    if current is None:
                        raise _SupersededProcessing("processing document disappeared")
                    surface = compose_document_surface(document_id, current)
                    if surface.matchable == text:
                        surface.embedding = embedded[text]
                    if not await self._content_store.publish_processing(
                        document_id, attempt, {}, surface=surface
                    ):
                        raise _SupersededProcessing("stale document surface publication")
        except _SupersededProcessing:
            raise
        except Exception:
            await self._record_title_gap(document_id, attempt, "embedding_failed")
            raise
        return True

    async def embed_edited_title(self, document_id: str, attempt: int) -> ProcessingCoverage | None:
        """Embed changed authored text within the document's recorded allowance.

        An active job owns its own resume. Otherwise the edit has already
        recorded the gap and can leave it in place on refusal or failure.
        """
        try:
            if self.is_processing(document_id):
                return None
            doc = await self._store.get_document(document_id)
            if doc is None or doc.processing_coverage.attempt != attempt:
                return None
            identity = doc.processing_coverage.passage_embeddings.identity
            if identity is None or identity.tokenization != tokenizer_identity(self._embedding):
                return None
            captured = identity.configuration.get("selection")
            if (
                not isinstance(captured, dict)
                or not {"max_tokens", "max_excerpts"} <= captured.keys()
            ):
                return None
            text = compose_document_surface(document_id, doc).matchable
            if not await self._admit_title(
                document_id, attempt, text, identity, SelectionConfig(**captured)
            ):
                return None
            [vector] = await self._embedding.embed([text])

            async with self._locks.lock(document_id):
                current = await self._store.get_document(document_id)
                if current is None or current.processing_coverage.attempt != attempt:
                    return None
                surface = compose_document_surface(document_id, current)
                if surface.matchable != text:
                    return None
                surface.embedding = vector
                if not await self._content_store.publish_processing(
                    document_id, attempt, {}, surface=surface
                ):
                    return None
                recorded = current.processing_coverage.passage_embeddings
                remaining = [gap for gap in recorded.limitations if gap != TITLE_NOT_EMBEDDED]
                if not await self._content_store.publish_embedding_increment(
                    document_id, attempt, {}, recorded.model_copy(update={"limitations": remaining})
                ):
                    return None
                updated = await self._store.get_document(document_id)
                if updated is None or updated.processing_coverage.attempt != attempt:
                    return None
                return updated.processing_coverage
        except _SupersededProcessing:
            return None
        except Exception:
            logger.exception("Could not embed edited title for %s", document_id)
            return None

    async def _admit_title(
        self,
        document_id: str,
        attempt: int,
        text: str,
        identity: ProcessingIdentity,
        limits: SelectionConfig,
    ) -> bool:
        """Charge the title's embedding input, unless it is too long to embed."""
        tokens = await _run_passage_work(lambda: title_tokens(self._embedding, text))
        if tokens is None:
            return False
        admission = await self._content_store.admit_embedding(
            document_id,
            attempt,
            identity,
            text,
            tokens,
            max_inputs=limits.max_excerpts,
            max_tokens=limits.max_tokens,
        )
        if admission == "stale":
            raise _SupersededProcessing("stale title admission")
        return admission == "admitted"

    async def _record_title_gap(self, document_id: str, attempt: int, *causes: str) -> None:
        """Say in the document's embedding coverage that its title has no vector."""
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise _SupersededProcessing("processing document disappeared")
        recorded = doc.processing_coverage.passage_embeddings
        limitations = [TITLE_NOT_EMBEDDED, *causes, *recorded.limitations]
        await self._content_store.publish_embedding_increment(
            document_id,
            attempt,
            {},
            recorded.model_copy(update={"limitations": list(dict.fromkeys(limitations))[:16]}),
        )

    @observe_operation("embedding.chunks")
    async def _embed_chunks(self, chunks: list[Chunk]) -> None:
        """Build only a bounded window of model inputs and transient vectors.

        Indexing uses durable selective execution. The primitive list form
        retains bounded dispatch windows for direct helper callers.
        """
        if isinstance(chunks, PassageWork):
            try:
                await embed_selected(
                    self._content_store,
                    self._embedding,
                    chunks.document_id,
                    chunks.attempt,
                    chunks.selection,
                    chunks,
                    chunks.embedded,
                )
            except StaleAttemptError as exc:
                raise _SupersededProcessing(str(exc)) from exc
            return
        for start in range(0, len(chunks), 8):
            window = chunks[start : start + 8]
            texts = [embedding_input(c.heading_path, c.authored_content) for c in window]
            embeddings = await self._embedding.embed(texts)
            for chunk, embedding in zip(window, embeddings):
                chunk.embedding = embedding

    async def _refresh_header_chunk(self, document_id: str) -> None:
        """Rewrite the document surface after metadata changes.

        Loads the current document and rewrites its document-level row (now
        potentially carrying ``semantic_abstract``). Passages are not touched.

        Silently no-ops when the document is missing — the caller is
        expected to have already validated existence (Stage 3 and
        reabstract both do).
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            return
        await self._write_document_surface(document_id, doc)

    @observe_operation("document_surface")
    async def _write_document_surface(self, document_id: str, doc: Document) -> None:
        """Compose, embed, and store a document's document-level row.

        Composition lives in ``sage.services.document_surface`` so this writer
        and the migration cannot drift apart (CAS-ADR-049).
        """
        surface = compose_document_surface(document_id, doc)
        [surface.embedding] = await self._embedding.embed([embedding_text(surface)])
        await self._content_store.upsert_document_surface(surface)

    @observe_operation("abstraction")
    async def _generate_abstract_text(
        self,
        text: str,
        doc_type: str | None,
        document_id: str = "",
        *,
        target_tokens: int | None = None,
    ) -> str:
        """Generate a semantic abstract from document text.

        Shared core for both initial ingestion (stage 3) and reabstract.
        Computes a selected-evidence token budget, invokes the
        abstraction provider, trims the result to the last complete
        sentence boundary, and runs the deterministic post-generation
        checks (CAS-ADR-020). An unattested acronym gloss (clause (e)) is
        recorded and then repaired -- the gloss collapses to its bare
        acronym, so the returned abstract carries no unattested claim. A
        type-restating opener (clause (f)) is recorded, and repaired when
        its classifying frame stands directly against a relative clause;
        every other opener shape is left as the model wrote it. A
        structure echo (clause (k)) or a fabricated cardinal (clause (e),
        a separate finding class) is recorded only.

        Args:
            text: Full projection text of the document.
            doc_type: The document's type, threaded into the abstraction
                prompt so the model can pick appropriate descriptive
                verbs and skip metadata the agent already sees.
            document_id: Identifies the document in a faithfulness
                record so a recorded breach can be located and
                adjudicated.

        Returns:
            Trimmed abstract string.

        Every record emitted here also names the emitting vault: the
        timing and faithfulness loggers are process-global and every
        loaded vault's file handler is attached to each, so a record in
        a shared log is attributable to its vault only by what the
        record itself carries.
        """
        vault_id = self._config.vault.id
        word_count = len(text.split())
        max_tokens = (
            target_tokens
            if target_tokens is not None
            else compute_max_tokens(word_count, self._config.abstraction)
        )

        started_ns = time.perf_counter_ns()
        raw_abstract = await self._abstraction.generate_abstract(text, max_tokens, doc_type)
        duration_ms = (time.perf_counter_ns() - started_ns) / 1_000_000.0
        abstract = trim_to_sentence_boundary(raw_abstract)

        # Emitted here rather than inside a provider because this is the one
        # place both entry paths pass through, and because the fields are the
        # ones every provider can answer for: a hosted API call has no notion
        # of prefill or decode, but wall-clock time and input size mean the
        # same thing wherever the abstract came from. A provider with more to
        # say emits its own record; this one stays comparable across all of
        # them. Success only -- a failed call produced no abstract, and
        # reporting a duration for it would misread as work delivered.
        #
        # Both figures name the document deliberately. A provider may
        # reduce an over-length input before submitting it, and reports that
        # reduction itself, in tokens; these measure what the provider was
        # given, in characters and words. Naming them for the input would
        # invite reading the two as the same quantity.
        abstraction_timing_logger.info(
            json.dumps(
                {
                    "layer": "abstraction",
                    "vault_id": vault_id,
                    "label": "abstract",
                    "provider": type(self._abstraction).__name__,
                    "document_chars": len(text),
                    "document_words": word_count,
                    "max_tokens": max_tokens,
                    "abstract_chars": len(abstract),
                    "duration_ms": duration_ms,
                }
            )
        )

        # Deterministic clause (e) check on the model's output, at the same
        # shared seam as the latency record above. A retry is no remedy --
        # under greedy decoding it reproduces the identical output, and a
        # halt would leave the document permanently un-ingestible -- so a
        # breach is recorded and then repaired in place: the unattested
        # gloss collapses to the bare acronym before the abstract is
        # stored. CAS-ADR-020 clause (h) admits this repair once the
        # check's error rate is measured against real stored output; the
        # measurement emptied the sole false-positive class by widening
        # attestation, so every remaining finding is safe to collapse.
        # The record's sizes describe the inspected abstract -- the text
        # the finding is about -- not the repaired one.
        authored_text = text.authored_text if isinstance(text, BoundedEvidenceText) else text
        findings = find_unattested_acronym_glosses(abstract, authored_text)
        for gloss in findings:
            abstraction_faithfulness_logger.info(
                json.dumps(
                    {
                        "layer": "abstraction",
                        "vault_id": vault_id,
                        "label": "unattested_gloss",
                        "provider": type(self._abstraction).__name__,
                        "document_id": document_id,
                        "acronym": gloss.acronym,
                        "expansion": gloss.expansion,
                        "action": "collapsed",
                        "document_chars": len(text),
                        "abstract_chars": len(abstract),
                    }
                )
            )
        if findings:
            abstract = collapse_unattested_acronym_glosses(abstract, authored_text)

        # Deterministic clause (k) check, still recording-only: its error
        # rate has no adjudicated measurement, so the posture CAS-ADR-020
        # requires before any repair holds here even though clause (e) has
        # been promoted. It runs after the clause (e) repair so its record
        # describes the abstract actually stored. This one reads the
        # abstract alone: markup in an abstract is a breach on its face,
        # whatever the source contains. It is a proxy for the constraint it
        # enforces -- an abstract that carries out an instruction found in
        # the source while writing in prose passes it (CAS-ADR-020).
        for echo in find_structure_echo(abstract):
            abstraction_faithfulness_logger.info(
                json.dumps(
                    {
                        "layer": "abstraction",
                        "vault_id": vault_id,
                        "label": "structure_echo",
                        "provider": type(self._abstraction).__name__,
                        "document_id": document_id,
                        "kind": echo.kind,
                        "line": echo.line,
                        "document_chars": len(text),
                        "abstract_chars": len(abstract),
                    }
                )
            )

        # Deterministic fabricated-cardinal check, recording-only: this
        # finding class has no adjudicated error-rate measurement, so the
        # posture CAS-ADR-020 requires before any repair holds regardless
        # of the promotion the acronym-gloss class has crossed -- the two
        # are gated independently. It reads the post-repair abstract
        # because a gloss collapse cannot create or destroy a cardinal
        # claim, so the record describes the abstract actually stored. The
        # absence of an "action" field is the machine-readable trace of
        # the posture. A finding is calibration data, not a verdict.
        for cardinal in find_fabricated_cardinals(abstract, authored_text):
            abstraction_faithfulness_logger.info(
                json.dumps(
                    {
                        "layer": "abstraction",
                        "vault_id": vault_id,
                        "label": "fabricated_cardinal",
                        "provider": type(self._abstraction).__name__,
                        "document_id": document_id,
                        "surface": cardinal.surface,
                        "value": cardinal.value,
                        "unit": cardinal.unit,
                        "derived": cardinal.derived,
                        "attested": cardinal.attested,
                        "agrees_with_derived": cardinal.value == cardinal.derived,
                        "document_chars": len(text),
                        "abstract_chars": len(abstract),
                    }
                )
            )

        # Deterministic type-restating-opener check (CAS-ADR-020 clause
        # (f)), now in the mixed posture its own adjudicated measurement
        # licensed -- gated independently of the other classes, as the
        # ADR requires. It runs after the clause (e) repair so it reads
        # the abstract actually stored, load-bearing here because a gloss
        # collapse can rewrite the very opener it inspects. It reads the
        # same doc_type the prompt received: the breach is relative to
        # that metadata, not to the source text.
        #
        # Repair extends only to the shape whose excision is licensed --
        # a relative clause standing directly against the type phrase,
        # where the clause attaches to the document itself. Every other
        # shape is recorded unrepaired, and the absent "action" field is
        # the machine-readable trace of that: a relativizer further out
        # attaches to something the document merely mentions, so excising
        # to it would assert something false in fluent prose, which no
        # later reader could tell from a faithful abstract.
        #
        # The record describes the inspected abstract rather than the
        # repaired one, so instruments that measure provider faithfulness
        # keep their discrimination.
        for opener in find_type_restating_opener(abstract, doc_type):
            repaired = strip_type_restating_opener(abstract, doc_type)
            # A repair that leaves the frame standing is not a repair;
            # storing it would mutate the corpus for nothing. The guard
            # is the seam's counterpart to the corpus pass's residual
            # check, and keeps detection and repair from drifting apart.
            stripped = repaired != abstract and not find_type_restating_opener(repaired, doc_type)
            record = {
                "layer": "abstraction",
                "vault_id": vault_id,
                "label": "type_restating_opener",
                "provider": type(self._abstraction).__name__,
                "document_id": document_id,
                "doc_type": opener.doc_type,
                "surface": opener.surface,
                "verb": opener.verb,
                "form": opener.form,
                "opener": opener.opener,
                "document_chars": len(text),
                "abstract_chars": len(abstract),
            }
            if stripped:
                record["action"] = "stripped"
            abstraction_faithfulness_logger.info(json.dumps(record))
            if stripped:
                abstract = repaired
        from sage.services.abstraction_publication import GeneratedDescription

        return GeneratedDescription(abstract, raw_abstract)

    async def _stage3_abstraction(
        self,
        document_id: str,
        projection: ProjectionResult,
        doc_type: str | None,
        attempt: int | None = None,
    ) -> None:
        """Stage 3: Generate semantic abstract via LLM (BH-024, BH-025)."""
        if attempt is None:
            attempt = await self._content_store.begin_processing_attempt(document_id)
        await self._stamp_pipeline_status(
            document_id, PipelineStatus.ABSTRACTION_IN_PROGRESS, expected_attempt=attempt
        )
        await self._abstract_package(document_id, doc_type, attempt, projection.discovery_evidence)

    @cancelled_once
    async def reabstract(
        self, document_id: str, *, reprocessing_decision: str | None = None
    ) -> dict:
        """Re-run abstraction on an existing document via the abstraction queue.

        Validates the document and its chunks synchronously, claims the
        document (raising ReabstractDocumentAlreadyInFlightError if a job is
        already queued or in flight for it), pre-marks ABSTRACTION_IN_PROGRESS,
        and enqueues a Stage-3-from-chunks job. Returns immediately; the caller
        waits for the transition to ABSTRACTION_COMPLETE or FAILED, as a single
        bounded wait rather than one status read per unit of caller work.

        Args:
            document_id: ID of the document to re-abstract.
            reprocessing_decision: Why the document is processed again. A reason
                not already given for it opens one fresh
                abstract allowance.

        Returns:
            Dict with status='reabstract_started' and document_id.

        Raises:
            DocumentNotFoundError: Document does not exist.
            NoProjectionError: Document has no stored projection chunks.
            ReabstractDocumentAlreadyInFlightError: Abstraction work is already
                queued or in flight for this document_id, or another process
                kept changing the document while it was being admitted.
            ReabstractRequiresRecomputeError: the document's indexing did not
                finish, or it has no evidence to abstract from.
            ProcessingAllowanceUnavailableError: the abstract allowance is
                spent, or was opened for a different processing scope.
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)

        if not await self._content_store.has_chunks(document_id):
            raise NoProjectionError(document_id)

        async with self._claim_until_queued() as held:
            self.refuse_during_migration()
            existing = self._take_claim(held, document_id, "reabstract")
            if existing is not None:
                raise ReabstractDocumentAlreadyInFlightError(document_id, existing.start_time)

            held.links_mentions = False
            # Marked in progress before its job is queued.
            attempt = await self._admit_reabstract(document_id, reprocessing_decision, held)
            self._record_admission(held, attempt)
            self._hand_over(
                held,
                _AbstractionJob(
                    document_id=document_id,
                    projection=None,
                    doc_type=doc.doc_type,
                    processing_attempt=attempt,
                    links_mentions=False,
                ),
            )

        now = datetime.now(timezone.utc)
        logger.info("reabstract enqueued for %s at %s", document_id, now.isoformat())
        return {
            "status": "reabstract_started",
            "document_id": document_id,
            "dispatched_at": now.isoformat(),
        }

    async def _admit_reabstract(
        self, document_id: str, reprocessing_decision: str | None, held: _HeldClaim
    ) -> int | None:
        """Check the document and mark its abstract in progress; return the attempt.

        The claim excludes only this process, so the write succeeds only on the
        document as it was checked. If another process changed it, the check runs
        again and answers for what the document has become.
        """
        for _ in range(_ADMISSION_CHECKS):
            doc = await self._refuse_uncovered_reabstract(document_id, reprocessing_decision)
            held.before, held.admitting = doc.processing_coverage.attempt, True
            try:
                return await self._stamp_pipeline_status(
                    document_id,
                    PipelineStatus.ABSTRACTION_IN_PROGRESS,
                    processing_stage="abstraction",
                    expected_admission_attempt=doc.processing_coverage.attempt,
                    expected_admission_status=doc.pipeline_status,
                )
            except _SupersededProcessing:
                held.admitting = False
                logger.info("%s changed while its abstract was being admitted", document_id)
        raise ReabstractDocumentAlreadyInFlightError(
            document_id, self._inflight[document_id].start_time
        )

    async def _open_allowances(
        self,
        document_id: str,
        decision: str,
        *,
        embedding: bool = True,
        expected_attempt: int | None = None,
    ) -> None:
        """Record why a document is processed again, before anything else is written.

        Recorded first so that it survives a restart: the queued work, and any
        recovery of it, find the allowance already open. If the call fails after
        this, the document is as it was and the same reason still continues it.
        """
        if not await self._content_store.authorize_reprocessing(
            document_id, expected_attempt, decision, embedding=embedding
        ):
            raise DocumentNotFoundError(document_id)

    def _config_changes_effect(self, doc: Document, projection: ProjectionResult) -> bool:
        """Whether a projection's config does anything the document's own would not.

        Both are taken over the defaults now in force, so a changed default is
        not mistaken for a changed config.
        """
        if projection.discovery_evidence is None:
            return True
        try:
            own = self._current_configuration(doc)
        except AdapterConfigError, TypeError, ValueError:
            # The stored one no longer validates, and this one replaces it.
            return True
        made = json.loads(projection.discovery_evidence.identity.configuration_json)
        # Names the bytes that were read, which are not configuration.
        made["inspected_source_hash"] = own.get("inspected_source_hash")
        return own != made

    async def _refuse_uncovered_reabstract(
        self, document_id: str, reprocessing_decision: str | None = None
    ) -> Document:
        """Refuse a re-abstraction that could only fail, before the document changes.

        Returns the document as it was before the checks. Only a reprocessing
        decision is stored, once no other cause refuses: evidence read back here
        from the retained source is read back again by the work this admits.
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)
        # Only the durable checkpoint establishes unfinished indexing. A document
        # older than it is taken at its stored passages, as it always was.
        if await self._store.get_processing_stage(document_id) == "indexing":
            raise ReabstractRequiresRecomputeError(document_id, "indexing_unfinished")
        if not self._config.abstraction.enabled:
            return doc
        package = await self._content_store.read_abstraction_evidence(document_id)
        if package is None:
            try:
                package = await self._inspect_retained_source(doc)
            except Exception as exc:
                # Whatever kept the source from being read back, recompute reads
                # the same source and reports the fault in its own terms.
                logger.warning("no evidence recovered for %s", document_id, exc_info=True)
                raise ReabstractRequiresRecomputeError(document_id, "evidence_unavailable") from exc
        if reprocessing_decision is not None:
            if self._generation_exceeds_a_fresh_allowance(doc, package):
                raise ProcessingAllowanceUnavailableError(document_id, "abstract", "spent")
            await self._open_allowances(document_id, reprocessing_decision, embedding=False)
        await self._refuse_uncovered_abstract(doc, package)
        return doc

    async def update_semantic_abstract(
        self, document_id: str, abstract: str, *, expected_abstract: str | None = None
    ) -> None:
        """Replace a document's stored semantic abstract in place.

        The repair path CAS-ADR-020 clause (h) admits for stored output:
        no regeneration -- under greedy decoding a regeneration reproduces
        the same breached abstract -- and no pipeline-status transition,
        since the document already completed abstraction. The header chunk
        is refreshed so retrieval indexes the replacement rather than the
        text it replaced.

        Args:
            document_id: ID of the document whose abstract is replaced.
            abstract: The replacement abstract text.
            expected_abstract: Prior text used to plan a maintenance repair;
                refuses a changed record. Omission snapshots current stored text.

        Raises:
            DocumentNotFoundError: Document does not exist.
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)

        # A repair transforms already-served output; it neither consumes a new
        # evidence package nor creates a generation. Preserve both the served
        # lineage and any newer unsuccessful attempt's evidence/checkpoint.
        if expected_abstract is not None and doc.semantic_abstract != expected_abstract:
            raise ValueError("stored abstract changed since repair planning")
        surface = compose_document_surface(
            document_id, doc.model_copy(update={"semantic_abstract": abstract})
        )
        published = await self._content_store.publish_processing(
            document_id,
            doc.processing_coverage.attempt,
            {},
            surface=surface,
            semantic_abstract=abstract,
            text_repair=True,
            expected_abstract=doc.semantic_abstract,
        )
        if not published:
            raise ValueError("stored abstract or processing attempt changed during repair")

    async def _execute_abstract_from_chunks(
        self, document_id: str, doc_type: str | None, attempt: int | None = None
    ) -> None:
        """Regenerate from durable bounded authored evidence, raising on failure.

        Reabstract and startup recovery share the initial ingestion budget and
        publication path. Missing evidence is rebuilt from retained source under
        bounded inspection; document-surface prose and stored passages are never
        treated as an authored evidence package (CAS-ADR-049).
        """
        if attempt is None:
            attempt = await self._content_store.begin_processing_attempt(document_id)
        if not self._config.abstraction.enabled:
            await self._stamp_pipeline_status(
                document_id, PipelineStatus.ABSTRACTION_SKIPPED, expected_attempt=attempt
            )
            return
        await self._stamp_pipeline_status(
            document_id, PipelineStatus.ABSTRACTION_IN_PROGRESS, expected_attempt=attempt
        )
        package = await self._content_store.read_abstraction_evidence(document_id)
        if package is None:
            package = await self._recover_abstraction_evidence(document_id, attempt)
        await self._abstract_package(document_id, doc_type, attempt, package)

    async def _recover_abstraction_evidence(
        self, document_id: str, attempt: int
    ) -> EvidencePackage:
        """Rebuild and store the evidence of a document that has none."""
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)
        package = await self._inspect_retained_source(doc)
        if not await self._content_store.save_abstraction_evidence(document_id, attempt, package):
            raise _SupersededProcessing("stale recovered evidence")
        return package

    async def _inspect_retained_source(self, doc: Document) -> EvidencePackage:
        """Inspect retained source within shared limits, never reconstruct all passages."""
        from sage.source_adapters.structure import SourceFact

        adapter = self._adapters.get(doc.source_type)
        if adapter is None or doc.source_path is None:
            raise AbstractionAllowanceExhausted("bounded source inspection unavailable")
        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        vault_source_store = resolve_stack_vault_source_store(get_stack_config())
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        effective = self._merge_adapter_config(doc.source_type, doc.adapter_config) or {}
        settings = _InspectionSettings.resolve(adapter, effective)
        selection = settings.selection
        async with self._project_source(
            vault_source_store, storage_root, doc.source_path
        ) as source:

            def digest() -> str:
                with source.open("rb") as stream:
                    return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()

            observed_hash = await run_source_work(digest)
            entry = (
                None
                if observed_hash == copies.expected(doc)
                else await copies.evidence(self._store, vault_source_store.has_local_tree, doc)
            )

            def inspect() -> EvidencePackage:
                if not copies.holds_retained_copy(
                    doc, observed_hash, entry, lambda: copies.compute(source)
                ):
                    raise AbstractionAllowanceExhausted("retained source identity changed")
                if adapter.NATIVE_FACTS:
                    facts = adapter.discover_facts(source, None, settings.fact_limits)
                    package = select_discovery(
                        facts,
                        source_hash=doc.source_content_hash,
                        inspected_source_hash=copies.expected(doc),
                        tokenizer=lambda s: len(s.encode()),
                        **settings.identity_arguments(adapter.VERSION),
                    )
                elif source.suffix.lower() in (".md", ".txt"):
                    with source.open("rb") as stream:
                        raw = stream.read(selection.max_tokens + 1)
                    limited = len(raw) > selection.max_tokens
                    text = raw[: selection.max_tokens].decode("utf-8", errors="ignore")
                    package = select_discovery(
                        [SourceFact("retained source", "$text", "byte:0", 0, "text", text, text)],
                        source_hash=doc.source_content_hash,
                        inspected_source_hash=copies.expected(doc),
                        tokenizer=lambda s: len(s.encode()),
                        **settings.identity_arguments(adapter.VERSION),
                    )
                    if limited:
                        package = dataclasses.replace(
                            package,
                            inspection_complete=False,
                            limitations=(*package.limitations, "bounded_retained_source_prefix"),
                        )
                else:
                    raise AbstractionAllowanceExhausted(
                        "legacy evidence unavailable; explicit source reprocessing required"
                    )
                return package

            return await offload(_projection_executor(), "abstraction.inspection_recovery", inspect)

    def _prepare_generation(
        self, package: EvidencePackage | None, doc_type: str | None
    ) -> _PreparedGeneration:
        """The provider input a package yields and what generating from it reserves.

        Shared by the check made before a call is admitted and by the generation
        itself, so both ask the allowance for the same amount.
        """
        if package is None:
            raise AbstractionAllowanceExhausted("bounded authored evidence unavailable")
        config = self._config.abstraction
        request = abstraction_request(package, config, doc_type)
        provider_text = request.text
        publication_budget = None
        calibration_refs = {}
        if config.hybrid_description:
            from sage.abstraction_policy import validate_promotions
            from sage.services.abstraction_publication import (
                prepare_publication,
            )

            calibration_refs = validate_promotions(config.withholding_classes)
            provider_text = request.provider_text
            publication_budget = prepare_publication(package, request, config.max_abstract_tokens)
        from sage.adapters.abstraction_prompt import _format_system_prompt, wrap_source_document

        # UTF-8 bytes upper-bound tokenizer work for the complete protected
        # prompt. Include conservative provider chat-template/envelope headroom.
        input_tokens = (
            len(
                (
                    _format_system_prompt(
                        doc_type, bounded=True, value_kinds=provider_text.names_value_kinds
                    )
                    + wrap_source_document(provider_text)
                ).encode("utf-8")
            )
            + 1024
        )
        return _PreparedGeneration(
            request=request,
            provider_text=provider_text,
            publication_budget=publication_budget,
            calibration_refs=calibration_refs,
            input_tokens=input_tokens,
            target_tokens=(
                publication_budget.prose_tokens if publication_budget else request.target_tokens
            ),
        )

    def _abstract_limits(self) -> dict[str, int]:
        config = self._config.abstraction
        return {
            "max_calls": config.max_generation_calls,
            "max_input": config.max_total_input_tokens,
            "max_output": config.max_total_output_tokens,
        }

    async def _refuse_uncovered_abstract(self, doc: Document, package: EvidencePackage) -> None:
        """Refuse a generation the document's abstract allowance does not cover.

        Raises:
            ProcessingAllowanceUnavailableError: the allowance is spent, or was
                opened for a different processing scope.
        """
        decision = await self._abstract_decision(doc, package)
        if decision in ("limited", "scope_changed"):
            raise ProcessingAllowanceUnavailableError(
                doc.id, "abstract", "spent" if decision == "limited" else "changed"
            )

    def _generation_exceeds_a_fresh_allowance(
        self, doc: Document, package: EvidencePackage | None
    ) -> bool:
        """Whether opening an allowance could not admit even one generation."""
        prepared = self._prepare_generation(package, doc.doc_type)
        if not prepared.provider_text:
            return False
        decision, _ = reserve_generation(
            None,
            prepared.request.identity,
            prepared.input_tokens,
            prepared.target_tokens,
            **self._abstract_limits(),
        )
        return decision != "admitted"

    async def _abstract_decision(self, doc: Document, package: EvidencePackage | None) -> str:
        """What the abstract allowance would answer the next generation, unspent."""
        prepared = self._prepare_generation(package, doc.doc_type)
        if not prepared.provider_text:
            return "admitted"
        return await self._content_store.abstraction_admission(
            doc.id,
            prepared.request.identity,
            prepared.input_tokens,
            prepared.target_tokens,
            **self._abstract_limits(),
        )

    async def _refuse_uncovered_indexing(
        self,
        doc: Document,
        projection: ProjectionResult,
        *,
        written_hash: str | None = None,
        identity: ProcessingIdentity | None = None,
    ) -> None:
        """Refuse to process a projection the document's allowances were not opened for.

        Only the scopes are compared. A spent embedding allowance does not
        refuse: passages keep the vectors they have, and coverage records the
        rest. Nor does a spent abstract one: the served abstract is kept. One
        opened for another scope does, because the abstract it would keep was
        made from something else. The one difference let through is a retained copy
        SAGE wrote again, which ``_continue_over_rewritten_copy`` recognizes.

        ``written_hash`` is the digest of the copy this call retained, or None
        when it retained none and the recorded copy is the one that was read.
        ``identity`` is ``_embedding_identity`` of the same two, already read by a
        caller that holds the document's lock.

        Raises:
            ProcessingAllowanceUnavailableError: an allowance was opened for
                another adapter version, configuration, limit or embedder, or
                for a retained copy that something other than SAGE replaced.
        """
        if identity is None:
            identity = await self._embedding_identity(doc, projection)
        if not await self._content_store.embedding_scope_is_compatible(doc.id, identity):
            raise ProcessingAllowanceUnavailableError(doc.id, "embedding", "changed")
        if (
            self._config.abstraction.enabled
            and projection.text.strip()
            and await self._abstract_decision(doc, projection.discovery_evidence) == "scope_changed"
            and not await self._continue_over_rewritten_copy(
                doc, projection.discovery_evidence, written_hash or copies.expected(doc)
            )
        ):
            raise ProcessingAllowanceUnavailableError(doc.id, "abstract", "changed")

    async def _continue_over_rewritten_copy(
        self, doc: Document, package: EvidencePackage | None, written_hash: str
    ) -> bool:
        """Open one abstract allowance when only SAGE's own new copy differs.

        A store that stamps its uploads gives every copy other bytes, so writing
        an unchanged source again changes the digest the abstract allowance is
        scoped to. That is no reason to refuse the document. It holds only for
        the copy SAGE recorded writing, and only when the allowance covers this
        run once the digest it was opened for is put back: a copy something else
        changed, another adapter version, configuration or limit still refuses.
        Whether SAGE wrote the right source is not asked here: a restore that
        could not verify what it was given says so in its own report.

        The embedding allowance is scoped to the delivered bytes alone, so it
        still covers the run and is left as it is.

        Returns:
            Whether the difference was only that, and the allowance is now open.
        """
        if package is None:
            return False
        configuration = json.loads(package.identity.configuration_json)
        inspected = configuration["inspected_source_hash"]
        if inspected != written_hash:
            return False
        earlier = await self._content_store.read_abstraction_evidence(doc.id)
        if earlier is None:
            return False
        replaced = json.loads(earlier.identity.configuration_json).get("inspected_source_hash")
        if replaced is None or replaced == inspected:
            return False
        configuration["inspected_source_hash"] = replaced
        as_opened = dataclasses.replace(
            package,
            identity=dataclasses.replace(
                package.identity,
                configuration_json=json.dumps(
                    configuration, sort_keys=True, separators=(",", ":"), allow_nan=False
                ),
            ),
        )
        if await self._abstract_decision(doc, as_opened) == "scope_changed":
            return False
        # The attempt tells the same two copies met again later from a retry.
        await self._open_allowances(
            doc.id,
            f"retained copy {replaced} written again as {inspected} after attempt "
            f"{doc.processing_coverage.attempt}",
            embedding=False,
        )
        return True

    def _splits(self, projection: ProjectionResult, doc_type: str | None) -> bool:
        """Whether a projection's paragraphs are stored apart for a document of this type.

        Passages an adapter supplies are kept as it made them, and a recording
        has no text to split.
        """
        return (
            projection.passages is None
            and projection.text_bearing
            and any(
                entry.split_paragraphs
                for entry in self._config.document_types.doc_types
                if entry.value == doc_type
            )
        )

    def _split_for_type(self, projection: ProjectionResult, doc_type: str | None) -> None:
        """Settle on the projection how it is divided, by the type as declared now.

        The projection carries the answer to the work it is queued for, so a later
        change to the type or the document reaches only processing asked for after it.
        """
        projection.split_paragraphs = self._splits(projection, doc_type)

    async def _embedding_identity(
        self, doc: Document, projection: ProjectionResult
    ) -> ProcessingIdentity:
        """The scope an embedding allowance must have been opened for to cover this projection."""
        selection = await _run_passage_work(
            lambda: select_passages([], projection, self._embedding, doc.source_content_hash)
        )
        return selection.identity

    async def _embedding_scope_covers(self, doc: Document, projection: ProjectionResult) -> bool:
        """Whether the document's embedding allowance was opened for this projection."""
        return await self._content_store.embedding_scope_is_compatible(
            doc.id, await self._embedding_identity(doc, projection)
        )

    async def _keep_served_abstract(
        self, document_id: str, attempt: int, refusal: AbstractAllowanceUnavailable
    ) -> bool:
        """Finish a pipeline run that may not generate, keeping the served abstract.

        The passages are already the new ones. The abstract keeps the generation
        that made it, and coverage records that this run did not make another.

        Returns:
            False when the document has no abstract to keep, or the allowance
            was opened for another scope: the abstract made under it does not
            describe this run.
        """
        if refusal.reason != "spent":
            return False
        doc = await self._store.get_document(document_id)
        if doc is None or not doc.semantic_abstract:
            return False
        evidence = doc.processing_coverage.abstraction_evidence
        kept = evidence.model_copy(
            update={
                "scope": "limited",
                "limitations": [
                    "abstract_not_regenerated_allowance_spent",
                    *evidence.limitations,
                ][:16],
            }
        )
        if not await self._content_store.publish_processing(
            document_id, attempt, {"abstraction_evidence": kept}
        ):
            raise _SupersededProcessing("stale kept abstract")
        await self._stamp_pipeline_status(
            document_id, PipelineStatus.ABSTRACTION_COMPLETE, expected_attempt=attempt
        )
        return True

    async def _abstract_package(
        self,
        document_id: str,
        doc_type: str | None,
        attempt: int,
        package: EvidencePackage | None,
    ) -> None:
        prepared = self._prepare_generation(package, doc_type)
        if not await self._content_store.publish_processing(
            document_id, attempt, {"abstraction_evidence": prepared.request.evidence}
        ):
            raise _SupersededProcessing("stale abstraction evidence")
        if not prepared.provider_text:
            await self._stamp_pipeline_status(
                document_id, PipelineStatus.ABSTRACTION_SKIPPED, expected_attempt=attempt
            )
            return
        if prepared.input_tokens > self._config.abstraction.max_input_tokens:
            raise AbstractionAllowanceExhausted(
                "complete protected abstraction prompt exceeds per-call input allowance"
            )
        decision = await self._content_store.admit_abstraction(
            document_id,
            attempt,
            prepared.request.identity,
            prepared.input_tokens,
            prepared.target_tokens,
            **self._abstract_limits(),
        )
        if decision == "stale":
            raise _SupersededProcessing("stale abstraction admission")
        if decision != "admitted":
            raise AbstractAllowanceUnavailable(decision)
        try:
            await self._generate_and_publish(document_id, doc_type, attempt, package, prepared)
        except _SupersededProcessing:
            raise
        except Exception as exc:
            if (claim := self._inflight.get(document_id)) is not None:
                claim.generation_error = exc
            raise

    async def _generate_and_publish(
        self,
        document_id: str,
        doc_type: str | None,
        attempt: int,
        package: EvidencePackage,
        prepared: _PreparedGeneration,
    ) -> None:
        """Make the admitted provider call and serve what it returns."""
        abstract = await self._generate_abstract_text(
            prepared.provider_text,
            doc_type,
            document_id=document_id,
            target_tokens=prepared.target_tokens,
        )
        if prepared.publication_budget is not None:
            from sage.services.abstraction_publication import compose_publication

            publication = compose_publication(
                package,
                prepared.request,
                abstract,
                prepared.publication_budget,
                attempt,
                prepared.calibration_refs,
            )
            await self._publish_abstract(
                document_id,
                publication.text,
                attempt,
                quality=publication.quality,
                candidate=publication.candidate,
            )
        else:
            await self._publish_abstract(document_id, abstract, attempt)
        await self._stamp_pipeline_status(
            document_id, PipelineStatus.ABSTRACTION_COMPLETE, expected_attempt=attempt
        )

    @cancelled_once
    async def recompute_pipeline(
        self,
        document_id: str,
        *,
        reprocessing_decision: str | None = None,
        only_if_changed: bool = False,
    ) -> dict:
        """Re-run Stages 1-3 against an existing document via the abstraction queue.

        Operator-facing repair for a document stuck non-terminal with stale or
        missing chunks. Re-projects from the document's ``source_path``
        synchronously (so adapter/source errors surface in the caller's
        response envelope rather than as a FAILED stamp), claims the document,
        retains the served chunks until replacement publication, and enqueues
        a Stage 2-3 job onto the worker.

        Per-document single-flight: a second concurrent caller against the same
        ``document_id`` raises ``RecomputePipelineAlreadyInFlightError`` rather
        than queueing.

        Args:
            document_id: ID of the document to re-run.
            reprocessing_decision: Why the document is processed again. A reason
                not already given for it opens one fresh
                embedding and one fresh abstract allowance.

        Returns:
            Dict with status='recompute_pipeline_started', document_id,
            and dispatched_at.

        Raises:
            DocumentNotFoundError: Document does not exist.
            AdapterNotFoundError: No adapter registered for the document's
                source_type.
            AdapterConfigInvalidError: the source adapter refused a value in
                the vault's adapter_defaults.
            SourceFileNotFoundError: Source file resolved from
                ``document.source_path`` does not exist on disk.
            RecomputePipelineAlreadyInFlightError: Abstraction work is already
                queued or in flight for this document_id, or other work on the
                document, a title or tag edit included, was accepted after this
                call read it. Nothing was changed.
            ProcessingAllowanceUnavailableError: the adapter version or
                configuration is not the one the document's embedding or
                abstract allowance was opened for, or the retained bytes are not those ingested,
                which no reprocessing decision covers.
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)

        if only_if_changed and doc.pipeline_status not in TERMINAL_PIPELINE_STATUS_VALUES:
            raise RecomputePipelineAlreadyInFlightError(
                document_id, datetime.now(timezone.utc), overtaken=True
            )

        adapter = self._adapters.get(doc.source_type)
        if adapter is None:
            raise AdapterNotFoundError(doc.source_type)

        if doc.source_path is None:
            raise SourceFileNotFoundError("(none)")
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        vault_source_store = resolve_stack_vault_source_store(get_stack_config())

        async with self._claim_until_queued() as held:
            self.refuse_during_migration()
            existing = self._take_claim(held, document_id, "recompute")
            if existing is not None:
                raise RecomputePipelineAlreadyInFlightError(document_id, existing.start_time)

            # Stage 1 (projection) runs synchronously so adapter / source errors
            # surface in the caller's response envelope rather than as a FAILED
            # stamp on the document. The source is read through the active
            # vault-source binding so re-projection works under a non-filesystem
            # store after a restart (CAS-ADR-043).
            start_time = datetime.now(timezone.utc)
            merged_config = self._merge_adapter_config(doc.source_type, doc.adapter_config)

            def refuse_changed_source() -> None:
                raise ProcessingAllowanceUnavailableError(
                    document_id, "embedding", "source_changed"
                )

            async with self._project_source(
                vault_source_store, storage_root, doc.source_path
            ) as project_path:
                # This caller named a document, not a path, so the record's own
                # vault-relative source_path is the spelling it can relate to
                # what it asked for.
                with (
                    _refuse_unreadable_source(doc.source_type, doc.source_path),
                    _translate_projection_failure(project_path, doc.source_path),
                    _refuse_adapter_config(doc.source_type),
                ):
                    projection = await _run_inspected_projection(
                        adapter,
                        project_path,
                        merged_config,
                        source_hash=doc.source_content_hash,
                        retained_doc=doc,
                        evidence_store=None if vault_source_store.has_local_tree else self._store,
                        on_mismatch=refuse_changed_source,
                    )
            doc_type = doc.doc_type
            while True:
                # Judged again when the type is edited meanwhile to one that
                # splits paragraphs otherwise.
                self._split_for_type(projection, doc_type)
                guard = {}
                if only_if_changed:
                    if TEXT_RECOGNITION_FAILED in projection.projection_limitations:
                        # Recording this reader's version would end the search for
                        # documents whose pages it has yet to read.
                        return {"status": "recognition_failed", "document_id": document_id}
                    requires_abstract = self._config.abstraction.enabled and bool(
                        projection.text.strip()
                    )
                    coverage = doc.processing_coverage
                    comparison = await self.compare_passages(
                        document_id, projection, as_recorded=False
                    )
                    gaps = set(projection.projection_limitations)
                    if (
                        projection.projection_complete is False
                        or (doc.source_type == "xlsx" and projection.projection_complete is None)
                        or any(
                            str(t).endswith(":truncated")
                            for t in projection.metadata.get("adapter_tags", [])
                        )
                    ):
                        gaps.add("adapter_projection_limited")
                    settled = doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE or (
                        doc.pipeline_status == PipelineStatus.ABSTRACTION_SKIPPED
                        and not requires_abstract
                    )
                    current = await self._store.get_document(document_id)
                    if current is None:
                        raise DocumentNotFoundError(document_id)
                    if self._splits(projection, current.doc_type) != projection.split_paragraphs:
                        doc_type = current.doc_type
                        continue
                    if (
                        current.processing_coverage.attempt != coverage.attempt
                        or current.pipeline_status != doc.pipeline_status
                    ):
                        raise RecomputePipelineAlreadyInFlightError(
                            document_id, start_time, overtaken=True
                        )
                    if (
                        settled
                        and comparison == "same"
                        and gaps.issubset(coverage.projection.limitations)
                        # Only a new publication clears it, even when no text was gained.
                        and TEXT_RECOGNITION_FAILED not in coverage.projection.limitations
                        and "abstract_not_regenerated_allowance_spent"
                        not in coverage.abstraction_evidence.limitations
                        and _LOST_VECTOR_LIMITATIONS.isdisjoint(
                            coverage.passage_embeddings.limitations
                        )
                    ):
                        await self._stamp_examined(
                            document_id, projection.adapter_version, expected=doc
                        )
                        return {"status": "unchanged", "document_id": document_id}
                    guard["expected_pipeline_status"] = doc.pipeline_status
                # Before the lock: it waits for the worker every document shares.
                identity = await self._embedding_identity(doc, projection)
                admission = (
                    self._content_store.recompute_admission(self._store, document_id)
                    if only_if_changed and reprocessing_decision is not None
                    else contextlib.nullcontext()
                )
                # Locked first, as every other writer of the document's row does.
                async with self._locks.lock(document_id), admission:
                    current = await self._store.get_document(document_id)
                    if current is None:
                        raise DocumentNotFoundError(document_id)
                    if self._splits(projection, current.doc_type) != projection.split_paragraphs:
                        doc_type = current.doc_type
                        continue
                    if reprocessing_decision is not None:
                        if only_if_changed:
                            try:
                                await self._open_allowances(
                                    document_id,
                                    reprocessing_decision,
                                    expected_attempt=doc.processing_coverage.attempt,
                                )
                            except DocumentNotFoundError:
                                if await self._store.get_document(document_id) is None:
                                    raise
                                raise RecomputePipelineAlreadyInFlightError(
                                    document_id, start_time, overtaken=True
                                ) from None
                        else:
                            await self._open_allowances(document_id, reprocessing_decision)
                    try:
                        await self._refuse_uncovered_indexing(doc, projection, identity=identity)
                        if only_if_changed and requires_abstract:
                            await self._refuse_uncovered_abstract(
                                doc, projection.discovery_evidence
                            )
                    except ProcessingAllowanceUnavailableError as refusal:
                        # A row that is gone reads as an allowance for another scope.
                        try:
                            current = await self._store.get_document(document_id)
                        except Exception:
                            raise refusal from None
                        if current is None:
                            raise DocumentNotFoundError(document_id) from None
                        raise
                    # Against the row this call read: work accepted since keeps the document.
                    held.before, held.admitting = doc.processing_coverage.attempt, True
                    admitted = await self._store.update_document(
                        document_id,
                        {
                            "pipeline_status": PipelineStatus.PROJECTION_COMPLETE.value,
                            "pipeline_error": None,
                            "adapter_version": projection.adapter_version,
                            "projected_at": start_time.isoformat(),
                            "updated_at": start_time.isoformat(),
                            # Written even when null, so none outlives its projection.
                            "media_properties": projection.media_properties,
                        },
                        advance_version=False,
                        processing_stage="indexing",
                        expected_processing_attempt=held.before,
                        **guard,
                    )
                    if admitted is None:
                        held.admitting = False
                        if await self._store.get_document(document_id) is None:
                            raise DocumentNotFoundError(document_id)
                        raise RecomputePipelineAlreadyInFlightError(
                            document_id, start_time, overtaken=True
                        )
                break
            self._record_admission(held, admitted.processing_coverage.attempt)
            # Keep the served generation during replacement work.
            self._hand_over(
                held,
                _AbstractionJob(
                    document_id=document_id,
                    projection=projection,
                    doc_type=doc.doc_type,
                    processing_attempt=admitted.processing_coverage.attempt,
                ),
            )

        logger.info("recompute_pipeline enqueued for %s at %s", document_id, start_time.isoformat())
        return {
            "status": "recompute_pipeline_started",
            "document_id": document_id,
            "dispatched_at": start_time.isoformat(),
        }

    @observe_operation("reproject")
    async def _reproject_from_source(
        self, document_id: str, attempt: int | None = None, *, checkpoint: bool = True
    ) -> ProjectionResult:
        """Stage 1 for the startup-recovery path: re-project a document from
        its source file while retaining served chunks.

        Used when passages are missing or belong to a projection older than
        the latest completed adapter run (e.g. interrupted replacement). Raises
        if the document, adapter, or source file is missing -- the worker treats
        that as an attempt failure
        and ultimately stamps FAILED. ``checkpoint=False`` leaves the stored
        stage as it is until there is a projection to index.

        Interrupted work did not keep how it was to split paragraphs. Its
        allowance tells: the type's setting as it is now, if the allowance covers
        that, and otherwise the way the stored passages were made. Restoring lost
        vectors (``checkpoint=False``) always keeps the stored way.
        """
        await self._stamp_pipeline_status(
            document_id,
            PipelineStatus.INDEXING_IN_PROGRESS,
            expected_attempt=attempt,
            processing_stage="indexing" if checkpoint else None,
        )
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(document_id)
        adapter = self._adapters.get(doc.source_type)
        if adapter is None:
            raise AdapterNotFoundError(doc.source_type)
        if doc.source_path is None:
            raise SourceFileNotFoundError("(none)")
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        vault_source_store = resolve_stack_vault_source_store(get_stack_config())
        merged_config = self._merge_adapter_config(doc.source_type, doc.adapter_config)
        async with self._project_source(
            vault_source_store, storage_root, doc.source_path
        ) as project_path:
            # Reaches a reader as the document's own ``pipeline_error`` rather
            # than as a response, which makes the respelling matter more, not
            # less: a stamped message outlives the call that produced it.
            with _translate_projection_failure(project_path, doc.source_path):
                projection = await _run_inspected_projection(
                    adapter,
                    project_path,
                    merged_config,
                    source_hash=doc.source_content_hash,
                    retained_doc=doc,
                    evidence_store=None if vault_source_store.has_local_tree else self._store,
                )
        recorded = paragraphs_were_split(doc.processing_coverage)
        current = self._splits(projection, doc.doc_type)
        for split in (current, recorded) if checkpoint else (recorded,):
            projection.split_paragraphs = split
            if await self._embedding_scope_covers(doc, projection):
                break
        else:
            # Before the stamp: the served passages stay, and so does the
            # version of the adapter that made them.
            raise EmbeddingScopeChangedError
        now = datetime.now(timezone.utc)
        await self._stamp_pipeline_status(
            document_id,
            PipelineStatus.PROJECTION_COMPLETE,
            {
                "pipeline_error": None,
                "adapter_version": projection.adapter_version,
                "projected_at": now.isoformat(),
                "updated_at": now.isoformat(),
            },
            expected_attempt=attempt,
        )
        # Keep the served generation during replacement work.
        return projection

    async def _retain_or_reuse(
        self,
        store: "VaultSourceStore",
        storage_root: Path,
        source_path: Path,
        delivered_hash: str,
        *,
        request: IngestRequest,
        predecessor: Document | None = None,
        force_target: Document | None = None,
        location_chosen: bool = False,
        retention: _SourceRetention,
    ) -> tuple[str, bool]:
        """Retain a delivered source, or reuse the copy already holding those bytes.

        Asks the graph store whether any document holds the bytes now in hand.
        If one does, and the store still holds its copy, that document's
        retained path is reused and the retain is skipped: re-delivering an
        unchanged source leaves the store exactly as it was.

        A force re-ingest has already resolved the record it acts on, and
        that record's own copy is the one reused. Asking the lookup again
        could name a different holder of the same bytes, and the re-ingest
        would then either be refused for a path that is not its record's, or
        move its record onto another document's file.

        Keyed on content -- the delivered digest, or a retained copy's, through
        the lookup the duplicate refusal asks -- rather than on where this source
        would land, because the two answer different questions. A path-keyed check sees
        only the un-disambiguated destination, so it misses a document that a
        name collision moved aside -- and re-delivering *that* document's bytes
        would fall through to a retain that rewrites its copy while duplicate
        detection then declines the ingest, leaving the record describing a copy
        that no longer exists. Content identity has no such blind spot: it finds
        the document wherever its bytes were actually put.

        This is the filesystem binding's own identical-content rule -- same
        content, reuse -- resolved against the recorded digests instead of
        against the retained bytes. Only recorded digests can answer it for a
        binding that rewrites its copy at rest (CAS-ADR-043), where the retained
        bytes no longer hash to what produced them.

        Falls through to ``retain_source`` whenever reuse is not certain -- no
        document with these bytes, or one whose stored copy has since gone
        missing, or whose path a document of other bytes names too. An unforced
        call that would store a copy of bytes a document already holds is
        refused here instead, since its copy would belong to no document.

        The binding chooses among names by the files it sees. This adds what
        the records say: a name that a document of other bytes holds is not
        used even while its file is missing, so that the document can still be
        restored there. A forced re-ingest that did not name its document may
        only put the copy back where the record has it; anywhere else would
        move a record the caller did not confirm, and is refused before
        anything is stored. So is one whose recorded file a document of other
        bytes names too, since only moving it would separate them.

        Reuse is reserved for an *external* source, where the caller is
        delivering bytes and has expressed no opinion about where they land. A
        caller naming a vault-relative path (``location_chosen``) has chosen a
        location, and reusing a different path holding the same content would
        override that choice rather than save a write.

        Returns the vault-relative path together with whether a retain actually
        ran. The caller needs that second value: the as-stored digest it records
        describes bytes only a retain can have changed, so refreshing that digest
        after a reuse would attribute the stored copy's current contents to a
        write that never happened -- and where the copy had drifted, that is
        precisely what would launder the drift into the record and take the
        integrity audit green over it.

        The reuse takes the record's word for what the stored copy holds rather
        than re-reading it to confirm. Confirming would cost a full read of the
        retained bytes on every ingest -- for a remote store, a network
        round-trip of the whole file -- to defend against a store mutated by
        something other than SAGE, which the binding contract excludes and the
        source-file integrity audit detects. Should it happen anyway, the
        re-delivery leaves the altered copy alone and the audit goes on reporting
        it mismatched, which is the outcome to want: the operator's evidence that
        something else wrote to the store is not quietly erased.

        A re-delivery is therefore not a repair, and deliberately remains one:
        neither an unforced nor a forced ingest may restore a drifted copy, since
        an ingest that silently repaired would erase that evidence for every
        caller who never asked. Repair is a separate operation the operator
        invokes on purpose, against the copy the integrity audit named -- it
        writes the bytes back at the path the record already holds, through the
        port's ``write_source``, rather than offering them to ``retain_source``,
        which sees only that the bytes at its target differ from the ones offered
        and disambiguates to a second path rather than overwriting.
        """
        from sage.vault_source_binding import NameClaims, SourceNamesTakenError

        vault_id = self._config.vault.id
        # Otherwise reuse follows the same rule the duplicate refusal asks
        # under, so both name the same record. It resolves to one holder
        # rather than scanning them all: a retired sibling whose retained copy
        # survives while the surviving record's is missing is not reused, and
        # this falls through to a fresh retain -- the
        # fall-through-when-not-certain discipline the rest of this method
        # already follows.
        with span("retain.lookup"):
            existing_id = (
                force_target.id
                if force_target is not None
                else (
                    await self._store.find_documents_by_hashes(
                        [delivered_hash],
                        prefer_lifecycle_statuses=(
                            self._config.lifecycle.supersession_surviving_states()
                        ),
                    )
                ).get(delivered_hash)
            )
            existing = (
                await self._store.get_document(existing_id) if existing_id is not None else None
            )
        names = store.candidate_source_paths(vault_id, storage_root, source_path, delivered_hash)
        own_key = source_path_key(force_target.source_path) if force_target is not None else None
        held_names = names if existing is None else [*names, existing.source_path]
        # For a local file named by a relative path the bytes have already
        # been read. Reserve the actual candidates before checking reuse.
        if retention.confirm is not None:
            await retention.release()
        retention.confirm = await retention.stack.enter_async_context(
            self._store.reserve_source_names(
                held_names,
                functools.partial(retention.safe_after_removal, vault_id),
                retention.resolve,
            )
        )
        barred: set[str] = set()
        reuse_only: set[str] = set()
        for key, holders in (
            await self._store.find_source_path_holders(held_names, retention.resolve)
        ).items():
            others = [
                h for h in holders if force_target is None or h.document_id != force_target.id
            ]
            strangers = [h.document_id for h in others if not h.made_from(delivered_hash)]
            if strangers and key == own_key and force_target and request.document_id is None:
                raise SourcePathSharedError(
                    "reingest", force_target.source_path, strangers, force_target.id
                )
            if strangers:
                barred.add(key)
            elif others and key != own_key:
                reuse_only.add(key)
        if force_target is not None and request.document_id is None:
            reuse_only.update({source_path_key(name) for name in names} - {own_key})
        claims = NameClaims(frozenset(barred), frozenset(reuse_only), retention.record)

        if existing is not None and not location_chosen and not claims.bars(existing.source_path):

            def reusable(path: str) -> bool:
                return (
                    store.source_exists(vault_id, storage_root, path)
                    # A link at the recorded path is not a present retained copy.
                    # ``source_exists`` resolves one, so without this the reuse hands
                    # back a path whose bytes live wherever the link's owner points --
                    # and which the write side refuses -- confirming as healthy the
                    # very state a re-delivery is the natural moment to surface.
                    # Falling through sends the bytes to ``retain_source``, whose own
                    # guard refuses rather than writing through the link.
                    and not store.source_is_symlink(vault_id, storage_root, path)
                    # Nor is a path that resolves outside the vault's source tree.
                    # The same shape of mistake one level up: reuse would hand back a
                    # path every later read follows out of the tree, and which the
                    # write side likewise refuses. Falling through reaches
                    # ``retain_source``, whose containment guard refuses rather than
                    # landing the copy outside the vault while the returned
                    # vault-relative path claims it is inside.
                    and not store.source_is_out_of_root(vault_id, storage_root, path)
                )

            if await run_source_work(lambda: reusable(existing.source_path)):
                return existing.source_path, False
        if (
            existing is not None
            and not request.force
            and (not location_chosen or not store.has_local_tree or claims.bars(names[0]))
        ):
            if predecessor is not None and _carries_hash(predecessor, delivered_hash):
                raise IdenticalContentSupersedeError(predecessor.id, delivered_hash)
            raise await self._duplicate_content(existing.id, delivered_hash)
        if (
            force_target is not None
            and not store.has_local_tree
            and force_target.source_type in copies.OFFICE
            and own_key in {source_path_key(name) for name in names} - barred
        ):
            await self._store.update_document(
                force_target.id, {"retained_package": None}, advance_version=False
            )
        try:
            return await run_source_work(
                lambda: store.retain_source(
                    vault_id, storage_root, source_path, delivered_hash, claims
                )
            ), True
        except SourceNamesTakenError:
            if force_target is None or request.document_id is not None:
                raise
            raise ForceReingestPathMismatchError(
                resolved_id=force_target.id,
                resolved_source_path=force_target.source_path,
                incoming_source_path=next((n for n in names if not claims.bars(n)), names[0]),
                content_hash=delivered_hash,
            ) from None

    async def _refuse_shared_resident(
        self, source_path: str, recorded_hash: str, document_id: str | None
    ) -> None:
        """Refuse to re-project a stored file that documents of different bytes name.

        Their records cannot say whose source the file holds, so whichever was
        picked could be given another's text.
        """
        by_key = await self._store.find_source_path_holders([source_path])
        holders = [holder for named in by_key.values() for holder in named]
        if all(holder.made_from(recorded_hash) for holder in holders):
            return
        pinned = next((h.document_id for h in holders if h.document_id == document_id), None)
        raise SourcePathSharedError(
            "reingest",
            source_path,
            [h.document_id for h in holders if h.document_id != pinned],
            pinned,
        )

    def _contained_local_source(
        self,
        store: "VaultSourceStore",
        storage_root: Path,
        source: str,
        reported_source: str,
    ) -> Path | None:
        """Resolve a relative source on the local tree, or ``None``.

        A relative source names a location in the vault's source tree, so
        before anything reads it the path is resolved through links and
        required to land strictly under ``storage_root``; one that does not
        is refused with :class:`VaultRootEscapeError` whether or not anything
        exists there, so the refusal says nothing about the host's files.
        A binding with no local tree keeps every source
        in its store, so the local disk is not consulted at all: the path is
        held to the plain vault-relative shape the store addresses, refusing
        a walk out of the tree before any lookup, and ``None`` sends the
        caller to the store-resident branch. ``None`` likewise when the
        contained path holds no file.
        """
        from sage.vault_source_binding import (
            normalize_vault_relative,
            resolve_and_assert_within_root,
        )

        if not store.has_local_tree:
            normalize_vault_relative(source)
            return None
        if "\0" in source:
            # No file can have such a path, and resolving it raises.
            return None
        resolved = resolve_and_assert_within_root(
            storage_root / source, storage_root, display=reported_source
        )
        return resolved if _is_present(resolved) else None

    @contextlib.asynccontextmanager
    async def _project_source(
        self, store: "VaultSourceStore", storage_root: Path, source_path: str
    ) -> AsyncIterator[Path]:
        """Yield a local filesystem path to project a retained source from.

        A retained source in the filesystem binding's local tree is projected in place.
        Under a non-filesystem binding -- where no local copy survives a restart
        -- the bytes are pulled back through the vault-source port and staged to a
        temporary file carrying the source's original basename, so the adapter's
        filename-derived title and tier3 extraction are unchanged. Routing
        projection through the port keeps projection and chunk repair working
        under the document-store binding (CAS-ADR-043).
        """
        vault_id = self._config.vault.id
        local = storage_root / source_path
        if store.has_local_tree and _is_present(local):
            yield local
            return
        staging = Path(tempfile.mkdtemp(prefix="sage-project-"))
        staged = staging / Path(source_path).name

        def fetch() -> None:
            with span("store.exists"):
                present = store.source_exists(vault_id, storage_root, source_path)
            if not present:
                raise SourceFileNotFoundError(source_path)
            with span("store.read_back"):
                staged.write_bytes(store.read_source(vault_id, storage_root, source_path))

        try:
            await run_source_work(fetch)
            yield staged
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _resolve_ingest_doc_type(
        request: IngestRequest,
        parsed: ParsedMetadata | None,
        predecessor: Document | None,
        reused: Document | None = None,
    ) -> str:
        """Pre-resolve the doc_type an ingest will write.

        The chain ``_compute_metadata_field_updates`` applies: caller >
        filename parse > the reused record's own doc_type on a force
        re-ingest > predecessor inheritance > "misc". The reused record
        ranks above the predecessor because the merge starts from it, so
        inheritance only fills a field it leaves empty. Resolved ahead of
        the write so tier3 validation and the retype guard read the value
        the write will carry, and a tier3_schema_violation never commits
        a row.
        """
        caller_meta = request.metadata or {}
        caller_dt = caller_meta.get("doc_type")
        if isinstance(caller_dt, str) and caller_dt:
            return caller_dt
        if parsed is not None and parsed.doc_type:
            return parsed.doc_type
        if reused is not None and reused.doc_type:
            return reused.doc_type
        if predecessor is not None and predecessor.doc_type:
            return predecessor.doc_type
        return "misc"

    def _validate_caller_doc_type(self, request: IngestRequest) -> None:
        """Refuse a caller-named doc_type the vault does not declare.

        The same rule ``MetadataService`` applies to ``request.doc_type``
        on the update path, and the same error. Until this ran at ingest
        the two doors disagreed: a misspelled doc_type was refused on an
        update and committed on an ingest, so the vocabulary held
        everywhere except where values first enter.

        Scoped to what the *caller* named, not to the resolved value, and
        the other three rungs of the precedence chain are each excluded
        for their own reason. The fallback is a literal SAGE substitutes
        when nothing resolved, not a claim anyone made about the document,
        and a vault need not declare it -- gating it would refuse every
        ingest that names no doc_type at all on such a vault. A
        predecessor's value is already in the vault, so refusing to
        inherit it would strand a supersession behind a rule its own
        chain predates. A filename-inferred value comes from the vault's
        own ``code_to_doc_type`` map, so an undeclared one there is a
        defect in the configuration rather than in the call, and belongs
        to config load rather than to this path.
        """
        caller_doc_type = (request.metadata or {}).get("doc_type")
        if caller_doc_type is None:
            return
        valid = self._config.valid_doc_type_values()
        if caller_doc_type not in valid:
            raise InvalidDocTypeError(caller_doc_type, valid)

    def _validate_ingest_landing_state(self) -> None:
        """Refuse to land a fresh document in the relocated state.

        The engine reserves the relocated state to the one action that
        carries a relocation pointer, because a document resting there
        with nothing naming its destination is the shape the state exists
        to rule out and no transition leaves the state to repair it
        (CAS-ADR-050). An ingest carries no such pointer -- the
        destination half records where the document *came from*, not
        where it went -- so a configuration landing ingests there would
        insert exactly that document on every call.

        Checked here rather than trusted to the configuration validator,
        which refuses such a table on write but loads one leniently: a
        rejected file would drop its vault from the registry and out of
        reach of the surfaces that could repair it, so a vault can be
        serving this table right now. The same reasoning, and the same
        error, as the reservation the lifecycle service holds on the
        transition side.
        """
        landing = self._transition_table.ingest_landing_state()
        if landing != RELOCATED_STATE:
            return
        raise ReservedTransitionError(
            INGESTION_PSEUDO_STATE,
            "ingest",
            landing,
            f"only '{RELOCATION_ACTION}' may land a document in "
            f"'{RELOCATED_STATE}', and an ingest carries no relocation "
            "pointer, so landing one there would rest it in the state "
            "naming nowhere",
        )

    def _refuse_retype_out_of_scope(self, existing: Document, new_doc_type: str | None) -> None:
        """Refuse a re-ingestion that would retype a document out of its state's scope.

        A re-ingestion rewrites the resolved doc_type onto the record it
        reuses, so it may not leave a document in a state its new doc_type
        cannot hold, any more than a metadata patch may (CAS-ADR-054). The
        real run and its dry-run preview both ask here, so they refuse alike.
        """
        state_scope = self._config.lifecycle.state_scope(existing.lifecycle_status)
        if (
            new_doc_type != existing.doc_type
            and state_scope is not None
            and new_doc_type not in state_scope
        ):
            raise LifecycleStateNotApplicableError(
                existing.lifecycle_status, new_doc_type, state_scope
            )

    async def _resolve_force_target(
        self, request: IngestRequest, provenance_hash: str
    ) -> Document | None:
        """The record a force re-ingest acts on, refused when it is of another type.

        A record keeps the source type it was ingested as, so bytes projected as
        another type would leave it describing passages its adapter did not make.
        """
        target = await self._find_force_target(request, provenance_hash)
        if target is not None and target.source_type != request.source_type:
            raise ForceReingestSourceTypeMismatchError(
                target.id, str(target.source_type), str(request.source_type)
            )
        return target

    async def _find_force_target(
        self, request: IngestRequest, provenance_hash: str
    ) -> Document | None:
        """Return the record a force re-ingest of these bytes acts on.

        The one answer every site of a force re-ingest uses -- the check made
        before an upload, the preview, retention and the run -- so none of
        them can reuse, validate against or retain for a different record
        than another. None when the call is not forced, or when no document
        carries the hash and the re-ingest creates one.

        A pin names the record. It is checked against the pinned document's
        own digests rather than against the hash lookup, which collapses
        several holders of one hash to a single representative and so cannot
        confirm any other holder. A pin naming a document that does not carry
        the hash -- or no document at all -- is refused, whether or not
        anything else holds the bytes: honoring the call any other way would
        write to a record the caller did not name. The representative is
        looked up only to name it in that refusal.

        Without a pin, the record is the lookup's representative when it was
        delivered these bytes. The lookup ranks a surviving version first, so
        the representative can instead be a record keeping these bytes only
        as its retained copy while another, retired, record was made from
        them; asked again without the lifecycle preference, the lookup ranks
        delivered-digest matches first, and a record found there is the one
        reused.

        A record holding the bytes only as its retained copy is never
        reused, pinned or not: its provenance names other bytes, and
        reprocessing the copy under it is a scope change the pipeline's
        allowance refuses without an explicit reprocessing decision.
        """
        if not request.force:
            return None
        if request.document_id is not None:
            pinned = await self._store.get_document(request.document_id)
            if pinned is None or not _carries_hash(pinned, provenance_hash):
                hash_matches = await self._store.find_documents_by_hashes(
                    [provenance_hash],
                    prefer_lifecycle_statuses=(
                        self._config.lifecycle.supersession_surviving_states()
                    ),
                )
                raise ForceReingestPinMismatchError(
                    pinned_id=request.document_id,
                    pinned_content_hash=pinned.source_content_hash if pinned is not None else None,
                    content_hash=provenance_hash,
                    resolved_id=hash_matches.get(provenance_hash),
                )
            if pinned.source_content_hash != provenance_hash:
                raise ForceReingestRetainedCopyError(pinned.id, provenance_hash)
            return pinned
        matches = await self._store.find_documents_by_hashes(
            [provenance_hash],
            prefer_lifecycle_statuses=self._config.lifecycle.supersession_surviving_states(),
        )
        representative_id = matches.get(provenance_hash)
        representative = (
            await self._store.get_document(representative_id) if representative_id else None
        )
        if representative is None or representative.source_content_hash == provenance_hash:
            return representative
        delivered = await self._store.find_documents_by_hashes(
            [provenance_hash], prefer_lifecycle_statuses=frozenset()
        )
        holder_id = delivered.get(provenance_hash)
        holder = await self._store.get_document(holder_id) if holder_id else None
        if holder is not None and holder.source_content_hash == provenance_hash:
            return holder
        raise ForceReingestRetainedCopyError(representative.id, provenance_hash)

    def _validate_relocation_provenance(
        self,
        request: IngestRequest,
        delivered_hash: str | None,
        reported_source: str,
    ) -> None:
        """Hold a destination write to the source its pointer claims.

        A relocation moves a document between vaults without modifying
        it, so the pointer names the bytes that travelled and each half
        proves that against digests it already records (CAS-ADR-050).
        This is the destination half, and it accounts for one value: the
        digest this vault will record for the source. Nothing is followed
        and the origin is never read, so the check is available whichever
        deployment each side sits in.

        Called from both the real path and the preview, which is the
        point of taking ``delivered_hash`` rather than reading it back
        off a projection. The preview retains nothing and therefore
        computes no projection, so an as-stored digest exists on one path
        and not the other; keying on the delivered digest is what lets
        the two reach the same verdict instead of the preview quietly
        admitting a call the run refuses.

        A ``delivered_hash`` of ``None`` is the one branch where nothing
        was hashed and no prior record's provenance could be inherited --
        bytes already resident on the store that this vault never
        ingested. The digest available there describes the retained copy,
        which a binding that rewrites at rest is permitted to make
        different from what produced it (CAS-ADR-043), so comparing
        against it would decide a relocation on evidence about the wrong
        bytes. Refused rather than guessed at.
        """
        if request.relocated_from is None:
            return
        if delivered_hash is None:
            raise RelocationSourceUndeliveredError(reported_source)
        # Canonicalized because one of the two sources of this value is a
        # digest read back off a storage row, which never crossed the
        # typed alias that normalizes spelling. The comparison is an exact
        # string match, so a bare or upper-case spelling would read as a
        # mismatch rather than raise.
        delivered = canonicalize_sha256(delivered_hash)
        claimed = request.relocated_from.source_content_hash
        if claimed != delivered:
            raise RelocationProvenanceMismatchError("relocated_from", claimed, delivered)

    def _validate_declared_digest(
        self,
        request: IngestRequest,
        delivered_hash: str | None,
        reported_source: str,
    ) -> None:
        """Hold the source this call ingests to the digest the caller declared.

        A caller that declares ``sha256`` states which file it means, and the
        declaration means the same wherever the bytes were read: a token bound
        to it at mint already refused other bytes on the upload leg, and this
        holds the co-located read, a redeemed token and a resident source to
        the same answer. Asked beside the relocation guard and from both the
        real path and the preview, for that guard's reasons -- above
        retention, so a refused call leaves no copy behind, and against the
        delivered digest, so the preview and the run agree.

        A ``delivered_hash`` of ``None`` -- resident bytes no document here
        records -- is refused rather than admitted: there is no digest the
        declaration can be held to, and passing it would make the declaration
        mean nothing on exactly the branch it cannot be checked.
        """
        if request.sha256 is None:
            return
        delivered = canonicalize_sha256(delivered_hash) if delivered_hash is not None else None
        if delivered is None or not hmac.compare_digest(request.sha256, delivered):
            raise SourceDigestMismatchError(
                delivered, source=reported_source, declared_sha256=request.sha256
            )

    def _validate_tier3_payload(
        self,
        resolved_doc_type: str,
        tier3: dict,
    ) -> None:
        """Validate a tier3_metadata payload against the resolved doc_type's
        metadata_schema. Raises ``Tier3SchemaViolationError`` when the
        doc_type has no schema declared (strict no-loose-mode) or when the
        payload fails validation. An explicit empty dict against
        a no-schema doc_type is accepted as trivially valid — mirrors the
        carve-out in ``MetadataService._validate_tier3`` so the
        ingest-vs-update behavior stays symmetric for the
        empty-merged-against-no-schema configuration.

        Both refusals carry the doc_type's whole declared requirement
        set, so a caller can satisfy the refusal from the refusal. This
        is not conditioned on ``dry_run``: a real-run failure leaves the
        caller with the same question, and the answer costs a read of
        configuration already in hand.
        """
        validator = self._config.tier3_validator(resolved_doc_type)
        requirements = doc_type_requirements(self._config, resolved_doc_type).model_dump()
        if validator is None:
            if not tier3:
                return
            raise Tier3SchemaViolationError(
                doc_type=resolved_doc_type,
                path="",
                message=(
                    f"doc_type '{resolved_doc_type}' has no metadata_schema "
                    "declared in vault config"
                ),
                instance=tier3,
                requirements=requirements,
            )
        try:
            validator.validate(tier3)
        except jsonschema.ValidationError as exc:
            raise Tier3SchemaViolationError(
                doc_type=resolved_doc_type,
                path=exc.json_path,
                message=describe_violation(exc),
                instance=tier3,
                requirements=requirements,
            ) from exc
        except Exception as exc:  # noqa: BLE001 -- an unsound schema can raise anything
            raise Tier3SchemaViolationError(
                doc_type=resolved_doc_type,
                path="",
                message=describe_inapplicable(exc),
                # A payload too deep to judge is too deep to send back.
                instance=None if isinstance(exc, RecursionError) else tier3,
                requirements=requirements,
            ) from exc

    @staticmethod
    def _build_metadata_updates(metadata: dict[str, str | list[str] | None]) -> dict:
        """Convert caller-supplied metadata dict to document field updates.

        Known fields are mapped to document columns. Unknown fields are
        stored but have no schema-enforced semantics.

        The vocabulary is ``INGEST_METADATA_SPELLINGS``, declared beside the
        request model: the same set decides which spellings inside
        ``metadata`` are a misplaced top-level argument, and a second copy is
        how that guard comes to refuse a key this method reads.
        """
        updates: dict = {}
        for key, value in metadata.items():
            if value is None:
                continue
            if key in _DIRECT_METADATA_FIELDS:
                updates[key] = value
            elif key == "date":
                # Filename-parsed date -> document_date (BH-062)
                updates["document_date"] = value
            elif key == "codes":
                # codes accepts list[str] (per IngestRequest type) or
                # comma-separated string.
                if isinstance(value, list):
                    updates["tags"] = [str(c).strip() for c in value if str(c).strip()]
                else:
                    updates["tags"] = [c.strip() for c in str(value).split(",") if c.strip()]
            elif key == "tags":
                if isinstance(value, list):
                    updates["tags"] = [str(t).strip() for t in value if str(t).strip()]
                else:
                    updates["tags"] = [t.strip() for t in str(value).split(",") if t.strip()]
        return updates

    def _parse_source_filename(
        self, source_path: Path, adapter: SourceType
    ) -> ParsedMetadata | None:
        """Parse the source file's stem using the vault's FilenameParser.

        Returns None when the vault has no filename_extraction pattern
        configured, in which case filename parsing is skipped entirely
        and the adapter's ProjectionResult.title is authoritative (ME-004).

        CAS-ADR-015: metadata extraction is a SAGE-level capability. Any
        ingestion entry point gets uniform behavior without re-implementing
        the parse on the caller side.
        """
        if self._filename_parser is None:
            return None
        adapter_value = adapter.value if isinstance(adapter, SourceType) else str(adapter)
        return self._filename_parser.parse(source_path.stem, adapter=adapter_value)

    def parse_filename(self, filename: str, adapter: SourceType | str) -> ParseFilenameResponse:
        """Side-effect-free filename parse for the parse-filename endpoint.

        Wraps the per-vault FilenameParser without performing an ingest.
        Returns a ParseFilenameResponse whose fields are all null when
        the vault has no filename_extraction.pattern configured. When a
        pattern is configured, fields the parser could not extract are
        null and the codes field is an empty list rather than null.

        The endpoint previews what an ingest of the same filename would
        derive, so the adapter resolves against the same process-wide
        registry ``ingest`` resolves against. Vault configuration declares
        no adapter availability at all (CAS-ADR-046), so there is nothing
        per-vault for either path to consult. Rejecting a source type SAGE
        has no adapter for keeps the preview from handing back suggestions
        for a source that could never be ingested (CAS-ADR-021).

        Raises:
            AdapterNotFoundError: No adapter is registered for ``adapter``.
        """
        if self._adapters.get(adapter) is None:
            raise AdapterNotFoundError(adapter)
        if self._filename_parser is None:
            response = ParseFilenameResponse()
        else:
            adapter_value = adapter.value if isinstance(adapter, SourceType) else str(adapter)
            stem = Path(filename).stem
            parsed = self._filename_parser.parse(stem, adapter=adapter_value)
            response = ParseFilenameResponse(
                title=parsed.title,
                project=parsed.project,
                version_label=parsed.version,
                document_date=parsed.date,
                doc_type=parsed.doc_type,
                codes=list(parsed.codes),
            )
        response.read_meta = response.read_meta.stamped(self._config.fingerprint())
        return response

    @staticmethod
    def _build_metadata_updates_from_parsed(parsed: ParsedMetadata) -> dict:
        """Translate a ParsedMetadata instance into document field updates.

        Title is handled separately by the caller (resolved_title composes
        caller metadata, parse result, and adapter title in priority order).
        This method maps only the non-title fields.
        """
        updates: dict = {}
        if parsed.date is not None:
            updates["document_date"] = parsed.date
        if parsed.project is not None:
            updates["project"] = parsed.project
        if parsed.version is not None:
            updates["version_label"] = parsed.version
        if parsed.codes:
            updates["tags"] = list(parsed.codes)
        if parsed.doc_type is not None:
            updates["doc_type"] = parsed.doc_type
        return updates

    @staticmethod
    def _compute_chain_inheritance(
        field_view: dict,
        predecessor: Document,
        caller_keys: set[str],
    ) -> dict:
        """Per-field gap-fill of doc_type/project/authority_scope from a
        predecessor (CAS-ADR-021). Returns updates only for fields that
        are None on `field_view`, non-None on the predecessor, and not in
        `caller_keys`. Pure function, no mutations.
        """
        updates: dict = {}
        for field in ("doc_type", "project", "authority_scope"):
            pred_value = getattr(predecessor, field, None)
            view_value = field_view.get(field)
            if pred_value is not None and view_value is None and field not in caller_keys:
                updates[field] = pred_value
        return updates

    @staticmethod
    def _compute_adapter_tag_merge(
        current_tags: list[str],
        adapter_tags: list[str],
        adapter_tag_prefixes: list[str],
    ) -> list[str]:
        """Strip current tags whose prefix is in `adapter_tag_prefixes`,
        then dedupe ``[*adapter_tags, *retained]`` preserving order via
        ``dict.fromkeys`` (BH-131, BH-132). Pure function.
        """
        if adapter_tag_prefixes:
            current_tags = [
                t for t in current_tags if not any(t.startswith(p) for p in adapter_tag_prefixes)
            ]
        return list(dict.fromkeys([*adapter_tags, *current_tags]))

    def _compute_metadata_field_updates(
        self,
        *,
        baseline: dict,
        parsed: ParsedMetadata | None,
        caller_metadata: dict[str, str | list[str] | None] | None,
        predecessor: Document | None,
        adapter_tags: list[str],
        adapter_tag_prefixes: list[str],
        needs_review: bool,
        source_modified_at: datetime | None,
        vault_timezone: str,
    ) -> dict:
        """Compose all metadata precedence layers in memory before any
        insert/update touches the store. Closes the partial-
        metadata window that existed when these layers ran as separate
        post-insert ``update_document`` calls.

        Layer order (lowest precedence first):
          1. filename parse
          2. caller-supplied metadata (overwrites filename parse)
          3. chain inheritance (gap-fill only, never overwrites)
          4. adapter-tag merge (composes with current tags, prefix-strip);
             empty caller tags count as current tags, so only the adapter's remain
          5. derived defaults (metadata_confirmed, doc_type, document_date)

        Inheritance and defaults consult ``baseline`` for force-reingest's
        existing-record values so an existing field blocks the "misc"
        default and existing tags participate in the adapter-tag merge.
        """
        field_updates: dict = {}

        if parsed is not None:
            field_updates.update(self._build_metadata_updates_from_parsed(parsed))

        caller_keys: set[str] = set()
        if caller_metadata:
            field_updates.update(self._build_metadata_updates(caller_metadata))
            # A null value means the key was omitted, so it is not a claim on
            # the field and inheritance decides it. The helper's caller_keys
            # rule is its own per-field contract; on this path a claimed field
            # already carries a non-null value in field_view.
            caller_keys = {k for k, v in caller_metadata.items() if v is not None}

        if predecessor is not None:
            field_view = {**baseline, **field_updates}
            inherited = self._compute_chain_inheritance(field_view, predecessor, caller_keys)
            for k, v in inherited.items():
                field_updates.setdefault(k, v)

        if adapter_tags or adapter_tag_prefixes:
            current_tags = list(field_updates.get("tags", baseline.get("tags")) or [])
            field_updates["tags"] = self._compute_adapter_tag_merge(
                current_tags, adapter_tags, adapter_tag_prefixes
            )

        field_updates["metadata_confirmed"] = not needs_review

        resolved_doc_type = field_updates.get("doc_type") or baseline.get("doc_type")
        if not resolved_doc_type:
            field_updates["doc_type"] = "misc"

        resolved_doc_date = field_updates.get("document_date") or baseline.get("document_date")
        if not resolved_doc_date and source_modified_at:
            local_tz = ZoneInfo(vault_timezone)
            field_updates["document_date"] = (
                source_modified_at.astimezone(local_tz).date().isoformat()
            )

        return field_updates

    def _chunk_projection(
        self,
        document_id: str,
        projection: ProjectionResult,
    ) -> list[Chunk]:
        return divide_projection(self._embedding, document_id, projection)

    async def divide_passages_over_input_bound(
        self, *, reprocessing_decision: str | None = None
    ) -> int:
        """Divide every stored section too long for the embedder, vault-wide.

        Stored passages are the durable form of a projection, so a section is
        re-divided from them: the source is not read and nothing is
        re-abstracted. The candidates are found by length, which bounds the
        tokens a passage can occupy, and each is then measured exactly, so a
        document whose passages all fit is left untouched however long they are.

        Each candidate examined is marked with the embedder identity, division
        rule and content hash it was examined under (``passage_division_mark``),
        whether its passages were rewritten, already fit, or are not divided
        here, and a candidate already carrying the current mark is not examined
        again. Only a change of tokenizer, input bound, division rule or content
        re-admits it, so a run after a completed one measures nothing.

        Returns:
            The number of documents whose passages were rewritten.
        """
        # A passage whose embedding input plainly fits by bytes needs no count
        # (see ``fits_embedding_input``). That input is the heading path, a
        # two-byte separator and the content, and the byte test allows two more.
        byte_bound = self._embedding.max_input_tokens - 4
        examined = await self._store.passage_division_examined()
        rewritten = 0
        for document_id in await self._content_store.documents_with_passages_longer_than(
            byte_bound
        ):
            doc = await self._store.get_document(document_id)
            if doc is None:
                continue
            mark = passage_division_mark(self._embedding, doc.source_content_hash)
            if examined.get(document_id) == mark:
                continue
            if await self._divide_stored_passages(
                document_id, reprocessing_decision=reprocessing_decision
            ):
                rewritten += 1
            await self._store.record_passage_division_examined(document_id, mark)
        return rewritten

    @observe_operation("passages.rebuild")
    async def _divide_stored_passages(
        self, document_id: str, *, reprocessing_decision: str | None = None
    ) -> bool:
        """Re-divide one document's stored sections under the embedder's bound.

        The division is ``divide_sections``, the one ingest applies, and it
        splits paragraphs or not as the stored passages did, so the rewritten
        passages are those the document's own ingest would write, except that a
        paragraph already divided keeps the cuts it has. A
        passage's derived fields -- its indexed structure and the document
        scalars stamped on it -- are carried from its section, and the document's
        passages are re-embedded together, since they are replaced together.

        The migration excludes pipeline work, so only a metadata stamp can reach
        a document mid-division; holding the lock stamps take, from read to
        write, makes a stamp land after the rewrite instead of beneath it.

        Returns:
            Whether the passages were rewritten.
        """
        async with self._locks.lock(document_id):
            doc = await self._store.get_document(document_id)
            if doc is None:
                return False
            split = paragraphs_were_split(doc.processing_coverage)
            stored = await self._content_store.get_all_chunks(document_id)
            divided = await _run_passage_work(
                lambda: redivide_stored(
                    self._embedding, document_id, stored, split_paragraphs=split
                )
            )
            if divided is None:
                return False
            if [(c.heading_path, c.content) for c in divided] == [
                (c.heading_path, c.content) for c in stored
            ]:
                return False
            doc = await self._store.get_document(document_id)
            await reindex_passages(
                self._content_store,
                self._embedding,
                doc,
                divided,
                configuration=await self.passage_configuration(doc),
                decision=(
                    f"{reprocessing_decision}:{doc.source_content_hash}:{self._embedding.max_input_tokens}"
                    if reprocessing_decision is not None
                    else None
                ),
            )
            return True

    async def passage_configuration(self, doc: Document) -> dict:
        """The configuration a document's stored passages were made under.

        Its stored evidence recorded that. A document without any predates the
        record, and its next recompute runs under the configuration now in force.
        Whether its paragraphs were split is recorded with the passages.
        """
        evidence = await self._content_store.read_abstraction_evidence(doc.id)
        configuration = (
            self._current_configuration(doc)
            if evidence is None
            else json.loads(evidence.identity.configuration_json)
        )
        return self._as_split(doc, configuration)

    @staticmethod
    def _as_split(doc: Document, configuration: dict) -> dict:
        """``configuration``, naming the way the document's passages were split."""
        if paragraphs_were_split(doc.processing_coverage):
            return {**configuration, "split_paragraphs": True}
        return configuration

    def _current_configuration(self, doc: Document) -> dict:
        """The configuration a recompute of this document would run under now."""
        adapter = self._adapters.get(doc.source_type)
        if adapter is None:
            return {}
        merged = self._merge_adapter_config(doc.source_type, doc.adapter_config)
        return _InspectionSettings.resolve(adapter, merged).configuration()

    async def store_text_before_first_heading(
        self, *, reprocessing_decision: str | None = None
    ) -> tuple[int, list[tuple[str, str]]]:
        """Store the text each document carries before its first heading, vault-wide.

        A document indexed before that text had a passage holds none of it, and
        its stored passages cannot supply it, so the source is re-projected. So is
        a document whose adapter read a heading with no text as a heading, since
        the text under that heading is stored at the empty path, where it reads as
        text under no heading, or at a path with an empty segment. The candidates
        are the documents an adapter version older than the first to read such a
        heading as none projected, and whose stored passages are one of those two
        kinds (see ``_needs_reprojection``). A candidate's passages are rebuilt from
        the fresh projection wherever they differ from it, and every candidate
        whose source is examined is stamped with the adapter version that examined
        it, so a later run reads no source it has already read.

        A candidate that cannot be brought current is recorded with the adapter
        that tried, or none, and is not a candidate again while that is still
        the adapter for its format. Restoring its retained source clears the
        record, and a different adapter is not turned away by it, since either
        can make the document repairable; the record never claims the passages
        are current.

        Returns:
            The number of documents whose passages were rewritten, and each
            candidate this run could not bring current with the reason why.
        """
        skips = await self._store.reprojection_skips()
        candidates = []
        for doc in await self._store.list_all_documents():
            since = _UNTITLED_HEADING_SINCE_ADAPTER_VERSION.get(doc.source_type)
            if since is None or not _projected_before(doc.adapter_version, since):
                continue
            if doc.id in skips and skips[doc.id] == self._examining_version(doc):
                continue
            if await self._needs_reprojection(doc):
                candidates.append(doc)
        if not candidates:
            return 0, []

        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        vault_source_store = resolve_stack_vault_source_store(get_stack_config())
        rewritten = 0
        not_repaired: list[tuple[str, str]] = []
        for doc in candidates:
            outcome = await self._bring_passages_current(
                doc, vault_source_store, reprocessing_decision=reprocessing_decision
            )
            if isinstance(outcome, str):
                not_repaired.append((doc.id, outcome))
                continue
            if doc.id in skips:
                # Brought current by an adapter other than the one the record
                # names, so the record describes nothing that still holds.
                await self._store.clear_reprojection_skip(doc.id)
            if outcome:
                rewritten += 1
        return rewritten, not_repaired

    async def mark_empty_readable_projections(self) -> tuple[int, list[tuple[str, str]]]:
        """Record the empty-readable-projection mark where ingestion would now record it.

        Ingestion records ``EMPTY_READABLE_PROJECTION`` in a document's
        abstraction evidence when its projection holds no readable text, and
        settles it at ``abstraction_skipped``. A document that settled there
        before the mark was recorded carries none. The absence of passages does
        not establish that its text is empty, so each candidate's retained
        source is re-projected and the mark is recorded only when that
        projection is empty, through the same fenced publication ingestion uses.
        Nothing else about the document changes.

        A candidate sits at ``abstraction_skipped`` in a vault that abstracts,
        holds no passages, does not carry the mark, and has no re-projection
        skip recorded by the adapter that would examine it now. A candidate
        whose source now projects text, or cannot be re-projected as it was
        indexed, is left as it is and recorded as a re-projection skip, so a
        later run reads no source this one settled; restoring its source clears
        that record, and so does marking it with an adapter other than the one
        the record names.

        Returns:
            The number of documents marked, and each candidate this run could not
            mark with the reason why.
        """
        if not self._config.abstraction.enabled:
            return 0, []
        skips = await self._store.reprojection_skips()
        candidates = []
        for doc in await self._store.list_all_documents():
            if doc.pipeline_status != PipelineStatus.ABSTRACTION_SKIPPED.value:
                continue
            if has_empty_readable_projection(doc.processing_coverage):
                continue
            if doc.id in skips and skips[doc.id] == self._examining_version(doc):
                continue
            if await self._content_store.has_chunks(doc.id):
                continue
            candidates.append(doc)
        if not candidates:
            return 0, []

        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        vault_source_store = resolve_stack_vault_source_store(get_stack_config())
        marked = 0
        not_marked: list[tuple[str, str]] = []
        for doc in candidates:
            reprojected = await self._reproject_retained_source(doc, vault_source_store)
            if isinstance(reprojected, _ReprojectionRefused):
                refused = reprojected
            elif reprojected[1].text.strip():
                refused = _ReprojectionRefused(
                    reprojected[0].VERSION,
                    "its source now projects text; recompute_pipeline indexes it",
                )
            else:
                attempt = await self._content_store.begin_processing_attempt(doc.id)
                if await self._content_store.publish_processing(
                    doc.id,
                    attempt,
                    {
                        "abstraction_evidence": CoverageDimension(
                            scope="not_applicable", limitations=[EMPTY_READABLE_PROJECTION]
                        )
                    },
                ):
                    if doc.id in skips:
                        # Marked by an adapter other than the one the record
                        # names, so the record describes nothing that still holds.
                        await self._store.clear_reprojection_skip(doc.id)
                    marked += 1
                    continue
                refused = _ReprojectionRefused(
                    None, "another processing attempt superseded the mark", record=False
                )
            logger.info(
                "empty-readable-projection mark not recorded on %s by migrate_vault: %s",
                doc.id,
                refused.reason,
            )
            if refused.record:
                await self._store.record_reprojection_skip(
                    doc.id, refused.adapter_version, refused.reason
                )
            not_marked.append((doc.id, refused.reason))
        return marked, not_marked

    def _examining_version(self, doc: Document) -> str | None:
        """The version of the adapter that would examine ``doc``, or None."""
        adapter = self._adapters.get(doc.source_type)
        return adapter.VERSION if adapter is not None else None

    async def _needs_reprojection(self, doc: Document) -> bool:
        """Whether a document's stored passages lack text only its source can supply.

        Two kinds of document qualify. One an adapter projected before the text
        ahead of its first heading had a passage: its passages include headings but
        none at the empty path, since a document without headings stores its whole
        text there. And one whose passages hold a heading with no text, which is
        addressed by a path with an empty segment, by the empty path itself, or --
        for a PDF outline entry with no title -- by a segment holding the outline
        object's representation. An
        empty path beside other paths is such a heading when the adapter predates
        the text before the first heading, which it could not have stored. Where
        the adapter does not predate it, the empty path is that heading only when a
        section there opens with a bare heading mark, which ingest writes ahead of
        every heading's content and never ahead of text under no heading; only
        then are the passages read.
        """
        paths = await self._content_store.get_heading_paths(doc.id)
        if any(
            not segment.strip() or segment.startswith(_UNTITLED_PDF_ENTRY_TITLE)
            for path in paths
            if path
            for segment in path.split(HEADING_PATH_SEPARATOR)
        ):
            return True
        before_preamble = _projected_before(
            doc.adapter_version, _PREAMBLE_SINCE_ADAPTER_VERSION[doc.source_type]
        )
        if "" not in paths:
            return bool(paths) and before_preamble
        if before_preamble and len(paths) > 1:
            return True
        section_openings: dict[int, str] = {}
        for chunk in await self._content_store.get_all_chunks(doc.id):
            if chunk.heading_path == "":
                section_openings.setdefault(chunk.section_key, chunk.content)
        return any(
            _UNTITLED_HEADING_LINE.fullmatch(opening.split("\n", 1)[0])
            for opening in section_openings.values()
        )

    async def compare_passages(
        self, document_id: str, projection: ProjectionResult, *, as_recorded: bool = True
    ) -> str:
        """Compare the ordered passage fields used by text and keyword retrieval.

        The projection is split the way the stored passages were, so that only its
        text is judged. A caller that has already settled the split for new
        processing passes ``as_recorded=False``.
        """
        if as_recorded:
            doc = await self._store.get_document(document_id)
            projection.split_paragraphs = doc is not None and paragraphs_were_split(
                doc.processing_coverage
            )
        fresh = await _run_passage_work(lambda: self._chunk_projection(document_id, projection))
        stored = await self._content_store.get_all_chunks(document_id)
        if fresh and not stored:
            return "none stored"

        def fields(chunks: list[Chunk]) -> list[tuple]:
            return [(chunk.heading_path, chunk.content, chunk.keyword_content) for chunk in chunks]

        return "same" if fields(fresh) == fields(stored) else "different"

    @observe_operation("projection.rebuild")
    async def _bring_passages_current(
        self,
        doc: Document,
        vault_source_store: "VaultSourceStore",
        *,
        reprocessing_decision: str | None = None,
    ) -> bool | str:
        """Make a document's stored passages the ones its adapter now writes.

        The source is re-projected and chunked as ingest chunks it, with paragraphs
        split or not as the stored passages were. Where
        the stored passages already read as that result, nothing is written.
        Otherwise the fresh passages replace them: ordinarily the only difference
        is the text before the first heading, added as the first passage with
        every other heading path, section and passage unchanged, but passages an
        older adapter shaped differently -- a heading it mistook, content it
        rendered otherwise -- are corrected too, which is what makes the version
        stamp afterwards true of all of them. The abstract was generated from the
        projection's whole text and is left as it is; the document's passages are
        re-embedded together, since they are replaced together.

        The source must still be the one the passages were projected from: a
        source whose bytes changed since is skipped, since rebuilding from it would
        store a document that was never indexed, and so is a source that cannot
        be projected, or that no adapter is registered to project. Each skip is
        logged with its reason and leaves the document's adapter version as it
        was, since its passages are still not what the adapter writes. It is
        recorded as well, so a later run does not examine it again with the
        same adapter -- except where the read failed for a reason of the moment
        rather than of the recorded path (see ``_is_momentary_read_fault``), or
        text recognition failed, which a later run may not meet.

        Skip PDFs when recognition adds text beside typed pages or the reader
        discards glyph codes. The abstract kept here describes the old text.

        The migration excludes pipeline work, so only a metadata stamp can reach
        the document meanwhile; the passages are read and rewritten under the
        lock stamps take, as the division above does, and the rewrite carries the
        scalars stamped on the rows it read, and derives each passage's structure
        from the title as it stands under that lock. The source is projected
        before the lock is taken, since projection can be slow, and with the
        request config the document's ingest recorded, so a difference the
        request's config made is not mistaken for one the adapter makes.

        Returns:
            Whether the passages were rewritten, or the reason they could not be
            brought current.
        """
        document_id = doc.id
        reprojected = await self._reproject_retained_source(doc, vault_source_store)
        if isinstance(reprojected, _ReprojectionRefused):
            return await self._preamble_skipped(
                document_id,
                reprojected.adapter_version,
                reprojected.reason,
                record=reprojected.record,
            )
        adapter, projection = reprojected
        if projection.metadata.get("discarded_glyph_codes"):
            return await self._preamble_skipped(
                document_id,
                adapter.VERSION,
                "glyph codes no longer count as text; recompute_pipeline updates the reading",
            )
        if projection.metadata.get("recognized_beside_text"):
            return await self._preamble_skipped(
                document_id,
                adapter.VERSION,
                "recognition now reads more of its pages; recompute_pipeline indexes them",
            )
        # The migration excludes what could change this before the lock is taken.
        projection.split_paragraphs = paragraphs_were_split(doc.processing_coverage)
        fresh = await _run_passage_work(lambda: self._chunk_projection(document_id, projection))

        async with self._locks.lock(document_id):
            # Re-read under the lock: a title edit that landed while the source
            # was projected has already re-derived the stored structure, and the
            # rewrite must derive from the same title rather than the one read
            # before projection.
            current = await self._store.get_document(document_id)
            if current is None:
                return False
            stored = await self._content_store.get_all_chunks(document_id)
            if not stored or [(c.heading_path, c.content) for c in fresh] == [
                (c.heading_path, c.content) for c in stored
            ]:
                await self._stamp_examined(document_id, adapter.VERSION)
                return False
            for chunk in fresh:
                chunk.indexed_structure = indexed_structure(chunk.heading_path, current.title)
                chunk.doc_type = stored[0].doc_type
                chunk.lifecycle_status = stored[0].lifecycle_status
                chunk.project = stored[0].project
            await reindex_passages(
                self._content_store,
                self._embedding,
                current,
                fresh,
                adapter_version=projection.adapter_version,
                configuration=self._as_split(doc, self._current_configuration(doc)),
                decision=(
                    f"{reprocessing_decision}:{current.source_content_hash}:{current.adapter_version}->{adapter.VERSION}"
                    if reprocessing_decision is not None
                    else None
                ),
            )
        await self._stamp_examined(document_id, adapter.VERSION)
        return True

    async def _reproject_retained_source(
        self, doc: Document, vault_source_store: "VaultSourceStore"
    ) -> tuple[SourceAdapter, ProjectionResult] | _ReprojectionRefused:
        """Project a document's retained source as its ingest did, or say why not.

        The adapter registered for the format projects the source with the request
        config the document's ingest recorded, so a difference that config made is
        not mistaken for one the adapter makes. The projection counts only if its
        bytes are still the ones the document was indexed from: anything derived
        from a source that changed since would describe a document that was never
        indexed.
        """
        adapter = self._adapters.get(doc.source_type)
        if adapter is None:
            return _ReprojectionRefused(None, "no adapter is registered for its format")
        if doc.source_path is None:
            return _ReprojectionRefused(adapter.VERSION, "it records no source path")
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        try:
            merged_config = self._merge_adapter_config(doc.source_type, doc.adapter_config)
            async with self._project_source(
                vault_source_store, storage_root, doc.source_path
            ) as project_path:
                projection = await _run_projection(adapter, project_path, merged_config)
                if TEXT_RECOGNITION_FAILED in projection.projection_limitations:
                    # A later run may find recognition working.
                    return _ReprojectionRefused(
                        adapter.VERSION, "text recognition failed", record=False
                    )
                if canonicalize_sha256(projection.content_hash) == copies.expected(doc):
                    return adapter, projection
                try:
                    entry = await copies.evidence(
                        self._store, vault_source_store.has_local_tree, doc
                    )
                except Exception as exc:
                    return _ReprojectionRefused(
                        adapter.VERSION,
                        f"package evidence unavailable: {type(exc).__name__}",
                        record=False,
                    )
                accepted = await run_source_work(
                    lambda: copies.holds_retained_copy(
                        doc,
                        canonicalize_sha256(projection.content_hash),
                        entry,
                        lambda: copies.compute(project_path),
                    )
                )
        except Exception as exc:
            return _ReprojectionRefused(
                adapter.VERSION,
                f"source not projected: {type(exc).__name__}",
                record=not _is_momentary_read_fault(exc),
            )
        if not accepted:
            return _ReprojectionRefused(
                adapter.VERSION, "source differs from the one it was indexed from"
            )
        return adapter, projection

    async def _stamp_examined(
        self, document_id: str, adapter_version: str, *, expected: Document | None = None
    ) -> None:
        """Record that the stored passages are what ``adapter_version`` writes.

        The candidate filter reads this, so a document it records is not read again.
        """
        guard = (
            {}
            if expected is None
            else dict(
                expected_processing_attempt=expected.processing_coverage.attempt,
                expected_pipeline_status=expected.pipeline_status,
            )
        )
        updated = await self._store.update_document(
            document_id, {"adapter_version": adapter_version}, advance_version=False, **guard
        )
        if expected is not None and updated is None:
            if await self._store.get_document(document_id) is None:
                raise DocumentNotFoundError(document_id)
            raise RecomputePipelineAlreadyInFlightError(
                document_id, datetime.now(timezone.utc), overtaken=True
            )

    async def _preamble_skipped(
        self,
        document_id: str,
        adapter_version: str | None,
        reason: str,
        *,
        record: bool = True,
    ) -> str:
        """Record why a document's text before its first heading was not stored.

        Logged, and recorded against the adapter that tried unless ``record`` is
        false, so the same adapter does not try again. Returns the reason.
        """
        logger.info(
            "text before the first heading of %s not stored by migrate_vault: %s",
            document_id,
            reason,
        )
        if record:
            await self._store.record_reprojection_skip(document_id, adapter_version, reason)
        return reason
