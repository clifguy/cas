"""Shared passage division for projections and stored sections."""

from collections.abc import Callable, Sequence
from typing import Protocol

from sage.adapters.interfaces import Chunk
from sage.adapters.tokenization import MAX_TOKENIZATION_CHARACTERS
from sage.services.passage_split import (
    embedding_input,
    group_sections,
    paragraphs_of,
    section_text,
    split_passage,
)
from sage.source_adapters.base import ProjectionResult


class Tokenizer(Protocol):
    @property
    def max_input_tokens(self) -> int: ...

    def count_tokens(self, text: str) -> int: ...


def divide_projection(
    provider: Tokenizer,
    document_id: str,
    projection: ProjectionResult,
) -> list[Chunk]:
    """Build passages from a projection, retaining prebuilt passages as supplied.

    Otherwise each heading starts a section. See ``divide_sections`` for the
    input budget and exceptions to it.
    Every passage carries its section's heading path and section index;
    ``chunk_index`` numbers passages across the document.

    A section is emitted whether or not the heading has immediate body
    content. A heading whose next paragraph is another heading at the same
    or higher level (e.g. a heading like "DETAILED DESCRIPTION"
    immediately followed by another section marker) ends up with empty body
    content -- but its heading_path must still enter the FTS index so that
    searches for the heading text find the document, matching the behavior
    of Word's Find on a heading paragraph.

    Text before the first heading belongs to no heading, and is the first
    section, addressed by the empty heading path -- the address text under
    no heading has in a document without headings, where the whole text is
    that one section. Every heading keeps the address it has without it.

    Passages carry projected content only. Document-identity signals
    (title, source filename, tags, semantic abstract, and their
    expansions) live on the document surface (CAS-ADR-049).
    """
    if projection.passages is not None:
        return [
            Chunk(
                document_id=document_id,
                heading_path=p.heading_path,
                content=p.content,
                keyword_content=p.keyword_content,
                chunk_index=index,
                section_index=p.section_index,
            )
            for index, p in enumerate(projection.passages)
        ]
    sections: list[tuple[str, str]] = []
    starts: list[tuple[int, ...]] = []
    if projection.headings and projection.preamble.strip():
        sections.append(("", projection.preamble))
        starts.append(projection.paragraph_starts)
    for heading in projection.headings:
        # Prepend the ATX heading line to the section's content so the
        # heading mark survives into the reconstructed projection text.
        # Without this, _get_projection_text emits prose-only text and
        # round-trip through re-ingestion loses the heading hierarchy.
        atx_line = ("#" * heading.level) + " " + heading.text
        content = f"{atx_line}\n\n{heading.content}" if heading.content else atx_line
        sections.append((heading.path, content))
        shift = len(content) - len(heading.content)
        starts.append(tuple(start + shift for start in heading.paragraph_starts))

    # If no headings, the full text is a single section
    if not sections and projection.text.strip():
        sections.append(("", projection.text))
        starts.append(projection.paragraph_starts)

    paragraphs = None
    if projection.split_paragraphs:
        paragraphs = [
            paragraphs_of(content, frozenset(at))
            for (_, content), at in zip(sections, starts, strict=True)
        ]
    return divide_sections(provider, document_id, sections, paragraphs=paragraphs)


def divide_sections(
    provider: Tokenizer,
    document_id: str,
    sections: Sequence[tuple[str, str]],
    *,
    paragraphs: Sequence[Sequence[str]] | None = None,
) -> list[Chunk]:
    """Divide ``(heading_path, content)`` sections using the embedding budget.

    ``paragraphs`` cuts each section's content into pieces that are passages of
    their own, however short, so that only one over the budget is divided further.

    A path leaving less than a quarter of the budget (rounded down) keeps
    the entire section together. That section, or an indivisible code point
    or CRLF pair, can exceed the budget.

    The one division both ingest and the stored-passage migration apply, so
    a migrated document and a freshly ingested one hold identical passages.
    A change to what it writes raises ``PASSAGE_DIVISION_RULE``.
    """
    chunks: list[Chunk] = []
    for section_index, (heading_path, content) in enumerate(sections):
        fits = fits_embedding_input(provider, heading_path)
        # A heading path that leaves under a quarter of the bound for content
        # divides a section into slivers, each embedded as mostly the same
        # path, and past the bound into a passage per code point. The
        # section stays whole instead.
        room = (
            provider.max_input_tokens - provider.count_tokens(embedding_input(heading_path, ""))
            if len(heading_path) + (2 if heading_path else 0) <= MAX_TOKENIZATION_CHARACTERS
            else 0
        )
        crowded = room < provider.max_input_tokens // 4
        if crowded:
            pieces = [content]
        else:
            parts = paragraphs[section_index] if paragraphs is not None else [content]
            pieces = [piece for part in parts for piece in split_passage(part, fits)]
        for piece in pieces:
            chunks.append(
                Chunk(
                    document_id=document_id,
                    heading_path=heading_path,
                    content=piece,
                    chunk_index=len(chunks),
                    section_index=section_index,
                )
            )
    return chunks


def fits_embedding_input(provider: Tokenizer, heading_path: str) -> Callable[[str], bool]:
    """Whether a passage under ``heading_path`` is embedded whole.

    Tests the text Stage 2 embeds (``embedding_input``). No binding counts
    more tokens than UTF-8 bytes plus two, so text that plainly fits by
    bytes is admitted without being counted; only a candidate for division
    is tokenized.
    """
    bound = provider.max_input_tokens

    def fits(piece: str) -> bool:
        # Check character lengths before joining or encoding. UTF-8 is at
        # most four bytes per code point, so every actual tokenizer input
        # and its encoding allocations have a finite bound.
        if (
            len(heading_path) + (2 if heading_path else 0) + len(piece)
            > MAX_TOKENIZATION_CHARACTERS
        ):
            return False
        text = embedding_input(heading_path, piece)
        if len(text.encode("utf-8")) + 2 <= bound:
            return True
        return provider.count_tokens(text) <= bound

    return fits


def redivide_stored(
    provider: Tokenizer, document_id: str, stored: Sequence[Chunk], *, split_paragraphs: bool
) -> list[Chunk] | None:
    """Divide stored sections anew, leaving explicit cell evidence untouched.

    ``split_paragraphs`` is the choice the stored passages were made under
    (``selective_embedding.paragraphs_were_split``). Passages made under it stay
    apart, since only the source can say that some formats' lines are paragraphs.
    """
    if any(chunk.keyword_content is not None for chunk in stored):
        return None
    sections = group_sections(stored)
    divided = divide_sections(
        provider,
        document_id,
        [(section[0].heading_path, section_text(section)) for section in sections],
        paragraphs=(
            [
                [p for passage in section for p in paragraphs_of(passage.content)]
                for section in sections
            ]
            if split_paragraphs
            else None
        ),
    )
    for chunk in divided:
        origin = sections[chunk.section_key][0]
        chunk.indexed_structure = origin.indexed_structure
        chunk.doc_type = origin.doc_type
        chunk.lifecycle_status = origin.lifecycle_status
        chunk.project = origin.project
    return divided
