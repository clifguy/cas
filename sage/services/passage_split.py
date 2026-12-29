"""Dividing a section into passages the embedder sees whole.

A section is what a heading addresses. A passage is what the index stores and
embeds. They coincide until a section is longer than the embedding provider's
input bound, which truncates everything past it; such a section is stored as
several consecutive passages sharing its heading path and its section index.

The division is an indexing concern, so every read that returns text or
structure treats a section's passages as the section: the passages are exact
contiguous slices of the section's text, and joining them back is plain
concatenation. Sections are joined to one another as they always were.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Collection, Iterable, Sequence
from itertools import accumulate

from sage.adapters.interfaces import Chunk
from sage.adapters.tokenization import (
    MAX_TOKENIZATION_CHARACTERS,
    require_bounded_tokenizer_length,
)

# The separator between sections in reconstructed text. A section's own
# passages are concatenated, because a division need not fall where this
# separator stood.
SECTION_SEPARATOR = "\n\n"

# Division points in order of preference: a blank line, then a line end. A line
# ends at CR LF, a lone CR or a lone LF, so a blank line is two consecutive line
# ends of any kinds. Each boundary sits after the run of line ends that forms
# it, so the run stays with the text it ends, a CR LF pair is never divided, and
# every unit concatenates back to the text it was cut from.
_BOUNDARIES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:(?<=\n\n)|(?<=[\r\n]\r\n)|(?<=[\r\n]\r))(?![\r\n])"),
    re.compile(r"(?<=[\r\n])(?![\r\n])"),
)


# A line with the line end that closes it, if one does.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def embedding_input(heading_path: str, content: str) -> str:
    """The text a passage is embedded as: its heading path, then its content.

    The path travels with the embedder input only, so a passage's vector keeps
    its section's context even where the passage does not open with the heading
    line.
    """
    require_bounded_tokenizer_length(
        len(heading_path) + (len(SECTION_SEPARATOR) if heading_path else 0) + len(content)
    )
    return f"{heading_path}{SECTION_SEPARATOR}{content}" if heading_path else content


def split_passage(text: str, fits: Callable[[str], bool]) -> list[str]:
    """Divide ``text`` into consecutive pieces that each satisfy ``fits``.

    Returns ``[text]`` when the whole fits within the finite character work
    bound. Larger text is divided even if a tokenizer could collapse it (for
    example a long WordPiece word represented by one [UNK]). No text is lost.
    Otherwise the text is cut into
    units -- paragraphs, then lines within a paragraph too long to fit, then
    code points within a line too long to fit -- and the units are packed
    greedily, each piece taking the longest run of units that fits. A unit is
    divided only when it does not fit by itself, so a paragraph that fits is
    never split across pieces.

    A line ends at CR LF, a lone CR or a lone LF, and a paragraph ends at a
    blank line in any of those endings.

    The pieces concatenate to ``text`` exactly. A code point is the smallest
    unit, and a CR LF pair is taken as one, so a piece never ends inside a
    UTF-8 sequence or between the two halves of a line end; and a unit that
    does not fit by itself is emitted alone, so the division terminates for
    any predicate.

    ``fits`` is assumed monotone -- a text that fits has every prefix fit -- in
    that the longest fitting run is found by search. Each piece returned was
    itself tested, so a predicate that is not strictly monotone can shorten
    pieces but never admit one that does not fit.
    """

    def bounded_fits(candidate: str) -> bool:
        return len(candidate) <= MAX_TOKENIZATION_CHARACTERS and fits(candidate)

    if bounded_fits(text):
        return [text]
    return _pack(_units(text, bounded_fits, 0), bounded_fits)


def paragraphs_of(text: str, starts: Collection[int] = ()) -> list[str]:
    """Cut ``text`` into one piece for each paragraph.

    A paragraph ends at a blank line, which may hold spaces or tabs, and before
    a line that opens at one of ``starts``. Blank text stays with the paragraph
    before it, or with the first paragraph where none precedes it, so every
    piece but that of a wholly blank text has something to say. The pieces
    concatenate to ``text`` exactly.
    """
    pieces: list[str] = []
    opened = 0
    spoken = blank = False
    for line in _LINE.finditer(text):
        if not line.group().strip():
            blank = True
            continue
        if spoken and (blank or line.start() in starts):
            pieces.append(text[opened : line.start()])
            opened = line.start()
        spoken, blank = True, False
    return [*pieces, text[opened:]]


def _units(text: str, fits: Callable[[str], bool], level: int) -> list[str]:
    """Cut a ``text`` that does not fit into units that each do, coarsest boundary first."""
    if level == len(_BOUNDARIES):
        return _code_point_units(text, fits)
    parts = [part for part in _BOUNDARIES[level].split(text) if part]
    if len(parts) == 1:
        return _units(text, fits, level + 1)
    units: list[str] = []
    for part in parts:
        units.extend([part] if fits(part) else _units(part, fits, level + 1))
    return units


def _code_point_units(text: str, fits: Callable[[str], bool]) -> list[str]:
    """Cut a boundary-free text into the longest fitting runs of code points.

    A CR LF pair is kept whole: a cut that would fall between its halves moves
    before the pair, or past it when the pair opens the run.
    """
    units: list[str] = []
    start = 0
    while start < len(text):
        length = _longest_fitting(
            min(len(text) - start, MAX_TOKENIZATION_CHARACTERS),
            lambda n, s=start: fits(text[s : s + n]),
        )
        end = start + length
        if text[end - 1 : end + 1] == "\r\n":
            end += 1 if length == 1 else -1
        units.append(text[start:end])
        start = end
    return units


def _pack(units: Sequence[str], fits: Callable[[str], bool]) -> list[str]:
    """Join consecutive units into the longest fitting pieces."""
    pieces: list[str] = []
    offsets = list(accumulate(map(len, units), initial=0))
    start = 0
    while start < len(units):
        # Do not build an enormous joined candidate just to reject it. Prefix
        # lengths bound the join before allocation; one exceptional indivisible
        # CR LF pair still makes progress under even the smallest budget.
        stop = bisect_right(offsets, offsets[start] + MAX_TOKENIZATION_CHARACTERS) - 1
        available = max(1, stop - start)
        count = _longest_fitting(available, lambda n, s=start: fits("".join(units[s : s + n])))
        pieces.append("".join(units[start : start + count]))
        start += count
    return pieces


def _longest_fitting(available: int, fits_first: Callable[[int], bool]) -> int:
    """The largest ``n`` in ``1..available`` for which ``fits_first(n)`` holds.

    Searched by doubling and then bisecting, so the cost is logarithmic in the
    answer and no candidate is more than twice the length of the one returned.
    Returns 1 when nothing fits, which is the least progress a division can make.
    """
    if available <= 1 or not fits_first(1):
        return 1
    low = 1
    high = 2
    while high <= available and fits_first(high):
        low = high
        high *= 2
    high = min(high, available + 1)
    while high - low > 1:
        middle = (low + high) // 2
        if fits_first(middle):
            low = middle
        else:
            high = middle
    return low


def group_sections(chunks: Iterable[Chunk]) -> list[list[Chunk]]:
    """Group passages in document order into their sections.

    A section's passages are consecutive, so a change of section key ends a
    group. The heading path is not consulted: two sections can render the same
    one.
    """
    groups: list[list[Chunk]] = []
    for chunk in chunks:
        if groups and groups[-1][-1].section_key == chunk.section_key:
            groups[-1].append(chunk)
        else:
            groups.append([chunk])
    return groups


def section_text(passages: Iterable[Chunk]) -> str:
    """One section's text, from its passages."""
    return "".join(passage.content for passage in passages)


def join_passages(chunks: Iterable[Chunk], separator: str = SECTION_SEPARATOR) -> str:
    """Text reconstructed from passages in document order.

    Each section's passages are concatenated and sections are joined with
    ``separator``, so the result is the same whether or not any section was
    divided.
    """
    return separator.join(section_text(group) for group in group_sections(chunks))
