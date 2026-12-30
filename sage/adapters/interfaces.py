"""Abstract base classes for swappable external dependencies.

Production implementations: Postgres (GraphStore, ContentStore),
sentence-transformers (EmbeddingProvider), MLX/Qwen3 (AbstractionProvider).
Stubs in stubs.py provide deterministic behavior for testing.

The port value types these signatures reference (``EdgeQueryRow``,
``LinkReadContext``, ``OnConflict``) live in ``sage.models.graph_rows`` so the
port depends only on the models leaf, never on a concrete store module.
"""

import unicodedata
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Literal, NamedTuple, TypedDict

from sage.models.coverage import (
    AbstractionQuality,
    CoverageDimension,
    ProcessingCoverage,
    ProcessingIdentity,
)
from sage.models.discovery import EvidencePackage
from sage.models.displacement import Displacement
from sage.models.enums import ResolutionPolicy
from sage.models.graph_rows import EdgeQueryRow, LinkReadContext, OnConflict
from sage.models.schemas import Document, Edge, EdgeDefinition, LinkRequest, StagingEdge
from sage.temporal import TemporalFormat

# The legacy document-level marker, in both the spellings a stored row carries
# it in. It identified a per-document synthetic header row on the passage
# surface, holding the title, source filename stem, tags, semantic abstract, and
# case-split identifier tokens. Document-level text now has a surface of its own
# (CAS-ADR-049) and nothing writes either spelling.
#
# The two are written together, by one ingestion path, so a legacy row always
# carries both and neither is the canonical one. A sweep that finds one form and
# reports the class closed has looked at half the surface.
#
# This block is where the window such a row can appear in is stated, and it is
# the only place that states it. The window is open and is not expected to
# close. Every known vault having been migrated is not what would close it,
# because it does not stop another arriving unmigrated: a store restored from a
# backup taken before the decision is reprovisioned by the schema layer's
# ``IF NOT EXISTS`` bootstrap and opens without complaint, and the relocation
# runs only when an operator runs the migration, never at vault open. So an
# unmigrated vault can still arrive -- from a restore, or from a newly attached
# tenant.
# The migration surface below therefore stays, and so do the read-path guards
# that keep a legacy row from reaching a caller in the meantime: on the Postgres
# binding as a predicate scoping every passage read to indexes above
# ``LEGACY_DOCUMENT_HEADER_CHUNK_INDEX``, and on the stub binding as heading-path
# comparisons in its keyword arm. Both cite this block rather than restating it.
LEGACY_DOCUMENT_HEADER_HEADING_PATH = "__document_header__"
LEGACY_DOCUMENT_HEADER_CHUNK_INDEX = -1


class KeywordQueryParse(NamedTuple):
    """How the keyword backend parsed a query.

    ``terms`` are the lexemes a document must carry, after the backend's own
    stopword and stemming treatment and with anything the query excluded
    removed. ``excluded`` are the lexemes the query rules out; they are not
    something the caller must supply, but their presence means a search ran
    even when ``terms`` is empty -- which is what separates a query asking
    only for absences from one whose every word the backend discarded.

    ``all_required`` is false when the parse admits alternatives, so a caller
    cannot describe the query as conjunctive: a document can satisfy it while
    carrying only some of the terms. It says nothing about scope -- each
    alternative is satisfied across the document, exactly as a lone
    conjunction's terms are. ``adjacent`` is true when the parse contains a
    phrase, whose terms must appear together and in order within a single
    passage -- a stronger condition than carrying them all, so a document can
    hold every term and still not match. Adjacency is the one predicate scoped
    below the document by decision; a negation may also be, but only because
    its scope is undecided rather than settled there.

    ``document_scoped`` is that undecidedness made legible. It reports the
    scope this backend evaluated *this query* at: true when the terms were
    required of the document, false when they were required of a single
    passage. It is a report and not a rule -- CAS-ADR-048 Decision 8 leaves a
    negation's scope to the binding, and this field says which way the binding
    went rather than fixing which way it must. Nothing else in the parse
    carries it: ``all_required`` says every term is required and is silent on
    where, so the two are orthogonal and a conjunction can be reported at
    either scope. A backend that always matches at document scope reports true
    unconditionally, which is a claim about its own matching and not a default.
    """

    terms: tuple[str, ...]
    excluded: tuple[str, ...]
    all_required: bool
    adjacent: bool
    document_scoped: bool


# The spellings a plain POSIX form reduces: a `.` segment (bounded by a
# separator or an end, so a dot inside a *filename* is untouched), a doubled
# separator, and a trailing one. `..` is deliberately absent -- it is preserved
# rather than resolved, so a path carrying one is already its own plain form.
#
# Shared by every GraphStore binding's `list_non_canonical_source_paths` rather
# than written once per backend. The syntax is the intersection of POSIX and
# Python regex, so the durable store can hand it to the database and an
# in-memory store to `re`, and the two cannot answer differently.
NON_CANONICAL_SOURCE_PATH_PATTERN = r"(^|/)[.](/|$)|//|/$"


def source_path_key(source_path: str) -> str:
    """The one form of every spelling that may name the same stored file.

    Letter case and Unicode composition are ignored, as a document library and
    the usual macOS volume ignore them, and the path is reduced to its plain
    form. On a store that does tell two such names apart, they are treated as
    one anyway. A name is then avoided that could have been used, and documents
    whose names differ only so are refused a restore, and reported as sharing,
    until one of them is re-ingested under a name of its own.
    """
    plain = unicodedata.normalize("NFD", str(PurePosixPath(source_path)))
    return unicodedata.normalize("NFD", plain.casefold())


SourcePathResolver = Callable[[Collection[str]], Awaitable[dict[str, str]]]


@dataclass(frozen=True)
class SourceReservation:
    """The live session and its binding's directory-alias rules."""

    confirm: Callable[[], Awaitable[None]]
    resolve: SourcePathResolver | None


class SourcePathHolder(NamedTuple):
    """A document whose record names a path, with the digests of its source."""

    document_id: str
    source_content_hash: str
    stored_content_hash: str | None

    def made_from(self, content_hash: str) -> bool:
        """Whether the document holds these bytes, as delivered or as retained."""
        return content_hash in (self.source_content_hash, self.stored_content_hash)


# The delimiter a heading path's elements are joined with. Shared by every
# source adapter that builds a path and by the rule that reads one back
# (CAS-ADR-049 Decision 3) rather than written once per format: a path is
# produced in one place and split in another, and the two cannot be allowed to
# answer differently. A heading whose own text contains the delimiter is
# ambiguous to every consumer that splits on it; the adapters join without
# escaping, so nothing downstream can recover the distinction.
HEADING_PATH_SEPARATOR = " > "


@dataclass
class Chunk:
    """A chunk of document content for indexing.

    ``heading_path`` is the passage's *address*: the path exactly as the source
    adapter produced it, which is what heading enumeration returns and what a
    section read accepts. ``indexed_structure`` is the passage's structure
    *relative to its document* -- that path with a root element equal to the
    document title removed, because the title is document-level and the document
    surface carries it. CAS-ADR-049 Decision 3 separates the two roles; only the
    second reaches the keyword arm's top ranking weight.

    ``indexed_structure`` is ``None`` when it has not been derived -- a vault
    that has taken the column but not yet the backfill, or a caller that built a
    chunk without a document to derive it from. A binding falls back to the
    address in that case, so an underived passage keeps the pre-decision
    behaviour rather than dropping out of the index.

    ``chunk_index`` is a passage's position in its document and is unique
    within it: a caller writing a document's passages numbers them, and passing
    the default for more than one of them is a defect in the caller. Bindings
    depend on that -- it is the term their result orderings end on, since
    nothing else distinguishes two passages of one document (a heading is not
    unique within one, and a passage may carry none). Two passages sharing an
    index re-open a tie the orderings are stated to have closed, and no schema
    constraint catches it.

    ``section_index`` names the section a passage belongs to. A section longer
    than the embedding provider's input bound is stored as several consecutive
    passages sharing its heading path and its section index, each a contiguous
    slice of the section's text; a read that returns text or structure treats
    them as the one section. ``None`` marks a passage written before sections
    were numbered, which is a section of its own and is identified by its
    ``chunk_index``.
    """

    document_id: str
    heading_path: str
    content: str
    embedding: list[float] | None = None
    chunk_index: int = 0
    doc_type: str | None = None
    lifecycle_status: str | None = None
    project: str | None = None
    indexed_structure: str | None = None
    section_index: int | None = None
    keyword_indexed: bool = True
    # None means legacy display text is authored. Empty is intentionally
    # unmatchable orientation. Preserve this through every read/write roundtrip.
    keyword_content: str | None = None

    @property
    def authored_content(self) -> str:
        """Exact matchable/inference evidence, distinct from display labels."""
        return self.content if self.keyword_content is None else self.keyword_content

    @property
    def section_key(self) -> int:
        """The section this passage belongs to.

        A passage written before sections were numbered is a section of its
        own, so its position in the document identifies it.
        """
        return self.section_index if self.section_index is not None else self.chunk_index


@dataclass
class DocumentSurface:
    """Document-level text for one document, split by provenance.

    CAS-ADR-049 carries document-level text on a retrieval surface of its own
    and makes matchability a function of provenance. The split is expressed as
    two fields rather than one blob so a binding cannot accidentally admit
    derived text to a match:

    ``matchable``
        Authored text -- the document's title and tags, together with the
        normalized renderings that let a caller reach them without reproducing
        the author's separators or word boundaries. May satisfy a match.

    ``orienting``
        Derived text -- the generated semantic abstract, the source filename
        stem, and that stem's expansion. Contributes to ranking and to
        orientation surfaces, and never satisfies a match.
    """

    document_id: str
    matchable: str
    orienting: str
    embedding: list[float] | None = None
    doc_type: str | None = None
    lifecycle_status: str | None = None
    project: str | None = None
    authored_embedding: bool = True


@dataclass
class SearchResult:
    """A result from content store search.

    One row per document on both scored arms, since each counts its ``limit``
    in documents: ``heading_path`` and ``content`` carry the document's
    best-ranking passage, and ``matched_chunk_count`` reports how many of its
    sections matched -- on the keyword arm, those carrying a query term; on the
    semantic arm, those with a passage among the nearest ``limit``, and never
    fewer than one where a passage scored the document. A row that leaves the count at
    its default of 1 stands for a single passage, and a caller handed several
    for one document tallies them itself.

    ``is_document_surface`` names which of the two surfaces the row came from
    (CAS-ADR-049 Decision 2). A document-level row is not a passage: it carries
    no excerpt, and it is not counted by ``matched_chunk_count``, which names
    passages. The distinction is a field rather than something a caller infers,
    because neither of the two properties that look like it is one. An empty
    ``heading_path`` does not imply it -- a document with no headings has a
    genuine passage whose path is empty -- and a zero ``matched_chunk_count``
    does not survive rank fusion, which reconciles counts across arms.

    ``matched_chunk_count`` counts sections, not stored passages: a section the
    index divided to fit the embedder counts once however many of its passages
    matched. ``section_index`` identifies the row's section for a caller
    tallying rows itself -- the heading path cannot, since two sections can
    render the same one -- and is ``None`` on a document-level row and wherever
    a binding does not report it.

    ``is_displaced`` reports that the document is one the search was told is
    displaced, so a later step that cuts the list can go on keeping it last
    (CAS-ADR-062). A search told of none reports ``False`` throughout.
    """

    document_id: str
    heading_path: str
    content: str
    score: float
    matched_chunk_count: int = 1
    matched_passage_count: int | None = None
    is_document_surface: bool = False
    section_index: int | None = None
    is_displaced: bool = False
    processing_coverage: ProcessingCoverage | None = None
    # Present with processing_coverage, including a legitimate absent abstract.
    semantic_abstract: str | None = None


@dataclass(frozen=True)
class EdgeReadFailure:
    """An edge row that failed model validation during enumeration.

    Carries the raw stored values deliberately unvalidated -- the row is being
    reported precisely because it violates the model contract -- plus the
    validation error text, so a caller can enumerate every malformed row in a
    store instead of aborting on the first one.
    """

    raw_id: str
    source_id: str | None
    target_id: str | None
    edge_type: str | None
    error: str


class ContentStoreOptimizeSnapshot(TypedDict):
    """Pre/post observations captured around ContentStore.optimize().

    Substrates with no on-disk presence (StubContentStore) return zeros.
    Postgres returns the store's measured byte size, the retained
    dataset-version count, and the fragment counts from its bloat snapshot,
    each summed over every surface the store holds -- the same scope the
    reclamation ran against, so a caller comparing a pre field to its post
    counterpart is comparing the same thing.
    """

    pre_bytes: int
    post_bytes: int
    pre_versions: int
    post_versions: int
    pre_fragments: int
    post_fragments: int
    pre_small_fragments: int
    post_small_fragments: int


class ContentStore(ABC):
    """Interface for vector/full-text content store (Postgres in production)."""

    @asynccontextmanager
    async def recompute_admission(
        self, graph_store: "GraphStore", document_id: str
    ) -> AsyncIterator[None]:
        """Publish a conditional allowance only with the matching indexing admission."""
        raise NotImplementedError
        yield

    @asynccontextmanager
    async def processing_snapshot(self) -> AsyncIterator[None]:
        """Keep retrieval arms on one serving snapshot where the binding supports it."""
        yield

    async def read_processing_snapshot(
        self, document_id: str
    ) -> tuple[ProcessingCoverage, list[Chunk]]:
        """Read served passages and coverage from one publication snapshot."""
        coverage, chunks, _ = await self.read_processing_artifacts(document_id)
        return coverage, chunks

    async def read_processing_artifacts(
        self, document_id: str
    ) -> tuple[ProcessingCoverage, list[Chunk], str | None]:
        """Read passages, coverage and the generated abstract from one snapshot."""
        raise NotImplementedError

    def bind_processing_store(self, graph_store: "GraphStore") -> None:
        """Bind the document authority for test bindings sharing in-memory state."""

    async def update_processing_status(
        self, document_id: str, attempt: int, updates: dict, *, processing_stage: str | None = None
    ) -> bool:
        """Write observations and an optional internal stage under the same attempt fence.

        The checkpoint accepts indexing/abstraction; None preserves it. It does
        not admit new work or advance the attempt. Pipeline status alone owns
        recovery eligibility.
        """
        raise NotImplementedError

    async def begin_processing_attempt(
        self,
        document_id: str,
        *,
        spare_abstraction: bool = False,
        expected_attempt: int | None = None,
        unchanged_since: Document | None = None,
    ) -> int:
        """Allocate a durable monotonically increasing publication fence.

        With ``spare_abstraction``, a document whose abstract is pending or running
        raises :class:`AbstractionUnderwayError` and is left as it is.

        A caller that read the document earlier can name what it read, and is
        refused with :class:`ProcessingOvertakenError` when that no longer holds.
        ``expected_attempt`` is the attempt it read. ``unchanged_since`` is the whole
        row: its attempt, passage generation and version must be the stored ones, and
        no accepted processing may still have to finish indexing. Giving both is a
        ``ValueError``. The abstract's status is reported first.

        Everything is judged in the write that allocates the fence, and a refusal
        changes nothing.
        """
        raise NotImplementedError

    async def publish_processing(
        self,
        document_id: str,
        attempt: int,
        dimensions: dict[str, CoverageDimension],
        *,
        chunks: list[Chunk] | None = None,
        surface: DocumentSurface | None = None,
        semantic_abstract: str | None = None,
        abstraction_quality: AbstractionQuality | None = None,
        abstraction_candidate: dict | None = None,
        indexing_complete: bool = True,
        text_repair: bool = False,
        expected_abstract: str | None = None,
        expected_version_token: str | None = None,
    ) -> bool:
        """Atomically publish evidence and artifacts, refusing stale attempts.

        Publishing passages also records indexed_at in that transaction; surface
        or abstraction-only publication preserves the prior indexing time.
        Quality and its private raw diagnostic publish with the abstract/surface.
        Quality supplied with a null abstract explicitly clears prior prose.
        Any replacement without quality invalidates prior quality.
        Text repair requires an expected prior abstract, changes no processing
        evidence or generation, and refuses a stale text/attempt snapshot.
        With expected_version_token, a document whose version is no longer that
        one is refused as a stale attempt is.
        Passages and surface are written with the document type, lifecycle state
        and project the stored document has at publication, not the caller's.
        """
        raise NotImplementedError

    async def save_abstraction_evidence(
        self, document_id: str, attempt: int, package: EvidencePackage
    ) -> bool:
        """Persist immutable authored evidence under the processing/source fence."""
        raise NotImplementedError

    async def read_abstraction_evidence(self, document_id: str) -> EvidencePackage | None:
        """Read bounded evidence only, without loading passages or vectors."""
        raise NotImplementedError

    async def abstraction_admission(
        self,
        document_id: str,
        identity: ProcessingIdentity,
        input_tokens: int,
        output_tokens: int,
        *,
        max_calls: int,
        max_input: int,
        max_output: int,
    ) -> str:
        """What ``admit_abstraction`` would answer now, without reserving anything.

        Returns admitted, limited or scope_changed, or stale for a document that
        no longer exists. The reservation stays the authority: this only lets a
        caller be refused before the document changes.
        """
        raise NotImplementedError

    async def admit_abstraction(
        self,
        document_id: str,
        attempt: int,
        identity: ProcessingIdentity,
        input_tokens: int,
        output_tokens: int,
        *,
        max_calls: int,
        max_input: int,
        max_output: int,
    ) -> str:
        """Durably reserve a provider call and complete input/output upper bounds."""
        raise NotImplementedError

    async def admit_embedding(
        self,
        document_id: str,
        attempt: int,
        identity: ProcessingIdentity,
        input_key: str,
        tokens: int,
        *,
        max_inputs: int,
        max_tokens: int,
        reserved_inputs: int = 0,
        reserved_tokens: int = 0,
    ) -> str:
        """Debit source-scoped inference before dispatch; every send is charged.

        Returns admitted, consumed, limited, scope_changed or stale. An input
        already sent in this attempt is consumed; one sent in an earlier attempt,
        whose vector its caller found missing, may be sent and charged again.
        ``reserved_inputs`` and ``reserved_tokens`` are held back from this caller.
        Scope changes require explicit reprocessing and cannot be smuggled
        through a retry.
        """
        raise NotImplementedError

    async def embedding_admission(
        self,
        document_id: str,
        identity: ProcessingIdentity,
        inputs: list[tuple[str, int]],
        *,
        max_inputs: int,
        max_tokens: int,
        reserved_inputs: int = 0,
        reserved_tokens: int = 0,
    ) -> list[str]:
        """What ``admit_embedding`` would tell the next attempt, without a debit.

        ``inputs`` are texts with their token counts. Each is answered as though it
        were the only one sent, so several can be admitted that do not fit together.
        All are stale if the document is gone, and scope_changed if its source is
        not the identity's, which ``admit_embedding`` refuses with an error.
        """
        raise NotImplementedError

    async def publish_embedding_increment(
        self,
        document_id: str,
        attempt: int,
        vectors: dict[int, list[float]],
        evidence: CoverageDimension,
        *,
        indexing_complete: bool = False,
    ) -> bool:
        """Publish only existing passage vectors and coverage under one attempt fence."""
        raise NotImplementedError

    async def read_embedding_vectors(
        self, document_id: str, indices: list[int]
    ) -> dict[int, list[float]]:
        """Read at most 4096 selected vectors for conservative retry reconciliation."""
        raise NotImplementedError

    async def embedding_scope_is_compatible(
        self, document_id: str, identity: ProcessingIdentity
    ) -> bool:
        """Read-only preflight before an unapproved maintenance attempt changes state."""
        raise NotImplementedError

    async def authorize_reprocessing(
        self,
        document_id: str,
        attempt: int | None,
        decision: str,
        *,
        embedding: bool = True,
        abstract: bool = True,
    ) -> bool:
        """Record an explicit reprocessing decision, opening one fresh allowance of each kind.

        Both kinds asked for open together or not at all. A decision already
        recorded for the document, on either allowance, opens nothing more, so
        repeating a request is safe; retries of admitted work never invoke this reset. ``attempt``
        fences work already running; None is for a caller admitting new work
        under the document's claim.

        Returns False when the document, or that attempt of it, is gone.
        """
        raise NotImplementedError

    @abstractmethod
    async def index_chunks(self, document_id: str, chunks: list[Chunk]) -> None:
        """Store embedded chunks for a document."""

    @abstractmethod
    async def upsert_document_surface(self, surface: DocumentSurface) -> None:
        """Write a document's document-level text, replacing any prior row.

        Scoped to the document surface; the document's passages are not
        touched. Called at indexing time and again once the generated abstract
        is populated, so the derived half stays current without disturbing
        authored passages.
        """

    @abstractmethod
    async def remove_document_surface(self, document_id: str) -> None:
        """Remove a document's document-level row (idempotent)."""

    @abstractmethod
    async def update_document_surface_text(
        self, document_id: str, matchable: str, orienting: str
    ) -> bool:
        """Rewrite a document-level row's text, leaving its vector in place.

        When authored text changes, exclude the old vector from semantic
        matching and record ``document_title_not_embedded`` in the document's
        ``passage_embeddings`` coverage. The edit can then publish a new
        vector and clear the gap without re-embedding passages.

        Returns whether a row was updated; false when the document has no
        document-level row.
        """

    @abstractmethod
    async def update_indexed_structure(
        self, document_id: str, derived: Sequence[tuple[str, str]]
    ) -> int:
        """Rewrite one document's derived structure, by ``(heading_path, structure)``.

        Distinct from the migration's writer, which fills only what is
        underived: a title edit changes the *correct* value for passages that
        already carry one, so this overwrites. Scoped to a single document,
        because a title belongs to one.

        Returns the number of rows written.
        """

    @abstractmethod
    async def remove_document(self, document_id: str) -> None:
        """Remove a document's passages and its document surface (idempotent).

        Used in force re-ingestion. Both surfaces are cleared, so a re-ingest
        cannot leave a stale document-level row behind a rebuilt passage set.
        """

    # -- migration off the single-surface layout (CAS-ADR-049) ---------------
    # A vault provisioned before document-level text had a surface of its own
    # still holds a synthetic header row per document on the passage surface.
    # These two exist to relocate that text, and have no caller outside the
    # migration. They are permanent members of this contract rather than a
    # one-shot awaiting removal: the condition that would retire them is stated
    # at LEGACY_DOCUMENT_HEADER_HEADING_PATH, and it is not met.

    @abstractmethod
    async def legacy_document_header_rows(self) -> list[tuple[str, list[float] | None]]:
        """Return ``(document_id, embedding)`` for each legacy header row.

        The embedding is carried forward to the relocated document-level row
        so a migration need not re-embed the corpus.
        """

    @abstractmethod
    async def delete_legacy_document_header_rows(self) -> int:
        """Delete every legacy header row; returns the number removed."""

    # -- migration to the relative indexed structure (CAS-ADR-049 Decision 3) --
    # A vault provisioned before a passage's structure was separated from its
    # address indexes the whole heading path at the top ranking weight, and
    # carries no derived structure at all. These three repair that, and have no
    # caller outside the migration.

    @abstractmethod
    async def documents_with_passages_longer_than(self, byte_bound: int) -> list[str]:
        """Return the ids of documents holding a passage over ``byte_bound`` bytes.

        A passage's length is its heading path and its content together, in
        UTF-8 bytes, which is what bounds the tokens its embedding input can
        occupy. Only passages are measured; a document-level row is not one.
        The result is a set of candidates for division, not a verdict: a
        passage over the byte bound may still fit its embedder's token bound.
        """

    @abstractmethod
    async def passages_awaiting_indexed_structure(self) -> list[tuple[str, str]]:
        """Return the distinct ``(document_id, heading_path)`` still underived.

        Distinct rather than per-row because the derived value is a function of
        exactly that pair, so one derivation serves every passage sharing it.
        An empty result means the backfill has nothing to do -- which, with the
        vector rebuild reported separately, is not on its own enough to
        conclude that the vault is migrated.
        """

    @abstractmethod
    async def passage_vector_is_current(self) -> bool:
        """Whether the keyword arm is built from the current vector expression.

        Reported separately from whether any passage still awaits derivation,
        because the two can disagree: a migration interrupted after its backfill
        leaves nothing to derive and a vector still built from the address, and
        a vault whose structure was derived under an older expression has
        nothing to derive and a vector that still reads content differently. A
        caller guarding only on the backfill would repair neither.
        """

    @abstractmethod
    async def document_surface_vector_is_current(self) -> bool:
        """Whether the document surface's keyword vectors use the current expressions.

        Answered from the stored expressions rather than from any row, because a
        vault whose vectors predate a change to them holds nothing else that
        would say so.
        """

    @abstractmethod
    async def rebuild_document_surface_vector(self) -> bool:
        """Rebuild the document surface's keyword vectors if they are not current.

        Returns whether a rebuild ran, so a re-run over a current vault reports
        that it did nothing.
        """

    @abstractmethod
    async def drop_unread_vector_indexes(self) -> bool:
        """Drop the vector indexes an earlier release built and nothing reads.

        Returns whether there was one to drop, so a caller can report the
        repair only when it did something. Idempotent: a second call returns
        False. The wait for a table in use is bounded; a call that gives up
        raises, and a later one finishes what is left.
        """

    @abstractmethod
    async def migrate_indexed_structure(self, derived: Sequence[tuple[str, str, str]]) -> int:
        """Apply ``(document_id, heading_path, structure)`` and repair the vector.

        Keyed on the pair rather than on a row identity because the passage
        surface carries no primary key, and because the value is a function of
        exactly that pair -- so applying it to every row sharing it is correct
        rather than merely convenient. A row that already carries a derived
        value is left alone, so a re-run cannot overwrite what a later ingest
        wrote from a newer title.

        Atomic, and it also brings the keyword vector to the relative structure
        if it is not there yet -- one operation because a binding may be able to
        order the two so that the cheaper one runs under the other's cover.

        Returns the number of rows the derivation wrote.
        """

    @abstractmethod
    async def search_semantic(
        self,
        query_embedding: list[float],
        limit: int = 10,
        filters: dict[str, str | list[str]] | None = None,
        displacement: Displacement = Displacement(),
    ) -> list[SearchResult]:
        """Vector similarity search.

        ``limit`` counts documents, not rows: a document answers once, however
        many of its passages are near the query, so one document's passages
        cannot be the whole answer. Every embedded row the filters admit takes
        part in the ranking, so no document nearer the query than the ones
        returned is left out. Section and passage counts cover the nearest
        ``limit`` passages, and are at least one for a document a passage
        scored. A document scored by its document-level row, with no passage
        that near, is a document-level hit.

        filters: optional pre-filter predicates (e.g. {"doc_type": "design_spec"}).
        Values may be a single string (equality) or a list of strings
        (IN clause). When provided, only chunks matching all predicates
        are searched.

        displacement: which documents are displaced, by doc_type and lifecycle
        state. They rank after every other document and their passages after
        every other passage, before ``limit`` applies to either, so a displaced
        document is returned only where too few others are eligible
        (CAS-ADR-062). Among themselves they keep their order by similarity.
        The caller supplies it because it is the vault's declaration, which this
        port does not read; by default nothing is displaced and similarity alone
        orders the answer.
        """

    @abstractmethod
    async def parse_keyword_query(self, query: str) -> KeywordQueryParse:
        """How ``search_bm25`` read this query, so a caller can be told why it missed.

        The raw query text cannot answer that on the production binding, which
        drops stopwords and stems the rest, so the required terms are neither
        the words typed nor a whitespace split of them. Terms the query
        excludes are omitted, and a query admitting alternatives reports
        ``all_required=False`` -- describing such a query as conjunctive would
        state the opposite of what the caller wrote.

        The scope is reported for the same reason the terms are. A binding may
        answer a query at a unit below the document where the contract leaves
        the scope to it, and a caller told an empty result means no *document*
        carries the terms has been told something false whenever one carries
        them all across its passages. ``document_scoped`` is that disclosure,
        so the report matches what the search did rather than what the usual
        case would have done.

        Carries no terms for a blank query, matching ``search_bm25``. A
        non-blank query can also carry none, when every word in it is a
        stopword: the backend then searched for nothing at all.
        """

    @abstractmethod
    async def search_bm25(
        self,
        query: str,
        limit: int = 10,
        filters: dict[str, str | list[str]] | None = None,
        displacement: Displacement = Displacement(),
    ) -> list[SearchResult]:
        """Keyword search. The match unit is the document (CAS-ADR-048).

        A document matches when the union of its chunks carries every required
        term; the terms need not co-occur in any one of them. Scoping the
        conjunction to a chunk instead would make retrieval a function of
        projection -- a change of chunking strategy would alter which queries
        match, with no change to the corpus or the query -- and would scope the
        match to a unit the caller cannot see or predict, while the result this
        returns is document-shaped. ``parse_keyword_query`` reports which terms
        the backend actually required, which the raw query text cannot.

        The chunk remains the ranking and excerpt unit: a matching document is
        returned once, ranked by its best-matching chunk and carrying that
        chunk's ``heading_path`` and ``content``. Co-occurrence within a single
        chunk is a ranking signal, not a matching precondition. ``limit`` is
        therefore a document budget, and ``matched_chunk_count`` reports how
        many of the document's chunks carry a query term.

        A quoted phrase is the one exception: adjacency across a chunk boundary
        is not meaningful, so a phrase must be satisfied within a single chunk.
        A query may mix the two -- its phrases chunk-scoped, its bare terms not.

        Only authored text satisfies a match (CAS-ADR-049). Machine-generated
        and incidental text -- a generated abstract, a source filename, a
        lexical identifier expansion -- contributes to ranking and orientation,
        but a term appearing only there does not make a document match.

        How the union is computed is a binding concern the contract does not
        constrain: an aggregate index, a per-term intersection, and a two-pass
        resolution are all admissible. A binding may also decline a query whose
        form it cannot express at document scope and evaluate it against a
        single chunk instead, which changes what has to satisfy the query and
        so what ``matched_chunk_count`` counts -- the chunks satisfying it
        entire rather than those carrying a required term.

        What that does not change is the row shape. A matching document is
        returned once whatever answered it, and ``limit`` is a document budget
        on every keyword answer. A binding spending it on rows let one
        document's chunks fill the budget and returned that document alone,
        which a caller cannot distinguish from a corpus holding nothing else.

        filters: optional pre-filter predicates (e.g. {"doc_type": "design_spec"}).
        Values may be a single string (equality) or a list of strings
        (IN clause). Predicates apply at the matching unit: they select a slice
        of each document's chunks and the union is computed inside that slice,
        rather than over every chunk and filtered afterwards. A filter only
        narrows -- it admits no document the equivalent unfiltered search
        excludes -- and computing the union inside the slice is what keeps the
        two consistent, since a document whose terms are spread across chunks
        the filter does not select no longer carries them all.

        displacement: as at ``search_semantic``. A displaced
        document ranks after every other match before ``limit`` applies.
        """

    @abstractmethod
    async def update_chunk_metadata(
        self,
        document_id: str,
        metadata: dict[str, str | None],
    ) -> None:
        """Update metadata columns on all chunks for a document.

        Used to sync content-store metadata when document metadata changes
        (e.g. doc_type reassignment via update_metadata).
        """

    @abstractmethod
    async def get_chunks_by_heading_prefix(
        self, document_id: str, heading_prefix: str
    ) -> list[Chunk]:
        """Return chunks whose heading_path starts with the given prefix.

        Used by deterministic retrieval mode. Returns chunks in document
        order (by chunk_index).
        """

    @abstractmethod
    async def get_heading_paths(self, document_id: str) -> list[str]:
        """Return distinct heading paths for a document in document order.

        Used to populate available_headings in HeadingNotFoundError
        so callers can see what headings actually exist.
        """

    @abstractmethod
    async def has_chunks(self, document_id: str) -> bool:
        """Return True if at least one chunk exists for the document.

        Lightweight existence check without loading chunk content.
        Used by reabstract for synchronous validation before
        dispatching background work.
        """

    @abstractmethod
    async def get_all_chunks(self, document_id: str) -> list[Chunk]:
        """Return all chunks for a document in document order.

        Used by export_projection to reconstruct the projection text.
        """

    @abstractmethod
    async def count_rows(self) -> int:
        """Return the total number of content-store rows across all documents.

        Counts every surface the store holds, because this is the live-row
        figure the retained-version count below is read against and a fraction
        taken over two different scopes describes neither. Returns 0 for a
        surface that has not been created yet.
        """

    @abstractmethod
    async def count_retained_versions(self) -> int:
        """Return the number of retained dataset versions in the store.

        Read-only. Rises monotonically with un-optimized write churn and is
        independent of corpus size, so it is the self-calibrating signal
        behind the dashboard bloat indicator. Counts every surface the store
        holds: a document-level write is a replacement no less than a passage
        re-index, so a store can carry churn on a surface no caller has
        re-indexed. Returns 0 for substrates with no on-disk versioning and
        for a surface that has not been created yet.
        """

    @abstractmethod
    async def count_small_fragments(self) -> int:
        """Return the number of small (un-compacted) fragments in the store.

        Read-only. Small fragments accumulate with un-optimized write churn
        and are merged away by ``optimize``; unlike a total fragment count,
        a healthy store keeps this near zero regardless of corpus size, so it
        is a self-calibrating bloat signal alongside the retained-version
        count. Counts every surface the store holds. Returns 0 for substrates
        with no on-disk fragments and for a surface that has not been created
        yet.
        """

    @abstractmethod
    async def measured_byte_size(self) -> int:
        """Return the content store's on-disk byte footprint.

        Read-only. The substrate-native total size of the content store
        (e.g. a directory byte sum for a file-backed store, or the summed
        relation size for a relational one), so the dashboard can report
        content-store size without knowing which binding is active. Covers
        every surface the store holds; no other port reports them, so a
        surface omitted here is absent from the dashboard entirely rather
        than attributed elsewhere. Returns 0 for substrates with no on-disk
        presence and for a surface that has not been created yet.
        """

    @abstractmethod
    async def optimize(self, cleanup_older_than: timedelta) -> ContentStoreOptimizeSnapshot:
        """Reclaim disk by compacting fragments and pruning old versions.

        Reclaims every surface the store holds, and snapshots substrate state
        immediately before and after the reclamation call; returns the pair so
        callers can observe what changed. The snapshot's scope is the
        reclamation's, so the two halves of each pre/post pair are commensurate.
        Substrates with no on-disk presence (StubContentStore) return zeros;
        Postgres returns the store's measured byte size, version count, and
        fragment counts.

        cleanup_older_than: how old a retained dataset version must be
        to be eligible for pruning. Postgres has no age-threshold analog
        (VACUUM reclaims every eligible dead tuple) and ignores this
        parameter; it is preserved for substrates that do support pruning
        by age. The service-layer default is 7 days.
        """


class EmbeddingProvider(ABC):
    """Interface for text embedding (sentence-transformers in production)."""

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts. Returns list of embedding vectors."""

    @property
    @abstractmethod
    def max_input_tokens(self) -> int:
        """The longest input, in tokens, whose every token reaches the vector.

        Input past this bound is truncated before inference, so text beyond it
        is invisible to similarity. Chunking reads the bound from here rather
        than restating it, so a provider change cannot leave the two
        disagreeing.
        """

    @abstractmethod
    def count_tokens(self, text: str) -> int:
        """The number of tokens ``text`` occupies in the input window.

        Counted as inference counts it, including any tokens the provider adds
        around the text, so ``count_tokens(text) <= max_input_tokens`` holds
        exactly when the whole of ``text`` is embedded. A binding's count never
        exceeds the text's UTF-8 byte length plus two, which is what lets a
        caller skip counting text that plainly fits.
        """


class BoundedEvidenceText(str):
    """Protected input with a separate authored-only attestation baseline.

    Deterministic observations can orient generation, but cannot license an
    acronym expansion. Direct legacy callers default to their complete supplied
    text; the package builder preserves the prior authored/context baseline.

    ``names_value_kinds`` records that a field label names kinds of value the
    field holds, which a provider answers with one more instruction and a
    reminder after the source.
    """

    def __new__(
        cls, value: str, *, authored_text: str | None = None, names_value_kinds: bool = False
    ) -> "BoundedEvidenceText":
        result = super().__new__(cls, value)
        result._authored_text = str(value) if authored_text is None else authored_text
        result._names_value_kinds = names_value_kinds
        return result

    @property
    def authored_text(self) -> str:
        """The prior authored/context input, excluding added framing and observations."""
        return self._authored_text

    @property
    def names_value_kinds(self) -> bool:
        """Whether a field label names kinds of value that are not supplied."""
        return self._names_value_kinds


class AbstractionProvider(ABC):
    """Interface for semantic abstract generation (MLX/Qwen3 in production)."""

    @abstractmethod
    async def generate_abstract(self, text: str, max_tokens: int, doc_type: str | None) -> str:
        """Generate a selected-evidence semantic abstract.

        doc_type is surfaced to the model so it can pick the right
        descriptive verbs (prescribes, argues, narrates, defines) and
        avoid restating identifying metadata the agent already sees.
        Pass None when no doc_type is available.
        """


class NaturalKeyConflict(Exception):
    """Storage-layer signal that an edge or staging-edge natural-key triple
    ``(source_id, target_id, edge_type)`` already exists.

    Backend-neutral by design: every concrete store translates its driver's
    unique-violation (Postgres's ``UniqueViolation`` on the natural-key index)
    into this one type, so callers above the port never branch on the driver.
    Raised at every write escape point where a natural-key duplicate surfaces
    under ``on_conflict="raise"``; the ``on_conflict="noop"`` path resolves
    the duplicate internally and never raises this.
    """

    def __init__(self, source_id: str, target_id: str | None, edge_type: str) -> None:
        super().__init__(
            f"edge natural key (source={source_id!r}, target={target_id!r}, "
            f"type={edge_type!r}) already exists"
        )
        self.source_id = source_id
        self.target_id = target_id
        self.edge_type = edge_type


class ContentAlreadyHeld(Exception):
    """An insert asked to be the only holder of its content, and it is not.

    Raised inside the insert's own transaction, before it writes anything, so
    nothing the insert carried is stored. ``existing_document_id`` is one
    document that holds the content and ``matched_hash_field`` the digest column
    it was found under. Backend-neutral by design, like ``NaturalKeyConflict``.
    """

    def __init__(
        self, content_hash: str, existing_document_id: str, matched_hash_field: str
    ) -> None:
        super().__init__(f"{content_hash} is already held by document {existing_document_id!r}")
        self.content_hash = content_hash
        self.existing_document_id = existing_document_id
        self.matched_hash_field = matched_hash_field


class SourceRemovalPending(Exception):
    """A previous ingest may still be removing this file."""


class SourcePathHeld(Exception):
    """A write would name a file that documents made from other bytes name.

    Raised inside the write's own transaction, before it writes anything.
    ``document_ids`` are those documents, in id order.
    """

    def __init__(self, source_path: str, document_ids: list[str]) -> None:
        super().__init__(f"{source_path!r} is already named by {', '.join(document_ids)}")
        self.source_path = source_path
        self.document_ids = document_ids


def refuse_path_held(
    document_id: str,
    source_path: str,
    content_hash: str,
    holders: Mapping[str, Sequence[SourcePathHolder]],
) -> None:
    """Raise ``SourcePathHeld`` if another holder of the path has other bytes."""
    others = [
        holder.document_id
        for holder in holders.get(source_path_key(source_path), ())
        if holder.document_id != document_id and not holder.made_from(content_hash)
    ]
    if others:
        raise SourcePathHeld(source_path, others)


class EdgeTypeNotDefined(Exception):
    """The edge type or the (type, policy) pair has no definition."""

    def __init__(self, edge_type: str, *, policy_mismatch: bool = False) -> None:
        self.edge_type = edge_type
        self.policy_mismatch = policy_mismatch
        super().__init__(f"edge type {edge_type!r} has no matching definition")


class SupersessionCycle(Exception):
    """A new supersedes edge would lead back to the document it starts from.

    Raised by the store, because only the transaction that writes the edge can
    see every supersession committed before it, whichever process wrote it.
    """

    def __init__(self, predecessor_id: str, successor_id: str) -> None:
        self.predecessor_id = predecessor_id
        self.successor_id = successor_id
        super().__init__(f"{predecessor_id} already supersedes {successor_id}, directly or not")


class EdgeTypeNotWritable(Exception):
    """The database will not write a new edge of the given type."""

    def __init__(self, edge_type: str) -> None:
        self.edge_type = edge_type
        super().__init__(f"edge type {edge_type!r} is not writable")


class EdgeEndpointMissing(Exception):
    """Storage-layer signal that an edge names a document that no longer exists.

    Backend-neutral by design, like ``NaturalKeyConflict``. A document can be
    removed between the read that found it and the write that links it, so the
    write is where its absence is settled.
    """

    def __init__(self, document_id: str) -> None:
        super().__init__(f"edge endpoint {document_id!r} does not exist")
        self.document_id = document_id


class StorageQueryError(Exception):
    """Storage-layer signal that the backend refused a document query.

    Backend-neutral by design, like ``NaturalKeyConflict``: a concrete
    store translates its driver's query failure into this one type, so
    callers above the port never branch on the driver.

    A driver's own message quotes the failing statement and any backend
    hint. That text is diagnostic for an operator and must not reach a
    caller, so it travels here in ``driver_message`` for server-side
    logging while the service layer raises the public, curated
    ``StorageQueryFailedError`` in its place.
    """

    def __init__(self, operation: str, driver_message: str) -> None:
        super().__init__(f"storage query {operation!r} failed")
        self.operation = operation
        self.driver_message = driver_message


class EmbeddingScopeChangedError(ValueError):
    """An embedding allowance was opened for a different processing scope.

    Deterministic in what is asked for: only an explicit reprocessing decision
    opens another allowance, so repeating the call reproduces the refusal.
    """

    def __init__(self) -> None:
        super().__init__("embedding scope changed; explicit reprocessing decision required")


class AbstractionUnderwayError(RuntimeError):
    """The document's abstract is pending or running, so its passages were left alone."""

    def __init__(self) -> None:
        super().__init__("the document's abstract is pending or running")


class ProcessingOvertakenError(RuntimeError):
    """The document is no longer as the caller read it, so it was not taken over.

    ``reason`` is ``"rebuild_outstanding"`` when accepted processing has not
    finished indexing, and ``"changed"`` when the document changed or was taken by
    other work after it was read.
    """

    def __init__(self, reason: Literal["changed", "rebuild_outstanding"]) -> None:
        self.reason = reason
        super().__init__(
            "a rebuild of the document's passages is outstanding"
            if reason == "rebuild_outstanding"
            else "the document changed or was taken by other work after it was read"
        )


class NonRetryableAbstractionError(Exception):
    """Abstraction failure that is deterministic in its input.

    Provider-neutral by design: the retry budget above the port is spent only
    on failures a later attempt could resolve, so an abstraction provider
    raises this type when repeating the call would reproduce the same outcome
    identically. Callers classify on this base class and never on a specific
    provider's SDK exception types, which keeps the layer above the port free
    of any knowledge of which provider is serving abstraction.
    """


class AbstractionInputTooLargeError(NonRetryableAbstractionError):
    """Document text exceeds the input budget of the configured model.

    Carries the measured input size and the budget it overran so the recorded
    failure is actionable without re-deriving either. ``input_tokens`` is None
    when the overrun was reported by the provider's API rather than counted
    before the call, in which case only the model is known with certainty.
    """

    def __init__(self, model_id: str, input_tokens: int | None, budget_tokens: int | None) -> None:
        measured = f"{input_tokens} tokens" if input_tokens is not None else "input"
        against = (
            f"the {budget_tokens}-token input budget"
            if budget_tokens is not None
            else "the input budget"
        )
        super().__init__(
            f"abstraction input too large: {measured} exceeds {against} for model {model_id!r}"
        )
        self.model_id = model_id
        self.input_tokens = input_tokens
        self.budget_tokens = budget_tokens


class AbstractionThrottledError(Exception):
    """The provider was still refusing requests for rate after a bounded wait.

    Retryable: nothing about the document caused it, so the same work succeeds
    once the provider's allowance has room.
    """

    def __init__(self, model_id: str, waited_seconds: float) -> None:
        super().__init__(
            f"abstraction provider is throttling model {model_id!r}: no capacity after "
            f"waiting {waited_seconds:.0f} s; try again later"
        )
        self.model_id = model_id
        self.waited_seconds = waited_seconds


class AbstractionMemoryExhaustedError(NonRetryableAbstractionError):
    """Accelerator memory was exhausted while generating an abstract.

    Raised by a provider whose model runs in local accelerator memory when an
    allocation fails mid-inference. The failure is deterministic in the input
    at the configured window: the document, the model, and the memory budget
    are the same on every attempt, so a retry re-pays the full prefill only to
    hit the same allocation failure. Distinct from a preflight free-memory
    check, which costs nothing to repeat and may clear as other load subsides.
    """

    def __init__(self, model_id: str, input_chars: int) -> None:
        super().__init__(
            f"abstraction generation exhausted accelerator memory for model "
            f"{model_id!r} on {input_chars} chars of input"
        )
        self.model_id = model_id
        self.input_chars = input_chars


# The fixed set of document metadata fields exposed as facets by
# ``GraphStore.query_document_facets``. Scalar columns aggregate directly;
# ``tags`` aggregates over the normalized per-document tag rows.
DOCUMENT_FACET_FIELDS: tuple[str, ...] = (
    "doc_type",
    "lifecycle_status",
    "source_type",
    "pipeline_status",
    "tags",
)

# The write-provenance facet fields, aggregated only when a caller names them.
# Principal and client fields aggregate their stored values; an agent field
# aggregates the agent's name (CAS-ADR-056).
PROVENANCE_FACET_FIELDS: tuple[str, ...] = (
    "created_by",
    "last_modified_by",
    "created_client",
    "last_modified_client",
    "created_agent",
    "last_modified_agent",
)

# The principal fields: the ones a display name resolves on, and whose facet
# rows carry each key's latest display name.
PRINCIPAL_FIELDS: tuple[str, ...] = ("created_by", "last_modified_by")

# Every facet field in response order: the default set, then provenance.
ALL_FACET_FIELDS: tuple[str, ...] = DOCUMENT_FACET_FIELDS + PROVENANCE_FACET_FIELDS


class FacetFieldCounts(NamedTuple):
    """One facet field's aggregation: its (possibly capped) value counts
    plus the true distinct-value total for the filter slice.

    ``total_distinct`` is computed before any value cap is applied, so
    truncation is always detectable as ``len(values) < total_distinct``.
    ``absent_count`` is populated for typed-metadata fields only: the
    documents in the aggregated population whose field is absent or null.
    """

    values: dict[str, int]
    total_distinct: int
    absent_count: int | None = None


# Prefix naming a typed-metadata (tier3) field where a fixed field name is
# otherwise expected: in ``facet_fields`` and in catalog ``sort_by``.
TIER3_FIELD_PREFIX = "tier3:"

# The operators a list-valued tier3 field accepts in place of a literal.
TIER3_LIST_OPERATORS: tuple[str, ...] = ("contains", "any", "all", "none")


@dataclass(frozen=True)
class Tier3ListPredicate:
    """One membership test on a tier3 field declared as a list of scalars (CAS-ADR-028).

    Built by the retrieval service from a caller's operator object after the
    field's declarations and the operands were validated, so the graph store
    receives only a resolved test: ``values`` are already checked against
    the field's ``items`` schema and ``doc_types`` names every doc_type in
    the request's scope that declares the field as a list of scalars. A
    document of any other doc_type never matches, whatever it stores under
    the key.

    * ``contains`` / ``all``: the list holds every value.
    * ``any``: the list holds at least one value.
    * ``none``: the list holds none of them; a declaring document without
      the field matches.
    """

    operator: str
    values: tuple[object, ...]
    doc_types: tuple[str, ...]


# The operators a tier3 field declared as a date or date-time accepts.
TIER3_RANGE_OPERATORS: tuple[str, ...] = ("gt", "gte", "lt", "lte")


@dataclass(frozen=True)
class Tier3InstantMatch:
    """Equality with a tier3 ``date-time`` literal, by instant (CAS-ADR-028).

    A document of one of ``doc_types``, which declare the field as a
    ``date-time``, matches when its value names the same instant as
    ``value`` however it is spelled. Any other document matches on equal
    text, the comparison a literal has where no such declaration applies.
    """

    value: str
    doc_types: tuple[str, ...]


@dataclass(frozen=True)
class Tier3RangePredicate:
    """Bounds on a tier3 field declared as a date or date-time (CAS-ADR-028).

    Every ``(operator, bound)`` pair must hold, comparing the moments the
    values name. The bounds are already checked against ``format``, and only
    documents of ``doc_types``, which declare the field in that format, can
    match. A stored value that does not satisfy the format matches no range.
    """

    format: TemporalFormat
    bounds: tuple[tuple[str, str], ...]
    doc_types: tuple[str, ...]


@dataclass(frozen=True)
class Tier3FacetSpec:
    """A tier3 field to aggregate as a facet, resolved by the service.

    ``name`` is the response field name (``tier3:<field>``). The population
    is the filter slice narrowed to ``doc_types``, the doc_types in scope
    declaring the field as a scalar or a list of scalars. Each value counts
    its document once, as tags are counted.
    """

    name: str
    field: str
    doc_types: tuple[str, ...]


class GraphStore(ABC):
    """Interface for the document/edge/user graph store (Postgres in production).

    Captures the surface the service layer consumes. Backend-specific
    introspection that has no cross-store meaning is intentionally omitted
    from the port and lives only on the concrete impl.
    """

    # --- Lifecycle ---
    @abstractmethod
    async def initialize(self, migrate: bool = False) -> None:
        """Prepare the store for use; apply pending migrations when migrate=True."""

    @abstractmethod
    async def close(self) -> None:
        """Release all backing resources. Idempotent; subsequent ops raise."""

    async def storage_present(self, vault_id: str) -> bool:
        """Whether the vault's durable backing still exists out of band.

        Registry reconciliation consults this before trusting query results:
        a backing removed outside the process (an out-of-band vault teardown)
        must read as absent even when the store's queries would still resolve
        somewhere and appear to succeed. Defaulted, not abstract: for a backend
        whose backing cannot vanish independently of the open store handle,
        presence is implied and this default answers True.
        """
        return True

    # --- Documents ---
    @abstractmethod
    async def insert_document(
        self,
        doc: Document,
        *,
        processing_stage: str | None = None,
        refuse_duplicate: bool = False,
        refuse_shared_path: bool = False,
        confirm_source: SourceReservation | None = None,
    ) -> None:
        """Persist a new record and optional internal indexing/abstraction checkpoint atomically.

        With ``refuse_duplicate`` the insert happens only if no document holds
        ``doc.source_content_hash`` as either of its digests; otherwise it
        raises ``ContentAlreadyHeld`` with nothing written. Concurrent inserts
        of the same content that ask are serialized, so one of them lands. An
        insert that does not ask is neither refused nor made to wait.

        With ``refuse_shared_path`` it happens only if every document whose
        path has the same :func:`source_path_key` was made from
        ``doc.source_content_hash``; otherwise it raises ``SourcePathHeld``
        with nothing written. Concurrent writes that ask about one path are
        serialized in the same way.
        """

    @abstractmethod
    async def get_document(self, doc_id: str) -> Document | None:
        """Return the document with this id, or None if absent."""

    @abstractmethod
    async def update_document(
        self,
        doc_id: str,
        updates: dict,
        *,
        advance_version: bool = True,
        processing_stage: str | None = None,
        advance_processing_attempt: bool = True,
        expected_processing_attempt: int | None = None,
        expected_pipeline_status: str | None = None,
        refuse_shared_path: bool = False,
        confirm_source: SourceReservation | None = None,
    ) -> Document | None:
        """Apply a partial update; return the updated document or None if absent.

        ``advance_version`` adds one to the document's ``version_token``, the
        optimistic-concurrency token of CAS-ADR-038. Every write a caller means
        advances it; a write the pipeline makes on its own account (a status
        stamp, an abstract, a re-projection) passes False, so a token a caller
        read before that write stays valid. The supersede operations always
        advance the predecessor's token.

        ``processing_stage`` is an internal indexing/abstraction checkpoint, not
        scheduling authority. When supplied, atomically admit that stage, the
        metadata update, and a new publication attempt. Internal fenced status
        observations use ``advance_processing_attempt=False``. An expected
        attempt or pipeline status that is no longer the stored one returns None
        without changing metadata or checkpoint. A finished run keeps its attempt,
        so a caller that read a document as unfinished has to expect both.
        The returned row includes this operation's admitted attempt.

        ``refuse_shared_path`` is that of ``insert_document``, asked of the
        path and digest the document has once updated. Other documents only
        are considered.
        """

    async def get_processing_stage(self, doc_id: str) -> str | None:
        """Internal next-stage checkpoint; never a queue eligibility predicate."""
        raise NotImplementedError

    @abstractmethod
    async def list_all_documents(self) -> list[Document]:
        """Return every document record in the store."""

    @abstractmethod
    async def query_documents(
        self,
        filters: dict[str, object] | None = None,
        limit: int = 100,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str | None = None,
        *,
        sort_format: TemporalFormat | None = None,
        default_exclude_failed: bool = True,
    ) -> tuple[list[Document], int]:
        """Filtered, paginated, optionally-sorted document query.

        Returns the page plus the total count of matching rows. By default
        excludes documents whose pipeline ended in a failed state.

        The ordering is total whatever ``sort_by`` asks for: documents tie
        freely on every sortable column, so an implementation must break the
        remaining ties on something unique per row. Two consequences callers
        rely on. Paging one filtered set with ``limit``/``offset`` returns each
        matching document exactly once -- no skips, no duplicates across a page
        boundary. And two calls with the same filters agree on row order, which
        is what lets a caller reason about a prefix of a larger page.

        ``sort_by`` may name a scalar tier3 field as ``tier3:<field>``; the
        caller has resolved it against the vault's declarations. Its values
        order by their JSON type -- numbers numerically, strings lexically --
        and documents lacking it sort last in either direction. With
        ``sort_format`` the values order by the moment they name instead, and
        a value outside that format sorts with the documents lacking one.

        A ``tier3_metadata`` filter value may be a ``Tier3ListPredicate`` in
        place of a literal, or a tuple of them, all of which must hold; or a
        ``Tier3InstantMatch`` or ``Tier3RangePredicate``.
        """

    @abstractmethod
    async def query_document_facets(
        self,
        filters: dict[str, object] | None = None,
        *,
        fields: Sequence[str] | None = None,
        value_limit: int | None = None,
        tier3_fields: Sequence[Tier3FacetSpec] = (),
    ) -> tuple[dict[str, FacetFieldCounts], int]:
        """Distinct-value counts per facet field within a filter slice.

        Returns a mapping keyed by the requested ``fields`` (every
        ``DOCUMENT_FACET_FIELDS`` entry when None) -- each value a
        ``FacetFieldCounts`` whose ``values`` maps distinct non-null
        field values to matching-document counts, ordered by descending
        count then value, and whose ``total_distinct`` is the true
        distinct-value count for the slice -- plus the total count of
        documents matching the filters. ``value_limit`` caps each
        field's ``values`` to the top entries in that ordering (None =
        uncapped); ``total_distinct`` is unaffected by the cap.
        Unrequested fields are not aggregated. Fields with no matching
        values map to ``({}, 0)``. Applies no default failed-pipeline
        exclusion, matching catalog enumeration.

        ``fields`` may name any ``ALL_FACET_FIELDS`` entry; an agent field
        aggregates the agent's name. Each ``tier3_fields`` entry adds a row
        keyed by its ``name``, aggregated over the slice narrowed to the
        entry's doc_types and carrying an ``absent_count``.
        """

    @abstractmethod
    async def latest_principal_names(self) -> dict[str, str | None]:
        """Every principal key the vault records, with its latest display name.

        A key is any value of a document's ``created_by`` or
        ``last_modified_by`` or an edge's ``created_by``. Its name is the
        display-name snapshot of the most recent of those writes that
        recorded one, or None when no write of the key recorded a name, as
        for an application principal or an unauthenticated write. The name
        labels a key and resolves a caller's name to keys; it never
        identifies a principal (CAS-ADR-056).
        """

    @abstractmethod
    async def find_documents_by_title(self, title: str) -> list[Document]:
        """Return documents whose title matches exactly."""

    @abstractmethod
    async def search_metadata(
        self,
        query: str,
        limit: int = 20,
        filters: dict[str, object] | None = None,
        *,
        demoted_lifecycle_statuses: frozenset[str],
    ) -> list[Document]:
        """Keyword search over a document's authored metadata.

        The title and the tags are authored and admit a document. The source
        path is derived -- incidental to how the document arrived -- so it may
        order the admitted but never widen them (CAS-ADR-049 Decision 4).

        Ordered by match quality first -- a title match above a source-path
        match -- and then, among matches of equal quality, by preference:
        documents in a ``demoted_lifecycle_statuses`` state last, then the most
        recent, ties broken on the primary key.
        A document's date for that purpose is its authored ``document_date``,
        falling back to the date it was last modified; one with neither sorts
        last. Callers truncate this result and may score by position, so the
        ordering decides which matches survive the cut and which come first.
        Preferring the newer of two equally good matches is deliberate.

        **Filtering happens here, ahead of the cut.** ``filters`` takes the
        same shape ``query_documents`` accepts and resolves with the same
        semantics. A caller must not narrow this result itself and expect the
        survivors to be its own best matches: what the ordering above ranks is
        whatever the ``WHERE`` clause admitted, so the cut a caller receives is
        the best of the documents *it is eligible for* only if its constraints
        were supplied here. Applying them afterwards ranks over the whole
        corpus and can return a full cut of documents the caller then discards
        entirely.

        Failed-pipeline documents are excluded unless ``filters`` names a
        ``pipeline_status`` -- the rule ``query_documents`` follows, inherited
        rather than separately switchable, because a boost has no use for a
        failed document its caller did not ask for. ``has_authority_scope`` is
        the one key here that is not also an equality: it admits documents
        whose ``authority_scope`` is set and non-empty, which is what a caller
        scoped to authoritative documents can use.

        ``demoted_lifecycle_statuses`` has no default on purpose. Which states
        mean a document has been displaced is the vault's to declare, not the
        store's to assume; a caller mirroring the retrieval rerank passes
        ``LifecycleConfig.displaced_states()``. An empty set leaves lifecycle
        out of the order.
        """

    @abstractmethod
    async def search_abstracts(
        self,
        query: str,
        limit: int = 20,
        filters: dict[str, object] | None = None,
        *,
        demoted_lifecycle_statuses: frozenset[str],
    ) -> list[Document]:
        """Keyword search over generated semantic abstracts.

        Ordered by the same preference terms the sibling above applies beneath
        its match-quality keys, and for the same reason, but with nothing ahead
        of them. Containment in an abstract admits a document and says nothing
        about how well it matched, so there is no quality signal to rank the
        set by first.

        ``filters`` means what it means above, and for the same reason: the
        cut is drawn from the documents the ``WHERE`` clause admitted, so a
        caller's constraints belong here rather than on the result. The
        failed-pipeline default is the same one too, and so is
        ``demoted_lifecycle_statuses``.
        """

    # --- Tier3 unique indexes ---
    @abstractmethod
    async def ensure_tier3_unique_index(self, doc_type: str, field: str) -> None:
        """Create the partial unique index enforcing a tier3 field's uniqueness."""

    @abstractmethod
    async def drop_tier3_unique_index(self, doc_type: str, field: str) -> None:
        """Drop the tier3 unique index for a (doc_type, field) pair."""

    @abstractmethod
    async def tier3_unique_index_exists(self, doc_type: str, field: str) -> bool:
        """Return True if the tier3 unique index for this pair exists."""

    @abstractmethod
    async def drop_tier3_unique_indexes_except(self, keep: set[str]) -> list[str]:
        """Drop every tier3 unique index whose name is not in ``keep``.

        Returns the names dropped, so an index whose declaration was
        withdrawn stops enforcing a constraint no configuration states.
        """

    @abstractmethod
    async def find_chain_heads_with_tier3_value(
        self, doc_type: str, field: str
    ) -> list[tuple[object, list[str]]]:
        """Group chain-head documents by their tier3 field value.

        Returns (value, [head_ids]) pairs so callers can detect collisions
        before enabling a uniqueness constraint.
        """

    # --- Edges ---
    @abstractmethod
    async def list_edge_type_definitions(self) -> list[EdgeDefinition]:
        """Return the durable definitions from this vault."""

    @abstractmethod
    async def insert_edge(
        self,
        edge: Edge,
        on_conflict: OnConflict = "raise",
        *,
        replacing: Collection[str] = (),
    ) -> tuple[Edge, bool]:
        """Insert an edge; return (edge, created). on_conflict picks raise vs no-op.

        Raises SupersessionCycle, writing nothing, for a new supersedes edge
        whose source its target already supersedes, directly or not.
        ``replacing`` names supersedes edges the new one takes the place of:
        one that would close such a loop is deleted in the same transaction.
        """

    @abstractmethod
    async def find_edge_by_natural_key(
        self, source_id: str, target_id: str | None, edge_type: str
    ) -> Edge | None:
        """Look up an edge by its (source, target, type) natural key."""

    @abstractmethod
    async def supersede_atomic(
        self,
        predecessor_id: str,
        predecessor_updates: dict,
        edge: Edge,
        *,
        replacing: Collection[str] = (),
    ) -> Document | None:
        """Atomically mark a predecessor superseded and insert the supersedes edge.

        Raises ValueError before opening a transaction if the edge endpoints are equal.
        Raises SupersessionCycle and honors ``replacing`` as ``insert_edge`` does.
        """

    @abstractmethod
    async def insert_with_supersede_atomic(
        self,
        new_doc: Document,
        predecessor_id: str,
        predecessor_updates: dict,
        edge: Edge,
        *,
        processing_stage: str | None = None,
        refuse_duplicate: bool = False,
        refuse_shared_path: bool = False,
        confirm_source: SourceReservation | None = None,
    ) -> tuple[Document, Document]:
        """Insert and supersede atomically; return both rows from that transaction.

        ``refuse_duplicate`` and ``refuse_shared_path`` are those of
        ``insert_document``; a refusal leaves the predecessor as it was.

        Raises ValueError before opening a transaction if the edge endpoints are equal.
        Snapshots include edge effects and this insertion's own admission fence.
        Return only after commit succeeds; later hydration must not substitute a
        newer operation's processing attempt.
        """

    @abstractmethod
    async def get_edges_by_source(self, source_id: str, edge_type: str | None = None) -> list[Edge]:
        """Return edges originating at a source, optionally filtered by type."""

    async def get_edges_by_source_with_failures(
        self, source_id: str
    ) -> tuple[list[Edge], list[EdgeReadFailure]]:
        """Return a source's outbound edges plus per-row validation failures.

        Default: delegate to :meth:`get_edges_by_source` and report no
        failures, which is correct for stores whose rows were all validated at
        insert time. A store that can hold pre-validation history overrides
        this to convert each row independently, so one malformed row is
        reported as an :class:`EdgeReadFailure` instead of aborting the whole
        enumeration.
        """
        return await self.get_edges_by_source(source_id), []

    @abstractmethod
    async def get_edges_by_target(self, target_id: str, edge_type: str | None = None) -> list[Edge]:
        """Return edges pointing at a target, optionally filtered by type."""

    @abstractmethod
    async def query_edges(
        self,
        *,
        filters: dict[str, object] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[EdgeQueryRow], int]:
        """Filtered, paginated edge enumeration with computed retraction state."""

    @abstractmethod
    async def get_supersedes_lineage(self, doc_id: str) -> list[str]:
        """Return the ordered supersedes lineage ids reachable from a document."""

    @abstractmethod
    async def has_supersedes_successor(self, doc_id: str) -> bool:
        """Return True if any edge supersedes this document."""

    @abstractmethod
    async def has_supersedes_predecessor(self, doc_id: str) -> bool:
        """Return True if this document supersedes another."""

    @abstractmethod
    async def find_tombstone_candidates(self, lineage_ids: list[str]) -> list[str]:
        """Return lineage ids eligible for tombstoning during a merge."""

    @abstractmethod
    async def merge_atomic(
        self,
        merged_from_edge: Edge,
        tombstone_edge_ids: list[str],
        tombstone_version: str,
    ) -> None:
        """Atomically record a merge: insert the merged_from edge and tombstones."""

    @abstractmethod
    async def read_link_context(
        self, request: LinkRequest, policy: ResolutionPolicy
    ) -> LinkReadContext:
        """Pre-fetch the state needed to validate and execute a link request."""

    @abstractmethod
    async def get_retracts_for_edges(self, edge_ids: list[str]) -> dict[str, list[Edge]]:
        """Map each edge id to the retracts edges that disclaim it."""

    @abstractmethod
    async def get_edge(self, edge_id: str) -> Edge | None:
        """Return the edge with this id, or None if absent."""

    @abstractmethod
    async def delete_edge(self, edge_id: str) -> bool:
        """Delete an edge by id; return True if a row was removed."""

    @abstractmethod
    async def find_documents_by_hashes(
        self, hashes: list[str], *, prefer_lifecycle_statuses: frozenset[str]
    ) -> dict[str, str]:
        """Map content hashes to the id of one document carrying each.

        A document carries a hash when it is either its ``source_content_hash``
        (the bytes delivered at ingest) or its ``stored_content_hash`` (the
        retained copy). The two differ where the vault-source binding rewrites
        its copy at rest (CAS-ADR-043), and bytes downloaded from such a vault
        hash to the stored one, so a caller asking whether the vault already
        holds some bytes needs both.

        Hashes no document carries are absent from the mapping. Several
        documents may carry one hash -- identical bytes at another path, a
        predecessor a supersession retired, or one document's delivered bytes
        that are another's retained copy -- and one of them represents the
        hash, so the answer does not depend on storage order. Which one is
        stated here: a document whose lifecycle status is in
        ``prefer_lifecycle_statuses`` outranks one whose status is not; among
        equals, a document carrying the hash as its ``source_content_hash``
        outranks one carrying it only as its ``stored_content_hash``; and
        among those the lowest document id by byte value wins. Byte value,
        not a locale's ordering: a collation that sorts punctuation by its own
        rules would make the answer depend on where the store runs, and would
        put two bindings of this port at odds on the same vault.

        The preference is a *rank*, not a filter. A hash carried only by
        documents outside the preferred set still answers, with the lowest id
        among them -- a caller asking whether a vault already holds these
        bytes needs a yes even when the only holder was retired. An empty set
        is a legitimate argument and means no preference at all, leaving the
        id tie-break to decide alone.

        The parameter has no default on purpose. Which states a supersession
        does not retire a document into is the vault's to declare, not the
        store's to assume, and a default would be the store choosing a
        lifecycle policy on behalf of every caller that did not think about
        it. A caller preferring the versions still standing passes
        ``LifecycleConfig.supersession_surviving_states()``.
        """

    @abstractmethod
    async def find_documents_by_source_paths(self, source_paths: list[str]) -> dict[str, str]:
        """Map source paths to the content hash of one document carrying each.

        Paths no document carries are absent from the mapping. Several
        documents may share a source path (re-ingest, supersession); the
        lowest document id by byte value represents the path, so the answer
        does not depend on storage order or on the store's locale. No
        lifecycle filtering is applied.
        """

    @abstractmethod
    async def find_document_ids_by_source_paths(
        self, source_paths: list[str]
    ) -> dict[str, list[str]]:
        """Map source paths to the ids of *every* document carrying each.

        The companion of :meth:`find_documents_by_source_paths`, which answers
        a different question: that one collapses the several-documents-one-path
        case to a single representative, because provenance needs one answer.
        A caller asking who else holds a path needs all of them, so nothing is
        collapsed here. Ids are ordered by byte value within a path so the
        answer depends on neither storage order nor the store's locale; paths
        no document carries are absent from the mapping. No lifecycle
        filtering is applied.
        """

    @abstractmethod
    @asynccontextmanager
    async def reserve_source_names(
        self,
        paths: Collection[str],
        safe_after_removal: Callable[[str, str], Awaitable[bool]],
        resolve: SourcePathResolver | None = None,
    ) -> AsyncIterator[SourceReservation]:
        """Reserve candidate names, yielding a check for the registering write."""
        raise NotImplementedError
        yield

    @abstractmethod
    async def remove_unheld_source(
        self,
        path: str,
        version: str,
        remove: Callable[[], Awaitable[None]],
        resolve: SourcePathResolver | None = None,
    ) -> None:
        """Remove under exclusion from reuse and registration, only if no record names it."""

    @abstractmethod
    async def find_source_path_holders(
        self,
        source_paths: Collection[str],
        resolve: SourcePathResolver | None = None,
    ) -> dict[str, list[SourcePathHolder]]:
        """Map each path's :func:`source_path_key` to every document naming it.

        Unlike :meth:`find_document_ids_by_source_paths`, which matches the
        stored string, this finds every spelling that may name the same file.
        Holders are in id order by byte value. Keys no document names are
        absent, and no lifecycle filtering is applied.
        """

    @abstractmethod
    async def list_non_canonical_source_paths(self) -> dict[str, str]:
        """Map document id to stored source_path, for paths not in plain form.

        A record is selected when its stored path carries something a plain
        POSIX form reduces -- a ``.`` segment, a doubled separator, or a
        trailing one. Each is mapped to the value the record holds, not to its
        plain form: deciding what that form is, and whether the path has one at
        all, belongs to the caller.

        Every binding answers with :data:`NON_CANONICAL_SOURCE_PATH_PATTERN`,
        so the question is asked once rather than approximated per backend.

        The selection is a **superset**, not an exact answer: it is syntactic,
        while whether a plain form actually differs is a question about the
        path reducer. A few spellings match the pattern and still reduce to
        themselves -- ``.``, ``/``, and anything under a ``//`` root, which
        POSIX leaves implementation-defined and the reducer preserves. A caller
        that reduces each candidate and compares finds nothing to do for those.
        Settling it there is deliberate: a predicate exact enough to exclude
        them would have to re-encode the reducer's own treatment of ``//``, and
        a second encoding of that rule is the drift this method exists to
        avoid.

        ``..`` is not a selector. It is preserved rather than resolved, so such
        a path is already the only spelling of itself and there is nothing here
        to reduce. No lifecycle filtering is applied.
        """

    @abstractmethod
    async def record_retained_package(self, document_id: str, entry: dict) -> bool:
        """Save evidence only if the stored digest still matches."""

    @abstractmethod
    async def retained_package(self, document_id: str) -> dict | None:
        """Read the retained Office package evidence, if any."""

    @abstractmethod
    async def record_reprojection_skip(
        self, document_id: str, adapter_version: str | None, reason: str
    ) -> None:
        """Record that re-projecting a document could not repair it.

        The repair is bringing its stored passages current, or establishing that
        its projection holds no readable text. ``adapter_version`` is the version
        of the adapter that tried, or null when none was registered for the
        document's format, and ``reason`` says
        why it could not. A later record replaces an earlier one. The record is
        kept apart from the document's ``adapter_version``, which states whose
        output the stored passages are: a failed attempt is not that.
        """

    @abstractmethod
    async def reprojection_skips(self) -> dict[str, str | None]:
        """Map each document with a recorded re-projection skip to its adapter version.

        The value is the version :meth:`record_reprojection_skip` recorded, so a
        caller can tell a skip the current adapter made from one an earlier
        adapter, or none, made. No lifecycle filtering is applied.
        """

    @abstractmethod
    async def record_passage_division_examined(self, document_id: str, mark: str) -> None:
        """Record the mark under which a document's passages were examined for division.

        The mark names the embedder identity, division rule and content hash the
        examination ran under (see ``passage_division_mark``). A later record
        replaces an earlier one. It states only that an examination ran under that mark,
        whatever it found; it is not a pipeline outcome.
        """

    @abstractmethod
    async def passage_division_examined(self) -> dict[str, str]:
        """Map each document whose passages were examined for division to its mark.

        No lifecycle filtering is applied.
        """

    @abstractmethod
    async def clear_reprojection_skip(self, document_id: str) -> None:
        """Remove a document's recorded re-projection skip, if it has one.

        Called when something that could make the document repairable happens
        -- its retained source is restored, or found already intact against
        what the record expects -- so the record does not outlive the condition
        it describes.
        """

    # --- Out-of-band removal / selection ---
    # These exist to support out-of-band operator purge tooling. Document
    # removal is absent from the SAGE request surface by the No-Delete
    # Invariant (CAS-ADR-029); it lives behind the port for maintenance use.
    @abstractmethod
    async def remove_document(self, document_id: str) -> None:
        """Delete a document's entire graph footprint in one transaction.

        Removes the ``documents`` row together with its tags and every edge
        and staging edge that references it at either end. Coordination is
        internal to this store only; no cross-store atomicity is implied
        (CAS-ADR-042 weakest-binding), so the content store is removed in a
        separate call. Absent target is a no-op.
        """

    @abstractmethod
    async def find_documents_ingested_between(
        self, since: datetime, until: datetime | None = None
    ) -> list[Document]:
        """Return documents whose ingest time falls in a half-open window.

        Selects on ``created_at`` (ingest time): lower bound inclusive, upper
        bound exclusive (``since <= created_at < until``). ``until=None``
        leaves the window open at the top. Bounds are timezone-aware and are
        compared as instants, whatever offset they carry. Results are ordered
        by ``created_at`` ascending.
        """

    # --- Staging edges ---
    @abstractmethod
    async def list_staging_edges(self) -> list[StagingEdge]:
        """Return all pending staging edges."""

    @abstractmethod
    async def get_staging_edge(self, edge_id: str) -> StagingEdge | None:
        """Return the staging edge with this id, or None if absent."""

    @abstractmethod
    async def insert_staging_edge(
        self, edge: StagingEdge, on_conflict: OnConflict = "raise"
    ) -> tuple[StagingEdge, bool]:
        """Insert a staging edge; return (edge, created)."""

    @abstractmethod
    async def delete_staging_edge(self, edge_id: str) -> bool:
        """Delete a staging edge by id; return True if a row was removed."""

    @abstractmethod
    async def count_staging_edges(self) -> int:
        """Return the number of pending staging edges."""

    # --- Statistics ---
    @abstractmethod
    async def get_document_counts_by_field(self, field: str) -> dict[str, int]:
        """Return document counts grouped by a metadata field's value."""

    @abstractmethod
    async def get_edge_counts_by_type(self) -> dict[str, int]:
        """Return edge counts grouped by edge type."""

    @abstractmethod
    async def get_total_document_count(self) -> int:
        """Return the total number of documents."""

    @abstractmethod
    async def get_total_edge_count(self) -> int:
        """Return the total number of edges."""

    @abstractmethod
    async def get_last_ingestion_at(self) -> datetime | None:
        """Return the most recent ingestion timestamp, or None if empty."""

    @abstractmethod
    async def count_documents_by_pipeline_status(
        self, status: str, exclude_lifecycle_statuses: Sequence[str] = ()
    ) -> int:
        """Return the number of documents in a given pipeline status.

        ``exclude_lifecycle_statuses`` drops documents whose
        ``lifecycle_status`` appears in the sequence. The empty default
        counts every document at the status, so a caller that wants the
        whole population says nothing; a caller reporting an operator
        worklist passes the vault's terminal states, since remediating a
        document in one of those is not work an operator needs to take
        up. That is a claim about operator attention and not about what
        the system will touch: the automatic re-abstraction paths select
        on pipeline status alone and reach such a document regardless of
        its lifecycle.
        """

    @abstractmethod
    async def clear_pipeline_error_for_statuses(self, statuses: list[str]) -> int:
        """Null pipeline_error on documents whose pipeline_status is in ``statuses``.

        Only rows that actually carry a non-null pipeline_error are touched;
        the return value is the number of rows changed, so a caller can report
        the repair only when there was something to repair. Idempotent: a
        second call over the same statuses returns 0.
        """

    @abstractmethod
    async def drop_retired_users_table(self) -> bool:
        """Drop the table a retired per-vault user registry left behind.

        Returns whether there was one to drop, so a caller can report the
        repair only when it did something. Idempotent: a second call returns
        False.
        """

    @abstractmethod
    async def list_pending_metadata_documents(
        self,
        exclude_lifecycle_statuses: Sequence[str] = (),
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Document]:
        """Return documents awaiting metadata confirmation, ordered by id.

        ``exclude_lifecycle_statuses`` drops documents whose
        ``lifecycle_status`` appears in the sequence, on the same terms
        as ``count_documents_by_pipeline_status``. The empty default
        returns every unconfirmed document, which is what the
        metadata-review queue wants: reviewing a retired document's
        metadata is legitimate, and the queue is the only surface that
        reaches it. A caller counting outstanding work passes the
        vault's terminal states instead.

        ``limit`` and ``offset`` page the result; ``None`` returns every
        row from ``offset`` on. The id order is total, so successive pages
        neither repeat nor skip a document the queue held throughout.
        """

    @abstractmethod
    async def count_pending_metadata_documents(
        self, exclude_lifecycle_statuses: Sequence[str] = ()
    ) -> int:
        """Count the documents ``list_pending_metadata_documents`` would
        return under the same exclusion, without reading them."""

    @abstractmethod
    async def measured_byte_size(self) -> int:
        """Return the graph store's on-disk byte footprint.

        Read-only. The substrate-native total size of the document/edge/user
        tables (e.g. a file-size sum for a file-backed store, or the total
        relation size for a relational one), so the dashboard can report
        graph-store size without knowing which binding is active. Returns 0
        for substrates with no on-disk presence and when the underlying
        tables have not been created yet.
        """

    # --- Traversal ---
    @abstractmethod
    async def traverse(
        self,
        start_id: str,
        edge_type: str | None,
        direction: str,
        depth: int,
        row_limit: int | None = None,
        inherited_types: tuple[str, ...] = (),
    ) -> list[dict]:
        """Walk the edge graph from a start document.

        A document already on a row's path ends that path rather than
        extending it. With ``row_limit``, at most ``row_limit + 1`` rows are
        returned; more than ``row_limit`` means the walk was cut short.
        """

    @abstractmethod
    async def chain_walk(self, start_id: str, edge_type: str) -> list[dict]:
        """Walk an edge chain to both ends, returning ordered positional metadata."""

    @abstractmethod
    async def list_provenance_edges(self, edge_types: list[str]) -> list[dict]:
        """Return provenance edges of the requested types for integrity checks."""

    @abstractmethod
    async def head_with_hash_for_chain(self, target_id: str, edge_type: str = "supersedes") -> dict:
        """Return the chain head id and its source content hash for a target."""
