"""PDF source adapter.

Extracts text from PDFs that carry a real text layer via `pdfplumber`.
Reads the document outline and `/Info` dictionary via `pypdf` (its API
for those is more direct than pdfplumber's).

PDFs with no usable text layer (image-only "scanned" PDFs) are
detected via the scanned-text threshold and run through an inline
`ocrmypdf` OCR pre-pass; the OCR'd output is then re-extracted on the
same code path as a native-text PDF. The OCR dependency lives in the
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
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pdfplumber
import pypdf
from pdfminer.pdftypes import int_value, stream_value
from pypdf.generic import ArrayObject

from sage.adapters.interfaces import HEADING_PATH_SEPARATOR
from sage.source_adapters._ocr import get_ocr_executor, ocr_tempdir_off_tmp
from sage.source_adapters.base import (
    HeadingNode,
    ProjectionResult,
    SourceAdapter,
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


@dataclass
class _Extraction:
    """What reading a PDF's first pages gives."""

    page_texts: list[str]
    # Outline entries as (level, title, page index).
    outline: list[tuple[int, str, int]]
    info_title: str | None
    page_count: int
    # Pages, from 1, that hold content no text was read from.
    unread_pages: list[int]
    # Other kinds of content that no text was read from.
    unread_kinds: set[str]


def _flatten_outline(
    outline: list, reader: pypdf.PdfReader, max_depth: int
) -> list[tuple[int, str, int]]:
    """Flatten pypdf's nested outline into ordered (level, text, page_index) tuples.

    pypdf exposes the outline as a nested list: a Destination object is an
    entry, and a list immediately following an entry contains its children.
    Entries deeper than max_depth are dropped (their underlying page text
    remains accessible via the nearest ancestor's page range, by
    construction). So are entries with no title: a path built from one would be
    the empty path, which addresses text under no heading, or would carry an
    empty segment. Their pages fall to the entry before them, or to the pages
    before the first entry, and their children attach to the nearest titled entry
    above them at a lower level.
    """
    entries: list[tuple[int, str, int]] = []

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
            entries.append((level, title, int(page_idx)))

    _walk(outline, 1)
    return entries


def _outline_preamble(
    entries: list[tuple[int, str, int]],
    page_texts: list[str],
    pages_extracted: int,
) -> str:
    """The text of the pages before any outline entry begins.

    No entry's page range reaches a page before the earliest start page, so
    these pages belong to no heading. Empty when an entry starts on the first
    page, or when no entry starts within the extracted pages.
    """
    starts = [sp for (_lvl, _text, sp) in entries if sp < pages_extracted]
    if not starts:
        return ""
    return "\n\n".join(
        page_texts[p].strip()
        for p in range(0, min(starts))
        if p < len(page_texts) and page_texts[p].strip()
    )


def _build_outline_headings(
    entries: list[tuple[int, str, int]],
    page_texts: list[str],
    pages_extracted: int,
) -> list[HeadingNode]:
    """Construct HeadingNodes from outline entries with page-range content.

    Each entry's content spans from its start_page to the start_page of
    the next entry in document order (or pages_extracted, whichever
    comes first). Entries whose start_page is beyond pages_extracted are
    dropped.
    """
    in_range = [(lvl, text, sp) for (lvl, text, sp) in entries if sp < pages_extracted]
    headings: list[HeadingNode] = []
    ancestor_stack: list[tuple[int, str]] = []

    for i, (level, text, start_page) in enumerate(in_range):
        while ancestor_stack and ancestor_stack[-1][0] >= level:
            ancestor_stack.pop()
        path_parts = [a[1] for a in ancestor_stack] + [text]
        path = HEADING_PATH_SEPARATOR.join(path_parts)

        if i + 1 < len(in_range):
            end_page = min(in_range[i + 1][2], pages_extracted)
        else:
            end_page = pages_extracted

        content = "\n\n".join(
            page_texts[p].strip()
            for p in range(start_page, end_page)
            if 0 <= p < len(page_texts) and page_texts[p].strip()
        )
        headings.append(HeadingNode(level=level, text=text, path=path, content=content))
        ancestor_stack.append((level, text))

    return headings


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


def _page_ranges(pages: list[int], limit: int = 460) -> str:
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
        if len(text) + len(item) + 2 > limit:
            left = sum(b - a + 1 for a, b in ranges[position:])
            return f"{text} and {left} more"
        text = f"{text}, {item}" if text else item
    return text


def _resolve_title(
    info_title: str | None,
    outline_entries: list[tuple[int, str, int]],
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
        return outline_entries[0][1]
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


def _extract_from_path(path: Path, max_pages: int) -> _Extraction:
    """Run the pypdf + pdfplumber extraction pipeline against a PDF on disk.

    Shared by the native-text path and the post-OCR re-extraction path.
    """
    with _suppress_pdf_noise():
        try:
            reader = pypdf.PdfReader(str(path), strict=False)
        except Exception as e:
            # An OSError is this process failing to reach the file, not the file.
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

        read = _Extraction([], outline_entries, info_title, actual_page_count, [], set())
        if _has_form_values(reader):
            read.unread_kinds.add("form_values_not_extracted")
        if _has_annotation_text(reader, pages_extracted):
            read.unread_kinds.add("annotations_not_extracted")

        if pages_extracted > 0:
            try:
                with pdfplumber.open(str(path)) as pdf:
                    for i in range(pages_extracted):
                        text = ""
                        try:
                            page = pdf.pages[i]
                            try:
                                # PostgreSQL text and JSONB cannot represent U+0000.
                                # Normalize before deriving headings or discovery
                                # evidence, on both the native and post-OCR paths.
                                text = _decode_safe_cid(page.extract_text() or "")
                                text = text.replace("\x00", "")
                                unread = not text.strip() and _holds_unread_content(page)
                            finally:
                                # The page caches its whole layout, which would
                                # otherwise stay in memory until the file closes.
                                page.close()
                        except Exception:
                            unread = not text.strip()
                        read.page_texts.append(text)
                        if unread:
                            read.unread_pages.append(i + 1)
            except Exception as e:
                error = ValueError if isinstance(e, OSError) else SourceReadError
                raise error(f"Failed to extract text from PDF {path}: {e}") from e

    return read


def _ocr_to_tempfile(source_path: Path, page_limit: int) -> Path:
    """OCR the first ``page_limit`` pages of ``source_path`` to a new tempfile.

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
            pages=f"1-{page_limit}",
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


def _ocr_and_extract(source_path: Path, page_limit: int) -> _Extraction:
    """OCR ``source_path`` and re-extract from the OCR output, in one call.

    Runs the whole blocking scanned-branch sequence -- OCR to a tempfile, then
    the pypdf/pdfplumber re-extraction from that tempfile -- so ``project`` can
    dispatch it to the OCR executor as a single unit, with the tempfile's
    lifecycle contained here (unlinked whether extraction succeeds or raises).
    """
    ocr_path = _ocr_to_tempfile(source_path, page_limit)
    try:
        try:
            return _extract_from_path(ocr_path, page_limit)
        except Exception as exc:
            # ``_extract_from_path`` is shared with the native-text path and names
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
    # 0.9.0: pages, form values and annotations that gave no text are reported.
    VERSION = "0.9.0"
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

        read = _extract_from_path(source_path, max_pages)
        page_count, pages_extracted = read.page_count, len(read.page_texts)
        unread_pages = read.unread_pages
        # What the file holds beside its pages' text, read before OCR rewrites it.
        limitations = sorted(read.unread_kinds)

        def text_of(extraction: _Extraction) -> str:
            return "\n\n".join(p.strip() for p in extraction.page_texts if p.strip())

        adapter_tags: list[str] = []
        full_text = text_of(read)
        if pages_extracted > 0 and not full_text:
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

        title = _resolve_title(read.info_title, read.outline, read.page_texts, source_path)
        headings: list[HeadingNode] = []
        preamble = ""
        if full_text and read.outline:
            headings = _build_outline_headings(read.outline, read.page_texts, pages_extracted)
            preamble = _outline_preamble(read.outline, read.page_texts, pages_extracted)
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
        }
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
