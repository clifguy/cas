"""PDF source adapter.

Extracts text from PDFs that carry a real text layer via `pdfplumber`.
Reads the document outline and `/Info` dictionary via `pypdf` (its API
for those is more direct than pdfplumber's).

Recognition runs on unread pages with content in a mixed PDF, or on
all pages within the limit if none gave text. The original text layer
and outline take precedence when merging the readings. The OCR dependency lives in the
optional `[ocr]` extra (`pip install -e ".[ocr]"`) and requires the
`tesseract` and `ghostscript` system binaries.

A page that holds content no text was read from is named in the projection's
limitations, as are form values and annotations, which are not read. Left out
without a report: a blank page, rules and backgrounds, a picture on a page that
has text, links, and signature fields.

Computes SHA-256 of raw PDF bytes for content_hash (the source PDF is
the document's identity, not the OCR derivative).
"""

import asyncio
import contextlib
import hashlib
import io
import logging
import re
import sys
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pdfplumber
import pypdf
from pdfminer.pdftypes import int_value, stream_value
from pypdf.generic import ArrayObject

from sage.adapters.interfaces import HEADING_PATH_SEPARATOR
from sage.models.coverage import TEXT_RECOGNITION_FAILED
from sage.source_adapters._ocr import get_ocr_executor, ocr_tempdir_off_tmp
from sage.source_adapters.base import (
    HeadingNode,
    ProjectionResult,
    SourceAdapter,
    SourceBytes,
    SourceReadError,
    positive_int,
    redact_temp_base,
    respell_created_path,
)

_DEFAULT_MAX_PAGES = 1000
_OUTLINE_MAX_DEPTH = 10
_TITLE_MAX_LINE_CHARS = 120

# OCR resource bounds for the cloud container (2 vCPU / 4 GiB shared with the
# resident embedder). ocrmypdf fans tesseract/ghostscript out across `jobs`
# child processes; pinning it to one keeps peak memory within the budget on the
# single replica, and the per-page tesseract timeout caps the worst case so a
# pathological page cannot stall the pipeline unbounded.
_OCR_JOBS = 1
_OCR_TESSERACT_TIMEOUT_SECONDS = 180.0

_CID_PATTERN = re.compile(r"\(cid:(\d+)\)")


def _mostly_undecoded(text: str) -> bool:
    """Measure placeholder characters before printable codes become stray letters.

    In sampled PDFs the unreadable pages were 88–100% codes. Readable
    pages reached 74%. Preserve the all-printable Helvetica fallback.
    """
    if "(cid:" not in text:
        return False
    covered = 0
    undecoded = False
    for match in _CID_PATTERN.finditer(text):
        covered += match.end() - match.start()
        if not 32 <= int(match[1]) <= 126:
            undecoded = True
    return undecoded and covered * 5 >= len(text) * 4


def _decode_safe_cid(text: str) -> str:
    """Decode ``(cid:N)`` sequences to ``chr(N)`` for printable ASCII (32-126).

    pdfminer.six emits CID glyph indices for Type 1 fonts (Helvetica)
    without a ``/ToUnicode`` CMap when ``ocrmypdf`` has been imported in
    the same process (a global side-effect on pdfminer's font-resolution
    path). For the Helvetica WinAnsiEncoding subset, CID == ASCII
    code, so we can recover Unicode for printable codes. Non-printable
    and >127 CIDs survive intact rather than guess at the right codepoint.
    """

    def _replace(match: re.Match[str]) -> str:
        n = int(match.group(1))
        if 32 <= n <= 126:
            return chr(n)
        return match.group(0)

    return _CID_PATTERN.sub(_replace, text)


# Held for the whole suppression: it swaps process-wide state (``sys.stderr``
# and two loggers' levels), and projections run on worker threads, so two
# overlapping suppressions would each restore what the other installed.
_NOISE_LOCK = threading.Lock()


@contextlib.contextmanager
def _suppress_pdf_noise() -> Iterator[None]:
    """Suppress stderr + pdfminer/pypdf logger noise during PDF parsing.

    Real-world PDFs frequently emit "Ignoring wrong pointing object N M
    (offset 0)" warnings from pypdf and CropBox/MediaBox warnings from
    pdfminer that are non-actionable for content extraction. We scope
    suppression to the parsing call so other tooling remains verbose.
    """
    with _NOISE_LOCK:
        yield from _suppressed_pdf_noise()


def _suppressed_pdf_noise() -> Iterator[None]:
    pdfminer_logger = logging.getLogger("pdfminer")
    pypdf_logger = logging.getLogger("pypdf")
    original_pdfminer_level = pdfminer_logger.level
    original_pypdf_level = pypdf_logger.level
    pdfminer_logger.setLevel(logging.ERROR)
    pypdf_logger.setLevel(logging.ERROR)

    saved_stderr = sys.stderr
    sys.stderr = io.StringIO()
    try:
        yield
    finally:
        sys.stderr = saved_stderr
        pdfminer_logger.setLevel(original_pdfminer_level)
        pypdf_logger.setLevel(original_pypdf_level)


@dataclass(frozen=True)
class _OutlineEntry:
    """One titled bookmark: where its destination points, as far as it says.

    ``edges`` holds the destination's coordinates in the page's own space, by
    side, for those it gives.
    """

    level: int
    title: str
    page: int
    edges: dict[str, float]


@dataclass
class _Extraction:
    """What reading a PDF's first pages gives."""

    page_texts: list[str]
    outline: list[_OutlineEntry]
    info_title: str | None
    page_count: int
    # Pages, from 1, that hold content no text was read from.
    unread_pages: list[int]
    # Other kinds of content that no text was read from.
    unread_kinds: set[str]
    # The line of its page each outline entry starts at, by index in ``outline``;
    # absent for an entry whose destination names no place in the text.
    lines: dict[int, int] = field(default_factory=dict)
    discarded_codes: bool = False


def _flatten_outline(outline: list, reader: pypdf.PdfReader, max_depth: int) -> list[_OutlineEntry]:
    """Flatten pypdf's nested outline into its titled entries, in outline order.

    pypdf exposes the outline as a nested list: a Destination object is an
    entry, and a list immediately following an entry contains its children.
    Entries deeper than max_depth are dropped (their underlying page text
    remains accessible via the entry before them, by construction). So are
    entries with no title: a path built from one would be
    the empty path, which addresses text under no heading, or would carry an
    empty segment. Their text falls to the entry before them, or to the text
    before the first entry, and their children attach to the nearest titled entry
    above them at a lower level.
    """
    entries: list[_OutlineEntry] = []

    def _walk(items: list, level: int) -> None:
        for item in items:
            if isinstance(item, list):
                _walk(item, level + 1)
                continue
            if level > max_depth:
                continue
            title = str(getattr(item, "title", None) or "").replace("\x00", "").strip()
            if not title:
                continue
            try:
                page_idx = reader.get_destination_page_number(item)
            except Exception:
                page_idx = None
            if page_idx is None:
                continue
            edges = {}
            for side in ("left", "top", "right", "bottom"):
                try:
                    edges[side] = float(getattr(item, side))
                except AttributeError, TypeError, ValueError:
                    continue
            entries.append(_OutlineEntry(level, title, int(page_idx), edges))

    _walk(outline, 1)
    return entries


def _distance_from_top(page: pdfplumber.page.Page, edges: dict[str, float]) -> float | None:
    """How far down the page, as shown, a destination lies; None if it does not say.

    A destination is given in the page's own space, which a rotated page is
    turned from: the side that ends up on top is another one. The corners are
    taken in the order the file gives them, as the places of the text are.
    """
    x0, y0, x1, y1 = page.page_obj.mediabox
    side, origin, sign = {
        0: ("top", y0, 1),
        90: ("left", x1, -1),
        180: ("bottom" if "bottom" in edges else "top", y1, -1),
        270: ("right" if "right" in edges else "left", x0, 1),
    }[page.rotation]
    if side not in edges:
        return None
    return page.mediabox[1] + page.height - sign * (edges[side] - origin)


def _entry_lines(
    page: pdfplumber.page.Page, text: str, entries: list[tuple[int, _OutlineEntry]]
) -> dict[int, int]:
    """The line of ``text`` each of a page's outline entries starts at, by its index.

    A destination usually lies at the top of its heading and sometimes on the
    heading's baseline, so a line belongs to the entry unless all but a sliver of
    it is above the destination. One below every line names no place: no heading
    is there, and some producers write the page's corner for every entry.
    """
    found = page.extract_text_lines(strip=False, return_chars=False)
    written = [index for index, line in enumerate(text.split("\n")) if line.strip()]
    starts: dict[int, int] = {}
    if len(found) != len(written):
        return starts
    for index, entry in entries:
        distance = _distance_from_top(page, entry.edges)
        if distance is None:
            continue
        for number, line in zip(written, found, strict=True):
            if line["bottom"] - distance > 0.1 * (line["bottom"] - line["top"]):
                starts[index] = number
                break
    return starts


def _outline_sections(read: _Extraction) -> tuple[str, list[HeadingNode]]:
    """The text before the first outline entry, and a heading for each entry.

    The entries' starts divide the text, in the order they stand in it, so each
    part of it belongs to one entry whatever the order of the outline. Of
    several entries that start at one place the last has the text. An entry whose
    destination names a page but no place on it starts at the top of the page,
    unless an entry before it is on that page: then it has no text of its own,
    and leaves that entry its text. Entries past the extracted pages are dropped;
    if that is all of them, the whole text stands before the first entry.
    """
    pages = [text.split("\n") for text in read.page_texts]
    entries = [(i, e) for i, e in enumerate(read.outline) if 0 <= e.page < len(pages)]
    starts: list[tuple[int, int, int]] = []
    pages_begun: set[int] = set()
    for index, entry in entries:
        if index in read.lines:
            starts.append((entry.page, read.lines[index], index))
        elif entry.page not in pages_begun:
            starts.append((entry.page, 0, index))
        pages_begun.add(entry.page)
    starts.sort()

    def text(begin: tuple[int, int], end: tuple[int, int]) -> str:
        parts = []
        for number in range(begin[0], min(end[0] + 1, len(pages))):
            lines = pages[number]
            last = end[1] if number == end[0] else len(lines)
            first = begin[1] if number == begin[0] else 0
            parts.append("\n".join(lines[first:last]).strip())
        return "\n\n".join(part for part in parts if part)

    finish = (len(pages), 0)
    bounds = [*(start[:2] for start in starts), finish]
    content = {
        index: text(begin, end)
        for (_, _, index), begin, end in zip(starts, bounds, bounds[1:], strict=False)
    }
    headings: list[HeadingNode] = []
    ancestors: list[_OutlineEntry] = []
    for index, entry in entries:
        while ancestors and ancestors[-1].level >= entry.level:
            ancestors.pop()
        ancestors.append(entry)
        path = HEADING_PATH_SEPARATOR.join(a.title for a in ancestors)
        headings.append(HeadingNode(entry.level, entry.title, path, content.get(index, "")))
    return text((0, 0), bounds[0]), headings


def _holds_unread_content(page: pdfplumber.page.Page) -> bool:
    """Whether a page that gave no text holds something that may be text.

    An image may be a scan, and curves may be lettering drawn as outlines. Lines
    and rectangles are rules, borders and backgrounds. A content stream that
    decodes to nothing is damaged: a blank page has none, or an empty one.
    """
    if page.images or page.curves or any(not c["text"].isspace() for c in page.chars):
        return True
    return any(
        stream.get_data() == b"" and int_value(stream.attrs.get("Length", 0)) > 0
        for stream in map(stream_value, page.page_obj.contents)
    )


def _has_form_values(reader: pypdf.PdfReader) -> bool:
    """Whether a form field holds a value. A page's text does not include them."""
    try:
        fields = reader.get_fields() or {}
        values = [f.value for f in fields.values() if f.get("/FT") != "/Sig"]
    except Exception:
        return True
    return any(v not in (None, []) and str(v).strip() not in ("", "/Off") for v in values)


# Annotations that carry no text of their own.
_TEXTLESS_ANNOTATIONS = {"/Link", "/Widget", "/Popup"}


def _has_annotation_text(reader: pypdf.PdfReader, pages: int) -> bool:
    """Whether a note or typed annotation on the first ``pages`` pages holds text."""
    for number in range(pages):
        try:
            annotations = list(reader.pages[number].get("/Annots", ArrayObject()).get_object())
        except Exception:  # noqa: S112 -- a damaged list hides no other page's
            continue
        for annotation in annotations:
            try:
                fields = annotation.get_object()
                if fields.get("/Subtype") not in _TEXTLESS_ANNOTATIONS:
                    if str(fields.get("/Contents") or "").strip():
                        return True
            except Exception:  # noqa: S112 -- a damaged annotation hides no other
                continue
    return False


def _page_ranges(pages: list[int], limit: int | None = 460) -> str:
    """Page numbers as compact ranges, cut off, and saying so, past ``limit``."""
    ranges: list[tuple[int, int]] = []
    for page in pages:
        if ranges and ranges[-1][1] == page - 1:
            ranges[-1] = (ranges[-1][0], page)
        else:
            ranges.append((page, page))
    text = ""
    for position, (first, last) in enumerate(ranges):
        item = str(first) if first == last else f"{first}-{last}"
        if limit is not None and len(text) + len(item) + 2 > limit:
            left = sum(b - a + 1 for a, b in ranges[position:])
            return f"{text} and {left} more"
        text = f"{text}, {item}" if text else item
    return text


def _resolve_title(
    info_title: str | None,
    outline_entries: list[_OutlineEntry],
    page_texts: list[str],
    source_path: Path,
) -> str:
    """Resolve title via 4-step priority chain.

    Priority: /Info /Title -> first outline entry -> first body line
    <=120 chars -> filename stem.
    """
    if info_title:
        return info_title
    if outline_entries:
        return outline_entries[0].title
    for page_text in page_texts:
        if not page_text:
            continue
        for line in page_text.split("\n"):
            stripped = line.strip()
            if stripped and len(stripped) <= _TITLE_MAX_LINE_CHARS:
                return stripped
    return source_path.stem


def _extract_info_title(reader: pypdf.PdfReader) -> str | None:
    """Read /Info /Title if present and non-empty."""
    try:
        info = reader.metadata
        if info is None:
            return None
        title = info.get("/Title")
        if title is None:
            return None
        title_str = str(title).replace("\x00", "").strip()
        return title_str or None
    except Exception:
        return None


def _extract_from_bytes(raw: bytes, path: Path, max_pages: int) -> _Extraction:
    """Run the pypdf + pdfplumber extraction pipeline against a PDF read from ``path``.

    The libraries open the bytes, not the file: reading it themselves, they
    report a failure of the disk as damage, or as a page without text.

    Shared by the native-text path and the post-OCR re-extraction path.
    """
    with _suppress_pdf_noise():
        try:
            reader = pypdf.PdfReader(SourceBytes(raw, path), strict=False)
        except Exception as e:
            # An OSError is this process failing, over a file of the library's own,
            # say. The source's bytes are already in memory.
            error = ValueError if isinstance(e, OSError) else SourceReadError
            raise error(f"Failed to open PDF {path}: {e}") from e

        if reader.is_encrypted:
            raise SourceReadError(f"PDF is encrypted and cannot be projected: {path}")

        try:
            actual_page_count = len(reader.pages)
        except Exception as e:
            error = ValueError if isinstance(e, OSError) else SourceReadError
            raise error(f"Failed to read pages from PDF {path}: {e}") from e

        info_title = _extract_info_title(reader)

        try:
            raw_outline = reader.outline
        except Exception:
            raw_outline = []
        outline_entries = _flatten_outline(raw_outline or [], reader, _OUTLINE_MAX_DEPTH)

        pages_extracted = min(actual_page_count, max_pages)

        on_page: dict[int, list[tuple[int, _OutlineEntry]]] = {}
        for index, entry in enumerate(outline_entries):
            on_page.setdefault(entry.page, []).append((index, entry))
        read = _Extraction([], outline_entries, info_title, actual_page_count, [], set())
        if _has_form_values(reader):
            read.unread_kinds.add("form_values_not_extracted")
        if _has_annotation_text(reader, pages_extracted):
            read.unread_kinds.add("annotations_not_extracted")

        if pages_extracted > 0:
            try:
                with pdfplumber.open(SourceBytes(raw, path)) as pdf:
                    for i in range(pages_extracted):
                        text = ""
                        unread = True
                        try:
                            page = pdf.pages[i]
                            try:
                                # PostgreSQL text and JSONB cannot represent U+0000.
                                # Normalize before deriving headings or discovery
                                # evidence, on both the native and post-OCR paths.
                                drawn = page.extract_text() or ""
                                if _mostly_undecoded(drawn):
                                    read.discarded_codes = True
                                else:
                                    text = _decode_safe_cid(drawn).replace("\x00", "")
                                    unread = not text.strip() and _holds_unread_content(page)
                                # Last, so that a failure here costs no text.
                                if i in on_page:
                                    read.lines |= _entry_lines(page, drawn, on_page[i])
                            finally:
                                # The page caches its whole layout, which would
                                # otherwise stay in memory until the file closes.
                                page.close()
                        except Exception:  # noqa: S110 -- what was read and decided stands
                            pass
                        read.page_texts.append(text)
                        if unread:
                            read.unread_pages.append(i + 1)
            except Exception as e:
                error = ValueError if isinstance(e, OSError) else SourceReadError
                raise error(f"Failed to extract text from PDF {path}: {e}") from e

    return read


def _ocr_to_tempfile(source_path: Path, page_limit: int, pages: str | None = None) -> Path:
    """OCR selected pages to a tempfile, defaulting to the first ``page_limit``.

    Returns the tempfile path; pages past the limit are copied without OCR.
    The tool refuses a tagged PDF, and one whose text layer holds only blanks,
    unless OCR is forced. The caller has found no text on these pages, so
    forcing loses none, but it replaces each page with a new image that can be
    many times larger. So OCR is forced only in a second call, after a refusal.
    It also refuses a signed PDF unless told that its output may invalidate the
    signature. That affects the tempfile alone; the source is never written.

    Lazy-imports ``ocrmypdf``. ImportError surfaces as a ValueError that
    names the [ocr] extra and the required Homebrew binaries. Any
    ocrmypdf runtime error unlinks the tempfile and re-raises as
    ValueError. The caller is responsible for unlinking the returned
    tempfile on success.

    The output tempfile and the intermediate raster are routed off ``/tmp``
    via ``ocr_tempdir_off_tmp`` so OCR succeeds when ``$TMPDIR`` resolves
    under ``/tmp`` (leptonica cannot read a ``/tmp``-rooted image on macOS).
    """
    try:
        import ocrmypdf
    except ImportError as e:
        raise ValueError(
            f"Scanned PDF detected at {source_path}; OCR requires the [ocr] extra "
            f'(pip install -e ".[ocr]") and the tesseract + ghostscript system '
            f"binaries (brew install tesseract ghostscript)."
        ) from e

    with ocr_tempdir_off_tmp():
        out = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        out.close()
        recognise = partial(
            ocrmypdf.ocr,
            str(source_path),
            out.name,
            language="eng",
            progress_bar=False,
            quiet=True,
            jobs=_OCR_JOBS,
            tesseract_timeout=_OCR_TESSERACT_TIMEOUT_SECONDS,
            pages=pages or f"1-{page_limit}",
            invalidate_digital_signatures=True,
        )
        try:
            try:
                recognise()
            except (
                ocrmypdf.exceptions.TaggedPDFError,
                ocrmypdf.exceptions.PriorOcrFoundError,
            ):
                recognise(force_ocr=True)
        except Exception as e:
            Path(out.name).unlink(missing_ok=True)
            # The prefix names the caller's file by construction, but the tool's
            # own text routinely names the output file it was handed -- a scratch
            # path this function created and has just unlinked. The tool also
            # builds its own intermediates under the base directory the enclosing
            # context manager selected, and the raster failures that motivated
            # that routing name one. Those the adapter did not create, only
            # located, so they are redacted rather than respelled -- they
            # correspond to no file the caller sent.
            detail = respell_created_path(str(e), out.name, source_path)
            detail = redact_temp_base(detail, tempfile.gettempdir(), source_path)
            raise ValueError(f"OCR failed for {source_path}: {detail}") from e
    return Path(out.name)


def _ocr_and_extract(source_path: Path, page_limit: int, pages: str | None = None) -> _Extraction:
    """OCR ``source_path`` and re-extract from the OCR output, in one call.

    Runs the whole blocking scanned-branch sequence -- OCR to a tempfile, then
    the pypdf/pdfplumber re-extraction from that tempfile -- so ``project`` can
    dispatch it to the OCR executor as a single unit, with the tempfile's
    lifecycle contained here (unlinked whether extraction succeeds or raises).
    """
    if pages is None:
        ocr_path = _ocr_to_tempfile(source_path, page_limit)
    else:
        ocr_path = _ocr_to_tempfile(source_path, page_limit, pages)
    try:
        try:
            return _extract_from_bytes(ocr_path.read_bytes(), ocr_path, page_limit)
        except Exception as exc:
            # ``_extract_from_bytes`` is shared with the native-text path and names
            # whichever file it was handed, which on this branch is always the OCR
            # tempfile -- in the message prefix, not merely in a nested library
            # text. This function is the only one that knows both paths, so the
            # respelling belongs here rather than in the extractor or at the seam.
            respelled = respell_created_path(str(exc), ocr_path, source_path)
            if respelled == str(exc):
                raise
            try:
                translated: Exception | None = type(exc)(respelled)
            except Exception:
                translated = None
            if translated is None:
                # A type that cannot be rebuilt from a single message re-raises
                # unchanged, which is no worse than not respelling it. Caught into
                # a sentinel rather than re-raised from inside its own handler, so
                # this bare raise runs with the original failure active and keeps
                # its ``__cause__`` -- the library error the operator log reads.
                raise
            raise translated from exc
    finally:
        ocr_path.unlink(missing_ok=True)


def _merge_recognized_pages(read: _Extraction, recognized: _Extraction) -> None:
    """Only borrow line positions when both outlines identify the same entries."""
    recovered = {
        n
        for n in read.unread_pages
        if n <= len(recognized.page_texts) and recognized.page_texts[n - 1].strip()
    }
    for n in recovered:
        read.page_texts[n - 1] = recognized.page_texts[n - 1]
    read.unread_pages = [n for n in read.unread_pages if n not in recovered]
    same_outline = len(read.outline) == len(recognized.outline) and all(
        (a.title, a.level, a.page) == (b.title, b.level, b.page)
        for a, b in zip(read.outline, recognized.outline, strict=True)
    )
    for i, entry in enumerate(read.outline):
        if entry.page + 1 in recovered:
            read.lines.pop(i, None)
            if same_outline and i in recognized.lines:
                read.lines[i] = recognized.lines[i]


class PdfAdapter(SourceAdapter):
    # 0.2.0: chunks indexed with heading-context (heading_path embedded with
    # content, plus FTS index on heading_path).
    # 0.3.0: chunker emits one chunk per heading regardless of body content
    # (Word-Find equivalence for empty-content parents).
    # 0.4.0: scanned PDFs run through inline ocrmypdf pre-pass; tag set
    # changes (pdf:scanned removed; pdf:ocr_applied / pdf:ocr_no_text added).
    # 0.5.0: post-extraction CID safe-decode for printable-ASCII glyphs
    # (mitigates a pdfminer.six side-effect after the ocrmypdf import).
    # 0.6.0: pages before the first outline entry are reported as the
    # projection's preamble rather than dropped.
    # 0.7.0: outline entries with no title are not headings; their pages
    # fall to the entry before them.
    # 0.8.0: strip NUL from extracted text, outline and info titles before
    # deriving persisted projections and discovery evidence.
    # 0.9.0: pages, form values and annotations that gave no text are reported; an
    # outline entry's text runs from its own position to the next one's.
    # 0.10.0: recognize unread pages alongside native text.
    # 0.11.0: recognize pages dominated by undecoded glyph codes.
    VERSION = "0.11.0"
    EXTENSIONS = [".pdf"]

    def check_config(self, config: dict | None) -> None:
        super().check_config(config)
        positive_int(config, "max_pages", _DEFAULT_MAX_PAGES)

    def effective_config(self, config: dict | None) -> dict:
        """Include internal defaults through the same resolvers projection uses."""
        return {
            **super().effective_config(config),
            "max_pages": positive_int(config, "max_pages", _DEFAULT_MAX_PAGES),
        }

    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        max_pages = positive_int(config, "max_pages", _DEFAULT_MAX_PAGES)

        raw_bytes = source_path.read_bytes()
        content_hash = hashlib.sha256(raw_bytes).hexdigest()
        source_mtime = datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc)

        read = _extract_from_bytes(raw_bytes, source_path, max_pages)
        page_count, pages_extracted = read.page_count, len(read.page_texts)
        unread_pages = read.unread_pages
        # What the file holds beside its pages' text, read before OCR rewrites it.
        limitations = sorted(read.unread_kinds)

        def text_of(extraction: _Extraction) -> str:
            return "\n\n".join(p.strip() for p in extraction.page_texts if p.strip())

        adapter_tags: list[str] = []
        recognized_beside_text = False
        full_text = text_of(read)
        # Keep the native reading when discarding codes, even if every page
        # lost its text. A failed retry must still name those pages.
        if pages_extracted > 0 and not full_text and not read.discarded_codes:
            # OCR is blocking; dispatch it (and the post-OCR re-extraction) to
            # the dedicated OCR thread so a large scan never stalls the event
            # loop -- and with it the container liveness probe -- mid-ingest.
            read = await asyncio.get_running_loop().run_in_executor(
                get_ocr_executor(), _ocr_and_extract, source_path, pages_extracted
            )
            full_text = text_of(read)
            adapter_tags.append("pdf:ocr_applied" if full_text else "pdf:ocr_no_text")
            # OCR can turn a blank page into an image of one, so the source says
            # which pages held content.
            recovered = {n for n, p in enumerate(read.page_texts, start=1) if p.strip()}
            unread_pages = [n for n in unread_pages if n not in recovered]

        elif unread_pages:
            pages = _page_ranges(unread_pages, limit=None).replace(", ", ",") if full_text else None
            try:
                recognized = await asyncio.get_running_loop().run_in_executor(
                    get_ocr_executor(), _ocr_and_extract, source_path, pages_extracted, pages
                )
            except Exception as exc:
                limitations.append(TEXT_RECOGNITION_FAILED)
                logging.getLogger(__name__).warning(
                    "ocrmypdf could not read pages of %s: %s", source_path, exc
                )
            else:
                _merge_recognized_pages(read, recognized)
                recovered_text = len(read.unread_pages) < len(unread_pages)
                recognized_beside_text = bool(full_text) and recovered_text
                adapter_tags.append("pdf:ocr_applied" if recovered_text else "pdf:ocr_no_text")
                unread_pages = read.unread_pages
                full_text = text_of(read)

        title = _resolve_title(read.info_title, read.outline, read.page_texts, source_path)
        headings: list[HeadingNode] = []
        preamble = ""
        if full_text and read.outline:
            preamble, headings = _outline_sections(read)
            adapter_tags.append("pdf:has_outline")
        elif full_text:
            headings = [HeadingNode(level=1, text=title, path=title, content=full_text)]

        if pages_extracted < page_count:
            adapter_tags.append("pdf:truncated")
            limitations.append("max_pages")
        if unread_pages:
            limitations.append(f"pages_without_text: {_page_ranges(unread_pages)}")

        metadata: dict = {
            "source_modified_at": source_mtime.isoformat(),
            "page_count": page_count,
            "pages_extracted": pages_extracted,
            "has_outline": bool(read.outline),
            # Text a reading older than 0.10.0 does not hold; a full scan's always did.
            "recognized_beside_text": recognized_beside_text,
        }
        if read.discarded_codes:
            metadata["discarded_glyph_codes"] = True
        if adapter_tags:
            metadata["adapter_tags"] = adapter_tags
            metadata["adapter_tag_prefixes"] = ["pdf:"]

        return ProjectionResult(
            text=full_text,
            headings=headings,
            content_hash=content_hash,
            adapter_version=self.VERSION,
            title=title,
            metadata=metadata,
            preamble=preamble,
            projection_complete=not limitations,
            projection_limitations=tuple(limitations),
        )
