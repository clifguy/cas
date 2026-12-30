"""PPTX source adapter: extracts structured text from PowerPoint decks.

A deck has no intrinsic heading hierarchy the way a word-processing
document does, so the adapter synthesizes one: each slide becomes a
top-level heading carrying its slide number and title, with the slide's
body flattened beneath it and speaker notes nested one level below that.
Because the ingestion chunker splits on heading hierarchy, per-slide
headings yield per-slide chunk granularity, which matches how a deck is
actually cited ("slide 12 says...").

The slide number in the heading text is load-bearing rather than
decorative. ``HeadingNode.path`` is the address callers pass to
``read_section``, and slide titles repeat freely within a deck ("Agenda",
"Questions"), so a title-only path would collide. Numbering also stays
contiguous across slides that recover no text at all, so a caller can
always address slide N by its position in the deck.

Reading order is positional, not shape-tree order. A slide's shape tree
reflects z-order and authoring history: a text box added late sorts last
even when it sits at the top of the slide. Shapes are therefore sorted
top-to-bottom and then left-to-right, with a tolerance band so shapes on
one visual row read left-to-right rather than by sub-millimetre drift.
Shapes whose geometry resolves to nothing (a placeholder inheriting a
position the layout never sets) sort last; because the sort is stable,
those retain shape-tree order, so the algorithm degrades to shape-tree
order exactly where position is unknowable instead of scrambling.

Scope excludes rendering slides to images and offers no visual-fidelity
guarantee. This adapter recovers text and structure; a deck whose meaning
lives entirely in an unlabeled diagram projects thin, which is the
expected outcome rather than a defect. Content that is not read is named in
the projection's limitations, except pictures, which are not reported.

Computes SHA-256 of raw source bytes for content_hash.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml import parse_xml

from sage.adapters.interfaces import HEADING_PATH_SEPARATOR
from sage.source_adapters.base import (
    HeadingNode,
    ProjectionResult,
    SourceAdapter,
    SourceBytes,
    SourceReadError,
    check_zip_package,
    paragraph_starts,
    positive_int,
    respell_created_path,
)

if TYPE_CHECKING:
    from pptx.oxml.shapes.autoshape import CT_Shape
    from pptx.shapes.autoshape import Shape

# OPC main-part content types for the presentation and template flavors.
_PPTX_MAIN_TYPE = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
)
_POTX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"

# A password-protected OOXML file is an OLE2 compound document wrapping the
# encrypted package, not a ZIP, so it is identifiable by magic bytes alone.
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"

# PowerPoint populates a picture's `descr` with the source image's filename
# when the author never wrote alt text. That is a storage artifact, not a
# description, and projecting it would inject noise into every deck and mask
# genuinely text-free slides from the pptx:no_text signal.
_IMAGE_FILENAME_RE = re.compile(
    r"^[\w\-. ()]+\.(png|jpe?g|gif|bmp|tiff?|emf|wmf|svg|webp)$", re.IGNORECASE
)

# Vertical tolerance for treating two shapes as sharing a visual row: 0.25in
# in English Metric Units (914400 EMU per inch).
_ROW_TOLERANCE_EMU = 228600

_DEFAULT_MAX_SLIDES = 500

# Upper bound on a body line promoted to a slide heading when the slide carries
# no title placeholder. A heading is an address callers pass to read_section, so
# a run-on line of body prose is unusable as one; past this length the slide
# keeps its bare "Slide N" heading and the line stays in the body.
_MAX_INFERRED_TITLE_CHARS = 120

_ADAPTER_TAG_PREFIXES = ["pptx:"]


_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

# Content of a graphic frame that no text is read from, by a part of its type.
_UNREAD_GRAPHICS = (
    ("/chart", "chart_data_not_extracted"),
    ("/diagram", "diagrams_not_extracted"),
    ("/ole", "embedded_objects_not_extracted"),
)


def _local(element) -> str:
    return etree.QName(element.tag).localname if isinstance(element.tag, str) else ""


def _unwrap_alternates(tree) -> None:
    """Replace each compatibility wrapper around a shape by the branch that is read.

    PowerPoint wraps a shape that needs a newer reader, an equation's text box
    for one, together with an older copy. The library passes over the wrapper
    and so over the shape. The first branch is the shape as authored; the older
    copy is usually a picture. Exactly one of them is kept, in memory only.
    """
    for wrapper in list(tree.iter(f"{_MC}AlternateContent")):
        parent = wrapper.getparent()
        if _local(parent) not in ("spTree", "grpSp"):
            continue
        branches = wrapper.findall(f"{_MC}Choice") or wrapper.findall(f"{_MC}Fallback")
        for shape in list(branches[0]) if branches else ():
            wrapper.addprevious(shape)
        parent.remove(wrapper)


def _chart_title(root) -> str:
    """The title drawn on a chart, in the older or the newer chart format."""
    for title in root.iterfind("{*}chart/{*}title"):
        text = title.find("{*}tx")
        if text is None:
            continue
        lines = [
            "".join(t.text or "" for t in paragraph.iter("{*}t")) for paragraph in text.iter("{*}p")
        ]
        # A title taken from a cell is stored as the value last read from it.
        lines = lines or [v.text or "" for v in text.iter("{*}v")]
        return " ".join(line.strip() for line in lines if line.strip())
    return ""


def _render_graphic(shape) -> list[str]:
    """What a graphic frame other than a table says: a chart's title."""
    for chart in shape._element.iter("{*}chart"):
        relation = chart.get(_R_ID)
        if relation is None:
            continue
        try:
            part = shape.part.related_part(relation)
            root = getattr(part, "_element", None)
            title = _chart_title(root if root is not None else parse_xml(part.blob))
        except KeyError, ValueError, etree.XMLSyntaxError:
            title = ""
        return [title] if title else []
    return []


def _unread(tree) -> set[str]:
    """The kinds of content under a slide's or its notes' shape tree left unread."""
    kinds: set[str] = set()
    for element in tree.iter():
        tag = _local(element)
        if tag == "oMath":
            kinds.add("equations_not_extracted")
        elif tag == "graphicData":
            uri = element.get("uri", "")
            kinds.update(kind for part, kind in _UNREAD_GRAPHICS if part in uri)
    return kinds


def _shape_position(shape) -> tuple[int, int] | None:
    """Return a shape's (top, left) in EMU, or None when unresolvable.

    Placeholders inherit geometry from their layout, which python-pptx
    resolves transparently; a shape carrying no explicit geometry and no
    inheritable source reports None.
    """
    try:
        top, left = shape.top, shape.left
    except AttributeError, ValueError:
        return None
    if top is None:
        return None
    return (top, left if left is not None else 0)


def _reading_order_key(shape) -> tuple[int, int, int]:
    """Sort key placing shapes in visual reading order.

    Unresolvable positions sort into a trailing group; the caller's stable
    sort preserves shape-tree order within it.
    """
    position = _shape_position(shape)
    if position is None:
        return (1, 0, 0)
    top, left = position
    return (0, top // _ROW_TOLERANCE_EMU, left)


def _ordered_shapes(shapes) -> list:
    """Return shapes in visual reading order (stable within equal keys)."""
    return sorted(shapes, key=_reading_order_key)


def _alt_text(shape) -> str | None:
    """Return a shape's authored alt text, or None.

    python-pptx exposes no public accessor for the descriptive text on a
    shape's non-visual properties, so this reads the underlying element.
    Values that are merely the embedded image's filename are rejected.
    """
    try:
        descr = shape._element._nvXxPr.cNvPr.get("descr")
    except AttributeError:
        return None
    if not descr:
        return None
    descr = descr.strip()
    if not descr or _IMAGE_FILENAME_RE.match(descr):
        return None
    return descr


class _Table(str):
    """A rendered table, which is one paragraph however many lines it has."""


def _starts(blocks: list[str]) -> tuple[int, ...]:
    """Where paragraphs start in ``blocks`` joined by line ends."""
    return paragraph_starts(
        paragraph
        for block in blocks
        for paragraph in ([block] if isinstance(block, _Table) else block.split("\n"))
    )


def _render_table(table) -> list[str]:
    """Render a table as Markdown rows, treating the first row as the header."""
    lines: list[str] = []
    for row_index, row in enumerate(table.rows):
        cells = [cell.text.replace("\n", " ").replace("|", r"\|").strip() for cell in row.cells]
        lines.append("| " + " | ".join(cells) + " |")
        if row_index == 0:
            lines.append("| " + " | ".join("---" for _ in cells) + " |")
    return [_Table("\n".join(lines))] if lines else []


def _render_shape(shape) -> list[str]:
    """Flatten one shape to text lines, recursing into grouped shapes."""
    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
        lines: list[str] = []
        for member in _ordered_shapes(shape.shapes):
            lines.extend(_render_shape(member))
        return lines

    if shape.has_table:
        return _render_table(shape.table)

    if shape.has_text_frame:
        text = shape.text_frame.text.strip()
        if text:
            return [text]

    lines = _render_graphic(shape)
    alt = _alt_text(shape)
    return [*lines, alt] if alt and alt not in lines else lines


def _title_shape(slide) -> Shape | None:
    """Return the slide's title placeholder, or None when it has none."""
    try:
        return slide.shapes.title
    except AttributeError, ValueError:
        return None


def _title_element(slide) -> CT_Shape | None:
    """Return the underlying XML element of the slide's title placeholder.

    python-pptx constructs a fresh proxy object on every shape access, so a
    title placeholder can only be recognized during shape iteration by the
    element it wraps, never by object identity.
    """
    shape = _title_shape(slide)
    return None if shape is None else shape._element


def _slide_title(slide) -> str:
    """Return the slide's title text, or an empty string when it has none."""
    shape = _title_shape(slide)
    if shape is None or not shape.has_text_frame:
        return ""
    return shape.text_frame.text.strip()


def _infer_title_from_body(body_lines: list[str]) -> str | None:
    """Return a heading-worthy title from a slide's leading body line, or None.

    Only consulted when the slide has no title placeholder. Many decks carry
    no placeholders at all -- programmatically generated ones, and exports from
    other presentation tools, lay every slide out as plain shapes -- so the
    visual title is an ordinary text box. Because body lines are already in
    visual reading order, the leading line is the topmost text on the slide,
    which is where a title sits.

    Rejects two shapes that are text but not titles: a rendered table row, and
    a line too long to work as a ``read_section`` address.
    """
    if not body_lines:
        return None
    candidate = body_lines[0].strip()
    if not candidate or candidate.startswith("|"):
        return None
    if len(candidate) > _MAX_INFERRED_TITLE_CHARS:
        return None
    return candidate


def _slide_notes(slide) -> str:
    """Return the slide's speaker-notes text, or an empty string."""
    if not slide.has_notes_slide:
        return ""
    frame = slide.notes_slide.notes_text_frame
    if frame is None:
        return ""
    return frame.text.strip()


def _open_presentation(source_path: Path, raw_bytes: bytes) -> Presentation:
    """Load a .pptx or .potx into a python-pptx Presentation.

    python-pptx rejects a template at load time because the main part's OPC
    content type is the template flavor rather than the presentation
    flavor. Templates are opened by copying the package into a temporary
    file with that one entry rewritten; every other part is untouched, so
    the rest of the adapter is unaffected.
    """
    package = SourceBytes(raw_bytes, source_path)
    check_zip_package(package)
    try:
        with zipfile.ZipFile(package) as archive:
            content_types = archive.read("[Content_Types].xml")
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        # An OSError is this process failing, over a file of the library's own,
        # say. The source's bytes are already in memory.
        error = ValueError if isinstance(exc, OSError) else SourceReadError
        raise error(f"Failed to read presentation package {source_path}: {exc}") from exc

    if _POTX_MAIN_TYPE.encode("utf-8") not in content_types:
        try:
            return Presentation(package)
        except Exception as exc:
            error = ValueError if isinstance(exc, OSError) else SourceReadError
            raise error(f"Failed to open presentation {source_path}: {exc}") from exc

    tmp_dir = Path(tempfile.mkdtemp(prefix="sage_potx_"))
    try:
        shadow = tmp_dir / "shadow.pptx"
        try:
            with zipfile.ZipFile(package) as z_in:
                with zipfile.ZipFile(shadow, "w", zipfile.ZIP_DEFLATED) as z_out:
                    for item in z_in.namelist():
                        data = z_in.read(item)
                        if item == "[Content_Types].xml":
                            data = data.replace(
                                _POTX_MAIN_TYPE.encode("utf-8"), _PPTX_MAIN_TYPE.encode("utf-8")
                            )
                        z_out.writestr(item, data)
        except (zipfile.BadZipFile, KeyError, OSError) as exc:
            # Covers the shadow write as well as the source read, so the failure
            # can name either file. Unwrapped, a write-side OSError would escape
            # naming only the scratch copy.
            detail = respell_created_path(str(exc), shadow, source_path)
            error = ValueError if isinstance(exc, OSError) else SourceReadError
            raise error(f"Failed to read presentation package {source_path}: {detail}") from exc
        try:
            return Presentation(SourceBytes(shadow.read_bytes(), shadow))
        except Exception as exc:
            # Names the caller's own file in the library's text as well as in the
            # prefix. The library names whichever file it was given, which on this
            # branch is always the shadow. Gating on the package's content type
            # rather than the filename suffix narrows which failures arrive here,
            # but it does not close the one that names a path: a package whose main
            # part carries a third flavor, with the template type on an unrelated
            # part, enters this branch and still fails the library's content-type
            # check against the shadow.
            detail = respell_created_path(str(exc), shadow, source_path)
            error = ValueError if isinstance(exc, OSError) else SourceReadError
            raise error(f"Failed to open presentation template {source_path}: {detail}") from exc
    finally:
        # python-pptx has read the package into memory by the time
        # Presentation() returns, so the temp dir is safe to remove.
        shutil.rmtree(tmp_dir, ignore_errors=True)


class PptxAdapter(SourceAdapter):
    # 0.2.0: slides with no title placeholder infer their heading from the
    # topmost body line, so decks laid out without placeholders stay citable.
    # 0.3.0: a shape stored in a compatibility wrapper is read once, chart titles
    # are read, and content that is not read is reported.
    VERSION = "0.3.0"
    EXTENSIONS = [".pptx", ".potx"]

    def check_config(self, config: dict | None) -> None:
        super().check_config(config)
        positive_int(config, "max_slides", _DEFAULT_MAX_SLIDES)

    def effective_config(self, config: dict | None) -> dict:
        """Include internal defaults through the same resolvers projection uses."""
        return {
            **super().effective_config(config),
            "max_slides": positive_int(config, "max_slides", _DEFAULT_MAX_SLIDES),
        }

    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        max_slides = positive_int(config, "max_slides", _DEFAULT_MAX_SLIDES)

        try:
            raw_bytes = source_path.read_bytes()
        except OSError as exc:
            raise ValueError(f"Failed to read presentation {source_path}: {exc}") from exc
        content_hash = hashlib.sha256(raw_bytes).hexdigest()

        if raw_bytes.startswith(_OLE2_MAGIC):
            raise SourceReadError(
                f"Presentation is password-protected or otherwise encrypted "
                f"and cannot be projected: {source_path}"
            )
        if not raw_bytes.startswith(_ZIP_MAGIC):
            raise SourceReadError(
                f"Presentation is not a readable OPC package (bad or truncated file): {source_path}"
            )

        presentation = _open_presentation(source_path, raw_bytes)

        slides = list(presentation.slides)
        slide_count = len(slides)
        slides_to_project = slides[:max_slides] if max_slides else slides

        headings: list[HeadingNode] = []
        text_parts: list[str] = []
        notes_count = 0
        has_text_free_slide = False
        first_slide_title = ""
        limitations: set[str] = set()

        for index, slide in enumerate(slides_to_project, start=1):
            trees = [slide.shapes._spTree]
            if slide.has_notes_slide:
                trees.append(slide.notes_slide.shapes._spTree)
            for tree in trees:
                _unwrap_alternates(tree)
                limitations |= _unread(tree)
            if any(r.reltype.endswith("/comments") for r in slide.part.rels.values()):
                limitations.add("comments_not_extracted")

            title = _slide_title(slide)
            if index == 1:
                # The document title stays on the placeholder-or-filename chain;
                # a heading inferred below is a per-slide address, not evidence
                # of what the deck as a whole is called.
                first_slide_title = title

            # Compared by underlying element, not by proxy identity: python-pptx
            # builds a fresh wrapper object on every shape access, so the title
            # fetched here is never the same Python object as the one yielded
            # during iteration even though both wrap the same shape.
            title_element = _title_element(slide)
            body_lines: list[str] = []
            for shape in _ordered_shapes(slide.shapes):
                if title_element is not None and shape._element is title_element:
                    continue
                body_lines.extend(_render_shape(shape))

            if not title:
                inferred = _infer_title_from_body(body_lines)
                if inferred is not None:
                    # Consumed by the heading, so drop it from the body rather
                    # than emitting it twice in the slide's chunk.
                    title = inferred
                    body_lines = body_lines[1:]

            heading_text = f"Slide {index}: {title}" if title else f"Slide {index}"
            body = "\n".join(body_lines)

            if not body:
                has_text_free_slide = True

            headings.append(
                HeadingNode(
                    level=1,
                    text=heading_text,
                    path=heading_text,
                    content=body,
                    paragraph_starts=_starts(body_lines),
                )
            )
            text_parts.append(f"# {heading_text}")
            if body:
                text_parts.append(body)

            notes = _slide_notes(slide)
            if notes:
                notes_count += 1
                headings.append(
                    HeadingNode(
                        level=2,
                        text="Notes",
                        path=f"{heading_text}{HEADING_PATH_SEPARATOR}Notes",
                        content=notes,
                        paragraph_starts=_starts([notes]),
                    )
                )
                text_parts.append("## Notes")
                text_parts.append(notes)

        adapter_tags: list[str] = []
        if notes_count:
            adapter_tags.append("pptx:has_notes")
        if has_text_free_slide:
            adapter_tags.append("pptx:no_text")
        if len(slides_to_project) < slide_count:
            adapter_tags.append("pptx:truncated")
            limitations.add("max_slides")

        source_mtime = datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc)

        return ProjectionResult(
            text="\n\n".join(text_parts),
            headings=headings,
            content_hash=content_hash,
            adapter_version=self.VERSION,
            title=first_slide_title or source_path.stem,
            metadata={
                "source_modified_at": source_mtime.isoformat(),
                "slide_count": slide_count,
                "slides_projected": len(slides_to_project),
                "notes_count": notes_count,
                "adapter_tags": adapter_tags,
                # Declared unconditionally, including when no tags were
                # emitted: the re-ingest merge strips tags matching these
                # prefixes before applying fresh ones, so a run that emits
                # nothing is exactly the run that must clear a stale tag.
                "adapter_tag_prefixes": list(_ADAPTER_TAG_PREFIXES),
            },
            projection_complete=not limitations,
            projection_limitations=tuple(sorted(limitations)),
        )
