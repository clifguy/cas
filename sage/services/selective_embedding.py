"""Bounded deterministic passage inference, separate from readable content publication."""

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace

from sage.adapters.interfaces import (
    Chunk,
    ContentStore,
    EmbeddingProvider,
    EmbeddingScopeChangedError,
    ProcessingOvertakenError,
)
from sage.models.coverage import (
    TITLE_NOT_EMBEDDED,
    CoverageDimension,
    ProcessingCoverage,
    ProcessingIdentity,
)
from sage.models.discovery import AuthoredExcerpt, EvidencePackage, SelectionConfig
from sage.models.schemas import Document
from sage.services.discovery_selection import select_discovery
from sage.services.document_surface import compose_document_surface
from sage.services.passage_split import embedding_input
from sage.source_adapters.base import ProjectionResult
from sage.source_adapters.structure import SourceFact

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PassageSelection:
    package: EvidencePackage
    config: SelectionConfig
    #: Reported while a selected passage still lacks a vector.
    recovery_limitations: tuple[str, ...] = ()
    #: Reported whatever the passages have: gaps in the document's own row.
    document_limitations: tuple[str, ...] = ()

    @property
    def identity(self) -> ProcessingIdentity:
        return self.package.identity.processing_identity()


class PassageWork(list[Chunk]):
    """Caller-local immutable admission binding traveling through the sizing seam."""

    def __init__(
        self,
        chunks: list[Chunk],
        document_id: str,
        attempt: int,
        selection: PassageSelection,
        embedded: dict[str, list[float]] | None = None,
    ) -> None:
        super().__init__(chunks)
        self.document_id = document_id
        self.attempt = attempt
        self.selection = selection
        #: Vectors this attempt already has, by the text they were made from.
        self.embedded = embedded or {}


# Passages leave one part in this many of the embedding allowance unused, so a
# title or tag edited later can still be embedded.
TITLE_SHARE = 32

# Vectors read back in one query, the bound ``read_embedding_vectors`` sets.
_VECTOR_READ_WINDOW = 4096

# Reasons that say an embedding run did not get to the end of its passages.
_UNFINISHED_LIMITATIONS = frozenset(
    {"embedding_pending", "embedding_failed", "embedding_interrupted"}
)

# The version of the rule that divides sections into passages
# (``passage_division.divide_sections``). Raise it when that rule changes
# what it writes, so passages examined under the earlier rule are examined again.
PASSAGE_DIVISION_RULE = 1


class StaleAttemptError(RuntimeError):
    """The document moved to a newer processing attempt, so this one may not write."""


def tokenizer_identity(provider: EmbeddingProvider) -> str:
    """Name the tokenizer and input bound passages are sized against.

    Two runs under the same identity count the same tokens against the same
    bound, so a passage division or selection made under one still holds.
    """
    return f"{type(provider).__name__}:exact:{provider.max_input_tokens}"


def passage_division_mark(provider: EmbeddingProvider, content_hash: str) -> str:
    """The mark a document's passages are examined for division under.

    It changes when the tokenizer, the input bound, the division rule
    (``PASSAGE_DIVISION_RULE``) or the document's content does -- each a reason
    its stored passages might no longer be what the division writes -- and
    under nothing else.
    """
    return f"{tokenizer_identity(provider)}/division:{PASSAGE_DIVISION_RULE}@{content_hash}"


def paragraphs_were_split(coverage: ProcessingCoverage) -> bool:
    """Whether a document's stored passages are its paragraphs, by its own record.

    Written with the passages themselves, so it says how they were made whatever
    the document's type asks for now. Passages stored before there was a choice
    carry no such record and were not split.
    """
    identity = coverage.projection.identity
    return identity is not None and identity.configuration.get("split_paragraphs") is True


def passage_allowance(config: SelectionConfig) -> dict[str, int]:
    """The allowance and the part of it withheld from passages, as admission takes them.

    Passages are chosen within what this leaves and admitted under the same
    limits, so one that is chosen is not then refused for want of room.
    """
    return {
        "max_inputs": config.max_excerpts,
        "max_tokens": config.max_tokens,
        "reserved_inputs": config.max_excerpts // TITLE_SHARE,
        "reserved_tokens": config.max_tokens // TITLE_SHARE,
    }


def title_tokens(provider: EmbeddingProvider, text: str) -> int | None:
    """What embedding a title and its tags costs, or None if that is not done.

    There may be no text, or more than the embedder takes whole.
    """
    if not text or len(text) > 32768:
        return None
    tokens = provider.count_tokens(text)
    return tokens if tokens <= provider.max_input_tokens else None


def select_passages(
    chunks: list[Chunk],
    projection: ProjectionResult,
    provider: EmbeddingProvider,
    source_hash: str,
    *,
    configuration: dict | None = None,
    title: str = "",
) -> PassageSelection:
    """Use the shared selector on complete passage inputs and exact inference tokens.

    A passage remains the same source slice and address whether selected or not.
    Unlike source-fact inspection, this selection's unit is the stored passage;
    occurrence runs therefore refer directly to stable chunk indexes.

    ``configuration`` is the inspection configuration the passages were made
    under, for a caller whose projection does not carry its evidence.

    ``title`` is the document's own embedding input. It is charged to the same
    allowance ahead of the passages, which are chosen within the rest of their
    share (``passage_allowance``).
    """
    prior = projection.discovery_evidence
    captured = json.loads(prior.identity.configuration_json) if prior else configuration or {}
    config = SelectionConfig(**captured.get("selection", {}))

    def facts() -> Iterable[SourceFact]:
        for chunk in chunks:
            yield SourceFact(
                chunk.heading_path or "document",
                "passage",
                f"chunk:{chunk.chunk_index}",
                chunk.chunk_index,
                str(chunk.section_key),
                chunk.authored_content,
                chunk.authored_content,
                chunk.heading_path,
            )

    def tokens(text: str) -> int:
        count = provider.count_tokens(text)
        # A provider may silently truncate an oversized input. Never admit one.
        return count if count <= provider.max_input_tokens else config.max_tokens + 1

    allowance = passage_allowance(config)
    title_cost = title_tokens(provider, title)
    package = select_discovery(
        facts(),
        source_hash=source_hash,
        adapter_version=projection.adapter_version,
        tokenizer=tokens,
        tokenizer_identity=tokenizer_identity(provider),
        config=config,
        adapter_configuration=captured.get("adapter", {}),
        excerpt_limit=allowance["max_inputs"]
        - allowance["reserved_inputs"]
        - (title_cost is not None),
        token_limit=allowance["max_tokens"] - allowance["reserved_tokens"] - (title_cost or 0),
        split_paragraphs=projection.split_paragraphs,
    )
    return PassageSelection(package, config)


def associated_indices(excerpt: AuthoredExcerpt) -> Iterable[int]:
    """Expand only established bounded source associations, incrementally."""
    for run in excerpt.associations:
        yield from range(run.start, run.end + 1)


def embedding_coverage(
    selection: PassageSelection,
    chunks: list[Chunk],
    limitations: list[str],
) -> CoverageDimension:
    represented = sum(c.embedding is not None for c in chunks)
    complete = represented == len(chunks)
    recovering = any(chunks[x.order].embedding is None for x in selection.package.selected)
    if complete:
        # A vector is kept when its passage is no longer chosen, so a narrower
        # choice need not leave anything out.
        limitations = [x for x in limitations if x != "selection_budget"]
    return CoverageDimension(
        scope="complete" if complete else "limited",
        identity=selection.identity,
        counts=[
            {
                "unit": "passages",
                "observed": len(chunks),
                "represented": represented,
                "total": len(chunks),
            }
        ],
        limitations=list(
            dict.fromkeys(
                [
                    *selection.document_limitations,
                    *(selection.recovery_limitations if recovering else ()),
                    *limitations,
                ]
            )
        )[:16],
        unknown_remainder=False,
    )


async def restore_selected_vectors(
    store: ContentStore,
    document_id: str,
    selection: PassageSelection,
    chunks: list[Chunk],
) -> None:
    """Reuse only matching positively established inputs, never ambiguous legacy vectors.

    A passage that has its vector keeps it whether or not it is chosen now: the
    vector is paid for, and what is chosen moves with the title and the limits.
    """
    coverage, previous, _ = await store.read_processing_artifacts(document_id)
    if coverage.passage_embeddings.identity != selection.identity:
        return
    old = {c.chunk_index: c for c in previous}
    representatives = [x.order for x in selection.package.selected]
    vectors = await store.read_embedding_vectors(document_id, representatives)
    for excerpt in selection.package.selected:
        vector = vectors.get(excerpt.order)
        prior = old.get(excerpt.order)
        if vector is None or prior is None:
            continue
        if embedding_input(prior.heading_path, prior.authored_content) != excerpt.input_text:
            continue
        for index in associated_indices(excerpt):
            chunks[index].embedding = vector
    others = [
        c.chunk_index
        for c in chunks
        if c.embedding is None
        and (prior := old.get(c.chunk_index)) is not None
        and (prior.heading_path, prior.authored_content) == (c.heading_path, c.authored_content)
    ]
    for start in range(0, len(others), _VECTOR_READ_WINDOW):
        window = others[start : start + _VECTOR_READ_WINDOW]
        for index, vector in (await store.read_embedding_vectors(document_id, window)).items():
            chunks[index].embedding = vector


async def embed_selected(
    store: ContentStore,
    provider: EmbeddingProvider,
    document_id: str,
    attempt: int,
    selection: PassageSelection,
    chunks: list[Chunk],
    embedded: dict[str, list[float]] | None = None,
) -> None:
    """Debit before inference, publish after each bounded shared-provider call.

    The configured input window (default eight, hard ceiling 32) and total
    token budget bound in-flight work. Association writes use windows of 128 references.
    An input is sent at most once in an attempt. One that an earlier attempt sent
    and whose vector is missing is sent and charged again, so an interrupted call
    costs its debit and never resets a source allowance. ``embedded`` holds
    vectors this attempt already made, by input text; they are stored, not sent.
    """
    embedded = embedded or {}
    limitations = list(selection.package.limitations)
    selected = selection.package.selected
    try:
        for start in range(0, len(selected), selection.config.max_in_flight):
            pending, established = [], []
            for excerpt in selected[start : start + selection.config.max_in_flight]:
                if chunks[excerpt.order].embedding is not None:
                    continue
                if excerpt.input_text in embedded:
                    established.append((excerpt, embedded[excerpt.input_text]))
                    continue
                decision = await store.admit_embedding(
                    document_id,
                    attempt,
                    selection.identity,
                    excerpt.input_text,
                    excerpt.token_count,
                    **passage_allowance(selection.config),
                )
                if decision == "stale":
                    raise StaleAttemptError("stale embedding admission")
                if decision != "admitted":
                    limitations.append("embedding_" + decision)
                    continue
                pending.append(excerpt)
            if pending:
                vectors = await provider.embed([x.input_text for x in pending])
                if len(vectors) != len(pending):
                    raise RuntimeError("embedding provider returned an incomplete increment")
                established.extend(zip(pending, vectors, strict=True))
            updates = {}
            for excerpt, vector in established:
                for index in associated_indices(excerpt):
                    chunks[index].embedding = vector
                    updates[index] = vector
                    if len(updates) == 128:
                        if not await store.publish_embedding_increment(
                            document_id,
                            attempt,
                            updates,
                            embedding_coverage(selection, chunks, limitations),
                        ):
                            raise StaleAttemptError("stale embedding publication")
                        updates = {}
            if updates and not await store.publish_embedding_increment(
                document_id,
                attempt,
                updates,
                embedding_coverage(selection, chunks, limitations),
            ):
                raise StaleAttemptError("stale embedding publication")
        if not await store.publish_embedding_increment(
            document_id,
            attempt,
            {},
            embedding_coverage(selection, chunks, limitations),
            indexing_complete=True,
        ):
            raise StaleAttemptError("stale indexing completion")
    except asyncio.CancelledError:
        try:
            await _record_interruption(
                store, document_id, attempt, selection, [*limitations, "embedding_interrupted"]
            )
        except Exception:
            # The cancellation is what the caller is waiting for.
            logger.exception("could not record the interrupted embedding of %s", document_id)
        raise
    except Exception:
        await _record_interruption(
            store, document_id, attempt, selection, [*limitations, "embedding_failed"]
        )
        raise


async def _record_interruption(
    store: ContentStore,
    document_id: str,
    attempt: int,
    selection: PassageSelection,
    limitations: list[str],
) -> None:
    """Add ``limitations`` to the coverage of an embedding run that did not finish.

    A failed database return can follow a committed transaction. Read the
    authoritative artifact evidence, never infer success from local vectors.
    """
    current, _, _ = await store.read_processing_artifacts(document_id)
    established = current.passage_embeddings.model_copy(
        update={
            "limitations": list(
                dict.fromkeys(
                    [
                        *current.passage_embeddings.limitations,
                        *selection.recovery_limitations,
                        *limitations,
                    ]
                )
            )[:16],
        }
    )
    await store.publish_embedding_increment(document_id, attempt, {}, established)


async def _nothing_left_to_embed(
    store: ContentStore,
    document_id: str,
    selection: PassageSelection,
    chunks: list[Chunk],
    recorded: CoverageDimension,
) -> bool:
    """Whether another run would embed nothing, with any passage it lacks reported.

    So it is when every chosen passage has its vector. It is too when the
    allowance would refuse each one that has none, and the coverage of a run
    that reached its end already records a refusal.
    """
    missing = [
        (x.input_text, x.token_count)
        for x in selection.package.selected
        if chunks[x.order].embedding is None
    ]
    if not missing:
        return True
    if "embedding_limited" not in recorded.limitations or _UNFINISHED_LIMITATIONS.intersection(
        recorded.limitations
    ):
        return False
    answers = await store.embedding_admission(
        document_id, selection.identity, missing, **passage_allowance(selection.config)
    )
    return all(answer == "limited" for answer in answers)


async def reindex_passages(
    store: ContentStore,
    provider: EmbeddingProvider,
    doc: Document,
    chunks: list[Chunk],
    *,
    configuration: dict,
    decision: str | None = None,
    adapter_version: str | None = None,
    spare_abstraction: bool = False,
    unchanged_since_read: bool = False,
) -> bool:
    """The migration/script seam uses the same source ledger and incremental writer.

    Stored passages alone establish their availability, never historical full
    source projection. Ordinary second runs reuse vectors and consume no inference,
    and write nothing if what is still missing is what the allowance refuses.
    Explicit scope expansion is attributable to the operator's recorded decision.

    The allowance is opened for the adapter version and configuration that made
    these passages, so a later recompute under the same ones finds it open.
    ``configuration`` has no default because a wrong one is not noticed until
    then. It names ``split_paragraphs`` where the passages are paragraphs.
    ``adapter_version`` defaults to the document's.

    With ``spare_abstraction``, a document whose abstract is pending or running
    raises ``AbstractionUnderwayError`` and is not written.

    With ``unchanged_since_read``, ``doc`` is a fresh read made before ``chunks``
    was, and a document that has changed since, or whose rebuild is outstanding,
    raises ``ProcessingOvertakenError``. A change that lands once the document is
    taken over raises ``StaleAttemptError``. Neither writes a passage.
    """
    chunks = [replace(chunk, embedding=None) for chunk in chunks]
    projection = ProjectionResult(
        "",
        [],
        doc.source_content_hash,
        adapter_version or doc.adapter_version or "unknown",
        doc.title or "",
        split_paragraphs=configuration.get("split_paragraphs") is True,
    )
    selection = select_passages(
        chunks,
        projection,
        provider,
        doc.source_content_hash,
        configuration=configuration,
        title=compose_document_surface(doc.id, doc).matchable,
    )
    prior, _, _ = await store.read_processing_artifacts(doc.id)
    read = doc.processing_coverage
    if unchanged_since_read and (prior.attempt, prior.projection.generation) != (
        read.attempt,
        read.projection.generation,
    ):
        # Before the scope check, which newer passages would fail for another reason.
        raise ProcessingOvertakenError("changed")
    if TITLE_NOT_EMBEDDED in prior.passage_embeddings.limitations:
        # Only the passages are written here, so the title's gap stands.
        selection = replace(selection, document_limitations=(TITLE_NOT_EMBEDDED,))
    await restore_selected_vectors(store, doc.id, selection, chunks)
    if decision is None:
        if not await store.embedding_scope_is_compatible(doc.id, selection.identity):
            raise EmbeddingScopeChangedError
        coverage, previous, _ = await store.read_processing_artifacts(doc.id)
        if (
            coverage.passage_embeddings.identity == selection.identity
            and [(c.heading_path, c.content, c.keyword_indexed, c.keyword_content) for c in chunks]
            == [(c.heading_path, c.content, c.keyword_indexed, c.keyword_content) for c in previous]
            and await _nothing_left_to_embed(
                store, doc.id, selection, chunks, coverage.passage_embeddings
            )
        ):
            return False
    attempt = await store.begin_processing_attempt(
        doc.id,
        spare_abstraction=spare_abstraction,
        unchanged_since=doc if unchanged_since_read else None,
    )
    if decision is not None:
        if not await store.authorize_reprocessing(doc.id, attempt, decision, abstract=False):
            raise StaleAttemptError("stale reprocessing decision")
    available = CoverageDimension(
        scope="limited",
        identity=selection.identity,
        counts=[
            {"unit": "passages", "observed": len(chunks), "represented": len(chunks), "total": None}
        ],
        limitations=["source_projection_completeness_unknown"],
        unknown_remainder=True,
    )
    keyword = CoverageDimension(
        scope="limited",
        identity=selection.identity,
        counts=[
            {
                "unit": "passages",
                "observed": len(chunks),
                "represented": sum(c.keyword_indexed for c in chunks),
                "total": None,
            }
        ],
        limitations=["source_keyword_completeness_unknown"],
        unknown_remainder=True,
    )
    if not await store.publish_processing(
        doc.id,
        attempt,
        {
            "projection": available,
            "keyword_indexing": keyword,
            "passage_embeddings": embedding_coverage(selection, chunks, ["embedding_pending"]),
        },
        chunks=chunks,
        indexing_complete=False,
        expected_version_token=doc.version_token if unchanged_since_read else None,
    ):
        raise StaleAttemptError("stale passage reprocessing publication")
    await embed_selected(store, provider, doc.id, attempt, selection, chunks)
    return True
