"""Source positions and embedding choices for comparison indexes."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from sage.adapters.interfaces import Chunk, EmbeddingProvider
from sage.adapters.tokenization import MAX_TOKENIZATION_CHARACTERS
from sage.services.discovery_selection import _spread
from sage.services.passage_division import Tokenizer, fits_embedding_input
from sage.services.passage_split import (
    _BOUNDARIES,
    embedding_input,
    group_sections,
    section_text,
    split_passage,
)
from sage.services.selective_embedding import associated_indices, select_passages
from sage.source_adapters.base import ProjectionResult


@dataclass(frozen=True)
class Treatment:
    name: str
    kind: str
    allowance: str
    tokens: int | None = None
    paragraph_minimum: int | None = None
    cap: int | None = None


def parse_treatments(rows: object) -> tuple[Treatment, ...]:
    if not isinstance(rows, list):
        raise ValueError
    seen = {"production"}
    result = []
    required = {"name", "kind", "allowance"}
    sizes = {"tokens", "paragraph_minimum"}
    for row in rows:
        if (
            not isinstance(row, dict)
            or not required <= row.keys()
            or row.keys() - required - sizes - {"cap"}
        ):
            raise ValueError
        name = row["name"]
        if not isinstance(name, str) or not re.fullmatch("[a-z0-9-]{1,40}", name) or name in seen:
            raise ValueError
        seen.add(name)
        if row["kind"] == "production":
            if row.keys() != required or row["allowance"] != "none":
                raise ValueError
        else:
            if (
                row["kind"] not in ("smaller", "combined")
                or row["allowance"] not in ("production", "none")
                or len(row.keys() & sizes) != 1
            ):
                raise ValueError
            for key in row.keys() - required:
                if type(row[key]) is not int or row[key] < (0 if key == "paragraph_minimum" else 1):
                    raise ValueError
        result.append(Treatment(**row))
    return tuple(result)


@dataclass(frozen=True)
class Unit:
    section_key: int
    start: int
    end: int
    heading_path: str
    text: str
    production_index: int | None
    keyword_content: str | None = None

    @property
    def embed_text(self) -> str:
        return self.text if self.keyword_content is None else self.keyword_content


def _paragraphs(
    text: str, minimum: int, provider: Tokenizer, fits: Callable[[str], bool]
) -> list[str]:
    paragraphs = []
    prefix = ""
    for part in _BOUNDARIES[0].split(text):
        if part.strip():
            paragraphs.append(prefix + part)
            prefix = ""
        elif paragraphs:
            paragraphs[-1] += part
        else:
            prefix += part
    pieces = []
    pending = ""
    for paragraph in paragraphs or [prefix]:
        if pending and not fits(pending + paragraph):
            pieces.append(pending)
            pending = ""
        parts = split_passage(paragraph, fits)
        pieces.extend(parts[:-1])
        pending += parts[-1]
        if fits(pending) and provider.count_tokens(pending) >= minimum:
            pieces.append(pending)
            pending = ""
    if pending:
        if pieces and fits(pieces[-1] + pending):
            pieces[-1] += pending
        else:
            pieces.append(pending)
    return pieces or [""]


def _pieces(provider: Tokenizer, t: Treatment, heading: str, text: str) -> list[str] | None:
    room = (
        provider.max_input_tokens - provider.count_tokens(embedding_input(heading, ""))
        if len(heading) + (2 if heading else 0) <= MAX_TOKENIZATION_CHARACTERS
        else 0
    )
    if room < max(provider.max_input_tokens // 4, t.tokens or 0):
        return None
    fits = fits_embedding_input(provider, heading)
    if t.tokens is not None:
        limit = t.tokens
        return split_passage(text, lambda part: fits(part) and provider.count_tokens(part) <= limit)
    return _paragraphs(text, t.paragraph_minimum or 0, provider, fits)


def divide(
    provider: Tokenizer, treatment: Treatment, passages: list[Chunk]
) -> tuple[list[Unit], int, list[str]]:
    cells = any(c.keyword_content is not None for c in passages)
    marks = {"cell_evidence"} if cells else set()
    ordered = []
    for section in group_sections(passages):
        first = section[0]
        originals = []
        start = 0
        for c in section:
            end = start + len(c.content)
            originals.append(
                Unit(
                    c.section_key,
                    start,
                    end,
                    c.heading_path,
                    c.content,
                    c.chunk_index,
                    c.keyword_content,
                )
            )
            start = end
        if cells or treatment.kind == "production":
            ordered.extend(originals)
            continue
        pieces = _pieces(provider, treatment, first.heading_path, section_text(section))
        if pieces is None:
            marks.add("crowded_heading")
            ordered.extend(originals)
            continue
        combined = treatment.kind == "combined"
        by_span = {(u.start, u.end): u for u in originals}
        units = list(originals) if combined else []
        start = 0
        for piece in pieces:
            end = start + len(piece)
            original = by_span.get((start, end))
            if original is None:
                units.append(Unit(first.section_key, start, end, first.heading_path, piece, None))
            elif not combined:
                units.append(original)
            start = end
        ordered.extend(sorted(units, key=lambda u: (u.start, -u.end)))
    if treatment.cap is None:
        return ordered, 0, sorted(marks)
    eligible = [
        i
        for i, u in enumerate(ordered)
        if treatment.kind != "combined" or u.production_index is None
    ]
    omitted = set(eligible) - {eligible[j] for j in _spread(len(eligible), treatment.cap)}
    return [u for i, u in enumerate(ordered) if i not in omitted], len(omitted), sorted(marks)


def select(
    provider: EmbeddingProvider,
    units: list[Unit],
    *,
    source_hash: str,
    adapter_version: str,
    configuration: dict,
    title: str,
    allowance: str,
) -> set[int]:
    if allowance == "none":
        return {
            i
            for i, u in enumerate(units)
            if u.embed_text.strip() and fits_embedding_input(provider, u.heading_path)(u.embed_text)
        }
    chunks = [
        Chunk(
            document_id="",
            heading_path=u.heading_path,
            content=u.text,
            keyword_content=u.keyword_content,
            chunk_index=i,
            section_index=u.section_key,
        )
        for i, u in enumerate(units)
    ]
    projection = ProjectionResult("", [], source_hash, adapter_version, title)
    selection = select_passages(
        chunks, projection, provider, source_hash, configuration=configuration, title=title
    )
    return {i for excerpt in selection.package.selected for i in associated_indices(excerpt)}
