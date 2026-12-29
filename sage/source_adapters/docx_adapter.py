"""Docx source adapter: parses Word document styles, numbering, and tables.

Extracts heading hierarchy from paragraph styles, computes heading number
prefixes from Word numbering definitions, renders tables as pipe-delimited
text, and resolves cross-reference fields via cached display values.

Handles both Word documents (.docx) and Word templates (.dotx). The two
formats share WordprocessingML body structure; they differ only in the
main part's OPC content type. python-docx rejects .dotx at load time, so
the adapter rewrites the content-type entry in a temp copy before loading.

For .dotx files the adapter additionally surfaces a structured style
inventory in metadata["template_style_inventory"] and emits namespaced
tags via metadata["adapter_tags"] so agentic queries can discover
templates by defined style and by auto-numbering.

Text is read from paragraphs, tables, text boxes, footnotes and endnotes,
whatever wraps them. Left out by rule, and not reported: tracked deletions and
the origin of a move; placeholder prompts; generated tables of contents and
lists of captions; pictures; the numbers and bullets of lists; and, in
headers and footers, watermarks, page numbers, computed fields and phrases the
document's text already has. Other content that is not read is named in the
projection's limitations.

A symbol is stored as a font and a character code. It is read as the character
that font shows for the code, for Symbol, for the common marks of Wingdings, and
for other fonts where the code is a Unicode one. A code that could be a letter's
is read as the letter only in a font known to show it. Any other symbol is
reported.

Computes SHA-256 of raw file bytes for content_hash.
"""

import hashlib
import re
import shutil
import sys
import tempfile
import unicodedata
import zipfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from docx.oxml.ns import qn
from lxml import etree

from sage.adapters.interfaces import HEADING_PATH_SEPARATOR
from sage.source_adapters.base import (
    AdapterConfigError,
    HeadingNode,
    ProjectionResult,
    SourceAdapter,
    SourceBytes,
    SourceReadError,
    check_zip_package,
    extract_adr_id_from_filename,
    paragraph_starts,
    respell_created_path,
)

# OPC content types for the main document part.
_DOCX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
_DOTX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"
)

# Tag namespace prefixes owned by this adapter (for force-reingest stripping
# in the ingestion service). All begin with "template:" so non-template
# .docx files never produce tags in these namespaces.
_ADAPTER_TAG_PREFIXES = ["template:"]

# Word namespace
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# Default Word heading styles mapped to heading levels
_DEFAULT_STYLE_MAP: dict[str, int] = {f"Heading {i}": i for i in range(1, 10)}


def _int_val(parent, tag: str, default: int | None = None) -> int | None:
    """The integer in the ``w:val`` of ``parent``'s child ``tag``, else ``default``."""
    child = parent.find(qn(tag)) if parent is not None else None
    try:
        return int(child.get(qn("w:val"))) if child is not None else default
    except TypeError, ValueError:
        return default


class _NumberingEngine:
    """Computes the number Word shows before a paragraph in a numbered list.

    A paragraph names a list instance (``w:num``) and a level, directly or
    through its style; the instance names the definition (``w:abstractNum``)
    whose counters it advances. Instances of one definition share its counters,
    so a list whose paragraphs name different instances continues, unless an
    instance overrides a level's start. A composite number follows the level's
    text template: "%1.%2" reads "1.2".
    """

    def __init__(self, numbering_part, style_elements: dict[str, object]) -> None:
        self._abstracts: dict[int, object] = {}
        self._nums: dict[int, object] = {}
        self._styles = style_elements
        # abstractNumId -> {ilvl -> current value}
        self._counters: dict[int, dict[int, int]] = {}
        # (numId, ilvl) pairs whose start override has been applied
        self._started: set[tuple[int, int]] = set()
        # numId -> (abstractNumId, levels)
        self._resolved: dict[int, tuple[int, dict[int, dict]] | None] = {}
        if numbering_part is None:
            return
        numbering = numbering_part.numbering_definitions._numbering
        for tag, key, target in (
            ("w:abstractNum", "w:abstractNumId", self._abstracts),
            ("w:num", "w:numId", self._nums),
        ):
            for element in numbering.findall(qn(tag)):
                try:
                    target[int(element.get(qn(key)))] = element
                except TypeError, ValueError:
                    continue

    def number(self, p_elem) -> str:
        """Advance the paragraph's list, if it is in one, and return its number."""
        reference = self._reference(p_elem)
        return self._next(*reference) if reference is not None else ""

    def _reference(self, p_elem) -> tuple[int, int] | None:
        """The (numId, ilvl) that applies to a paragraph; its own settings win."""
        p_pr = p_elem.find(qn("w:pPr"))
        if p_pr is None:
            return None
        num_pr = p_pr.find(qn("w:numPr"))
        num_id, ilvl = _int_val(num_pr, "w:numId"), _int_val(num_pr, "w:ilvl")
        chain = self._style_settings(p_pr)
        if num_id is None:
            named = (_int_val(settings, "w:numId") for _, settings in chain)
            num_id = next((value for value in named if value is not None), None)
        if not num_id:
            return None
        return num_id, self._style_level(num_id, chain) if ilvl is None else ilvl

    def _style_settings(self, p_pr) -> list[tuple[str, object]]:
        """The paragraph's style and those it is based on, nearest first.

        Each with its list settings, or None where it states none.
        """
        chain: dict[str, object] = {}
        p_style = p_pr.find(qn("w:pStyle"))
        style_id = p_style.get(qn("w:val")) if p_style is not None else None
        while style_id in self._styles and style_id not in chain:
            style = self._styles[style_id]
            chain[style_id] = style.find(f"{qn('w:pPr')}/{qn('w:numPr')}")
            based_on = style.find(qn("w:basedOn"))
            style_id = based_on.get(qn("w:val")) if based_on is not None else None
        return list(chain.items())

    def _style_level(self, num_id: int, chain: list[tuple[str, object]]) -> int:
        """The level the styles give, from the nearest that settles it.

        The definition can tie a level to a style, which then has that level;
        otherwise it is the level the style states. With neither, the first.
        """
        resolved = self._resolve(num_id)
        tied = {level["style"]: ilvl for ilvl, level in resolved[1].items()} if resolved else {}
        for style_id, settings in chain:
            ilvl = tied.get(style_id, _int_val(settings, "w:ilvl"))
            if ilvl is not None:
                return ilvl
        return 0

    def _resolve(
        self, num_id: int, seen: tuple[int, ...] = ()
    ) -> tuple[int, dict[int, dict]] | None:
        """The definition a list instance counts on, and its levels as overridden."""
        if num_id in self._resolved:
            return self._resolved[num_id]
        num = self._nums.get(num_id)
        abstract_id = _int_val(num, "w:abstractNumId")
        abstract = self._abstracts.get(abstract_id)
        if abstract is None or num_id in seen:
            return None
        link = abstract.find(qn("w:numStyleLink"))
        if link is not None:
            style = self._styles.get(link.get(qn("w:val")))
            linked = _int_val(
                style.find(f"{qn('w:pPr')}/{qn('w:numPr')}") if style is not None else None,
                "w:numId",
            )
            resolved = self._resolve(linked, (*seen, num_id)) if linked else None
            if resolved is None:
                return None
            abstract_id, levels = resolved[0], {k: dict(v) for k, v in resolved[1].items()}
        else:
            levels = {}
            for element in abstract.findall(qn("w:lvl")):
                self._read_level(element, levels)
        for override in num.findall(qn("w:lvlOverride")):
            for element in override.findall(qn("w:lvl")):
                self._read_level(element, levels)
            start = _int_val(override, "w:startOverride")
            try:
                ilvl = int(override.get(qn("w:ilvl")))
            except TypeError, ValueError:
                continue
            if start is not None and ilvl in levels:
                levels[ilvl] = {**levels[ilvl], "start": start, "restarts": True}
        self._resolved[num_id] = (abstract_id, levels)
        return self._resolved[num_id]

    @staticmethod
    def _read_level(element, levels: dict[int, dict]) -> None:
        def value(tag: str, default: str) -> str:
            child = element.find(qn(tag))
            return child.get(qn("w:val"), default) if child is not None else default

        try:
            ilvl = int(element.get(qn("w:ilvl")))
        except TypeError, ValueError:
            return
        legal = element.find(qn("w:isLgl"))
        levels[ilvl] = {
            "start": _int_val(element, "w:start", 0),
            "format": value("w:numFmt", "decimal"),
            "text": value("w:lvlText", ""),
            "after": _int_val(element, "w:lvlRestart"),
            "style": value("w:pStyle", ""),
            "decimal": legal is not None and _is_on(legal),
            "restarts": False,
        }

    def _next(self, num_id: int, ilvl: int) -> str:
        resolved = self._resolve(num_id)
        if resolved is None or ilvl not in resolved[1]:
            return ""
        abstract_id, levels = resolved
        level = levels[ilvl]
        counters = self._counters.setdefault(abstract_id, {})
        restarting = level["restarts"] and (num_id, ilvl) not in self._started
        self._started.add((num_id, ilvl))
        if restarting or ilvl not in counters:
            counters[ilvl] = level["start"]
        else:
            counters[ilvl] += 1
        for deeper, definition in levels.items():
            # A level restarts after any level above it, unless it names the one
            # it restarts after; zero names none.
            after = definition["after"]
            if deeper > ilvl and (after is None or ilvl < after):
                counters.pop(deeper, None)

        if level["format"] == "bullet":
            return ""
        result = level["text"]
        for ref in range(ilvl + 1):
            placeholder = f"%{ref + 1}"
            if placeholder in result:
                definition = levels.get(ref, {})
                shown = _format_number(
                    counters.get(ref, definition.get("start", 1)),
                    "decimal" if level["decimal"] else definition.get("format", "decimal"),
                )
                result = result.replace(placeholder, shown)
        return result.strip()


def _format_style_name_with_numbering(entry: dict) -> str:
    """Render a style inventory entry for the synthesized template text.

    Appends " (auto-numbered)" when the entry carries active numbering
    so the projected text preserves this discriminating fact for both
    retrieval (BM25/vector will match on "auto-numbered") and human
    review of the text blob.
    """
    name = entry["name"]
    if entry.get("has_numbering"):
        return f"{name} (auto-numbered)"
    return name


def _format_number(value: int, num_fmt: str) -> str:
    """Format a counter value according to Word's numFmt."""
    if num_fmt == "none":
        return ""
    if num_fmt == "decimal":
        return str(value)
    elif num_fmt == "decimalZero":
        return f"{value:02d}"
    elif num_fmt == "upperRoman":
        return _to_roman(value)
    elif num_fmt == "lowerRoman":
        return _to_roman(value).lower()
    elif num_fmt == "upperLetter":
        return _to_letter(value).upper()
    elif num_fmt == "lowerLetter":
        return _to_letter(value)
    else:
        return str(value)


def _to_roman(n: int) -> str:
    """Convert integer to Roman numeral string."""
    vals = [
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    ]
    result = ""
    for val, numeral in vals:
        while n >= val:
            result += numeral
            n -= val
    return result


def _to_letter(n: int) -> str:
    """Convert integer to lowercase letter (1=a, 2=b, ..., 26=z, 27=aa)."""
    result = ""
    while n > 0:
        n -= 1
        result = chr(ord("a") + (n % 26)) + result
        n //= 26
    return result


# Common English stop words for title key-term extraction.
_STOP_WORDS = frozenset(
    "a an the and or but in on of to for with by from at is are was were "
    "be been being have has had do does did will would shall should may might "
    "can could this that these those it its he she they we you i my our his "
    "her their your not no nor so if as than too very also about above after "
    "before between into through during each all any both few more most other "
    "some such only same then there here when where how what which who whom "
    "why".split()
)

_MAX_KEY_TERMS = 6


def _extract_key_terms(text: str) -> str:
    """Extract key terms from text by filtering stop words.

    Returns up to _MAX_KEY_TERMS content words joined by spaces.
    Used as a last-resort title when no Title style or filename is available.
    """
    import re

    words = re.findall(r"[A-Za-z0-9]+(?:'[a-z]+)?", text)
    terms = [w for w in words if w.lower() not in _STOP_WORDS and len(w) > 1]
    return " ".join(terms[:_MAX_KEY_TERMS]) if terms else "Untitled"


# Elements that wrap runs without changing what the reader sees: their runs
# read as if they stood in the paragraph directly. A tracked insertion and a
# move's destination are read as accepted. A tracked deletion, a move's origin
# and a content control's properties are absent from this set, so their text is
# not read. A content control's runs sit in its w:sdtContent child.
_TRANSPARENT_RUN_WRAPPERS = frozenset(
    {
        "hyperlink",
        "ins",
        "moveTo",
        "sdt",
        "sdtContent",
        "smartTag",
        "customXml",
        "fldSimple",
        "dir",
        "bdo",
    }
)


# The wrappers a paragraph, table, row or cell can stand in. Tracked insertions
# are read as accepted, as they are within a paragraph.
_TRANSPARENT_BLOCK_WRAPPERS = frozenset({"sdt", "sdtContent", "customXml", "ins", "moveTo"})


# Run children that stand for text, read as python-docx's run text reads
# them: a line break or carriage return as a newline, a tab as a tab. A page or
# column break has no text equivalent.
_RUN_CHARACTER_ELEMENTS = {"tab": "\t", "ptab": "\t", "cr": "\n", "noBreakHyphen": "-"}
# The characters the Symbol font shows for the codes from 0x20 and from 0xA0, as
# Adobe's Symbol encoding gives them. "\0" marks a code with no character.
_SYMBOL_FONT = {
    first + offset: character
    for first, characters in (
        (0x20, " !\u2200#\u2203%&\u220b()\u2217+,\u2212./0123456789:;<=>?"),
        (
            0x40,
            "\u2245\u0391\u0392\u03a7\u0394\u0395\u03a6\u0393\u0397\u0399\u03d1\u039a\u039b\u039c\u039d\u039f"
            "\u03a0\u0398\u03a1\u03a3\u03a4\u03a5\u03c2\u03a9\u039e\u03a8\u0396[\u2234]\u22a5_",
        ),
        (
            0x60,
            "\0\u03b1\u03b2\u03c7\u03b4\u03b5\u03c6\u03b3\u03b7\u03b9\u03d5\u03ba\u03bb\u03bc\u03bd\u03bf"
            "\u03c0\u03b8\u03c1\u03c3\u03c4\u03c5\u03d6\u03c9\u03be\u03c8\u03b6{|}\u223c",
        ),
        (
            0xA0,
            "\u20ac\u03d2\u2032\u2264\u2044\u221e\u0192\u2663\u2666\u2665\u2660\u2194\u2190\u2191\u2192\u2193"
            "\u00b0\u00b1\u2033\u2265\u00d7\u221d\u2202\u2022\u00f7\u2260\u2261\u2248\u2026\u23d0\u23af\u21b5",
        ),
        (
            0xC0,
            "\u2135\u2111\u211c\u2118\u2297\u2295\u2205\u2229\u222a\u2283\u2287\u2284\u2282\u2286\u2208\u2209"
            "\u2220\u2207\u00ae\u00a9\u2122\u220f\u221a\u22c5\u00ac\u2227\u2228\u21d4\u21d0\u21d1\u21d2\u21d3",
        ),
        (
            0xE0,
            "\u25ca\u27e8\u00ae\u00a9\u2122\u2211\u239b\u239c\u239d\u23a1\u23a2\u23a3\u23a7\u23a8\u23a9\u23aa"
            "\0\u27e9\u222b\u2320\u23ae\u2321\u239e\u239f\u23a0\u23a4\u23a5\u23a6\u23ab\u23ac\u23ad",
        ),
    )
    for offset, character in enumerate(characters)
    if character != "\0"
}
# The marks of Wingdings that forms, lists and flow descriptions use.
_WINGDINGS_FONT = {
    0x20: " ",
    0x6C: "\u25cf",
    0x6E: "\u25a0",
    0x6F: "\u25a1",
    0xA7: "\u25aa",
    0xA8: "\u25fb",
    0xDF: "\u2190",
    0xE0: "\u2192",
    0xE1: "\u2191",
    0xE2: "\u2193",
    0xFB: "\u2717",
    0xFC: "\u2713",
    0xFD: "\u2612",
    0xFE: "\u2611",
}
_PICTURE_FONT_CHARACTERS = {"symbol": _SYMBOL_FONT, "wingdings": _WINGDINGS_FONT}
# Other fonts that show pictures for the codes of letters.
_PICTURE_FONTS = re.compile(r"wingdings|webdings|(itc )?zapf ?dingbats|mt extra|marlett", re.I)
# Fonts known to show a letter for the code of a letter. A symbol is seldom taken
# from one of these, so in any other font such a code is not read as a letter.
_TEXT_FONTS = frozenset(
    {
        "aptos",
        "arial",
        "arial unicode ms",
        "calibri",
        "cambria",
        "cambria math",
        "consolas",
        "courier new",
        "garamond",
        "georgia",
        "helvetica",
        "segoe ui",
        "segoe ui symbol",
        "tahoma",
        "times",
        "times new roman",
        "verdana",
    }
)


def _symbol_character(symbol) -> str | None:
    """The character a ``w:sym`` element shows, or ``None`` if it is not known.

    Word stores the code of a picture font either as it is or moved to the
    private use area, at 0xF000.
    """
    font = symbol.get(qn("w:font"), "").strip().lower()
    code = symbol.get(qn("w:char"), "")
    if not re.fullmatch(r"[0-9A-Fa-f]{1,6}", code):
        return None
    value = int(code, 16)
    if font in _PICTURE_FONT_CHARACTERS:
        shown = value - 0xF000 if 0xF000 <= value <= 0xF0FF else value
        return _PICTURE_FONT_CHARACTERS[font].get(shown)
    if value > sys.maxunicode or _PICTURE_FONTS.match(font):
        return None
    if value < 0x100 and font not in _TEXT_FONTS:
        return None
    character = chr(value)
    # Controls, surrogates, private use and unassigned codes name no character.
    return None if unicodedata.category(character).startswith("C") else character


_FALSE_ON_OFF_VALUES = frozenset({"0", "false", "off"})
# Word names its table-of-contents paragraph styles "toc 1" to "toc 9", and
# the style of a list of captions (figures, tables) "table of figures". Each
# entry repeats a heading or caption the document carries, joined to its page
# number.
_CONTENTS_LIST_STYLE = re.compile(r"toc [1-9]|table of figures", re.IGNORECASE)


def _single_line(text: str) -> str:
    """Read a paragraph's tabs and line breaks as single spaces.

    Used where one line is expected: a heading, the title, a table cell. A
    run of tabs and line breaks, with the spaces beside it, reads as one
    space; one at either end of the text reads as nothing. Other spacing is
    left as the document has it. The work is linear in the text's length.
    """
    if "\t" not in text and "\n" not in text:
        return text
    pieces = text.replace("\t", "\n").split("\n")
    last = len(pieces) - 1
    lines = []
    for index, piece in enumerate(pieces):
        if index > 0:
            piece = piece.lstrip(" ")
        if index < last:
            piece = piece.rstrip(" ")
        if piece:
            lines.append(piece)
    return " ".join(lines)


def _extract_paragraph_text(p_elem, found: _Found) -> str:
    """Extract visible text from a paragraph element.

    Collects the w:t text of the paragraph's runs, including runs nested in
    the elements that wrap runs without hiding them: hyperlinks, tracked
    insertions and move destinations, content controls, smart tags, custom
    XML, simple fields and bidirectional overrides, at any depth. Within the
    paragraph the text reads as if its tracked insertions, deletions and moves
    were accepted: a tracked deletion or a move's origin contributes nothing.
    Revisions beyond the paragraph's runs, such as a deleted paragraph mark or
    table row, are not applied here.

    A content control showing its placeholder prompt contributes nothing:
    the prompt is not text the document holds.

    Within a run, w:t text counts, and so do the elements that stand for
    characters: tabs, line breaks and carriage returns, non-breaking hyphens,
    and symbols whose character is known. Everything else is skipped. That
    excludes w:instrText, so a field's instruction is excluded while its cached
    display value (in w:t runs between the separate and end markers) is
    included; it also excludes drawings, whose text boxes are not paragraph
    text. ``found`` receives those text boxes, and the notes the paragraph cites.
    """
    parts: list[str] = []
    _collect_run_text(p_elem, parts, found)
    return "".join(parts)


def _section_text(paragraphs: list[str]) -> tuple[str, tuple[int, ...]]:
    """A section's text, and where its paragraphs start; a table counts as one."""
    joined = "\n".join(paragraphs)
    text = joined.lstrip()
    return text.rstrip(), paragraph_starts(paragraphs, len(text) - len(joined))


def _fill(heading: HeadingNode, paragraphs: list[str]) -> None:
    heading.content, heading.paragraph_starts = _section_text(paragraphs)


def _local(element) -> str:
    return etree.QName(element.tag).localname if isinstance(element.tag, str) else ""


def _collect_run_text(container, parts: list[str], found: _Found) -> None:
    """Append the text of runs in ``container``, entering run wrappers.

    A run contributes its w:t text and the characters its tab, break,
    carriage-return, non-breaking-hyphen and symbol elements stand for. A content
    control showing its placeholder is passed over. ``found`` also receives what
    the runs anchor outside the line: the text boxes and notes, in order.
    """
    for child in container:
        tag = _local(child)
        if tag == "r":
            for run_child in child:
                rc_tag = _local(run_child)
                if rc_tag == "t":
                    if run_child.text:
                        parts.append(run_child.text)
                        found.read.add(run_child)
                elif rc_tag == "br":
                    if run_child.get(qn("w:type"), "textWrapping") == "textWrapping":
                        parts.append("\n")
                elif rc_tag in _RUN_CHARACTER_ELEMENTS:
                    parts.append(_RUN_CHARACTER_ELEMENTS[rc_tag])
                elif rc_tag == "sym":
                    if (character := _symbol_character(run_child)) is not None:
                        parts.append(character)
                        found.read.add(run_child)
                elif rc_tag in ("footnoteReference", "endnoteReference"):
                    found.anchored.append(run_child)
                elif rc_tag in ("AlternateContent", "drawing", "pict"):
                    found.anchored.extend(_text_boxes(run_child))
        elif tag == "sdt" and _shows_placeholder(child):
            continue
        elif tag in _TRANSPARENT_RUN_WRAPPERS:
            _collect_run_text(child, parts, found)


def _text_boxes(element) -> Iterator:
    """The outermost text boxes in a drawing, each stored copy read once.

    Word stores a text box twice, for newer and older readers: the older copy
    is read only where there is no newer one.
    """
    if _local(element) == "txbxContent":
        yield element
        return
    children = list(element)
    if _local(element) == "AlternateContent":
        children = _chosen(element)
    for child in children:
        yield from _text_boxes(child)


def _chosen(alternate) -> list:
    """The one branch of a compatibility wrapper that is read."""
    branches = [c for c in alternate if _local(c) in ("Choice", "Fallback")]
    branches.sort(key=lambda branch: _local(branch) != "Choice")
    return branches[:1]


class _Found:
    """What reading a document's text met, beside the text itself."""

    def __init__(self) -> None:
        # The w:t and w:sym elements read. Holding the elements keeps them comparable.
        self.read: set = set()
        # Text boxes and note references of the paragraph being read.
        self.anchored: list = []

    def take_anchored(self) -> list:
        anchored, self.anchored = self.anchored, []
        return anchored


def _entered(container, wanted: str, *, blank: bool = False) -> Iterator[tuple]:
    """``container``'s children named ``wanted``, through wrappers that hide nothing.

    ``wanted`` is a table's row or a row's cell. Yields each with whether it
    stands in a content control showing its placeholder: such a cell still holds
    its place in the row, with no text of its own.
    """
    for child in container:
        tag = _local(child)
        if tag == wanted:
            yield child, blank
        elif tag in _TRANSPARENT_BLOCK_WRAPPERS:
            showing = tag == "sdt" and _shows_placeholder(child)
            yield from _entered(child, wanted, blank=blank or showing)


def _blocks(container) -> Iterator:
    """The paragraphs and tables of ``container``, through wrappers, in order."""
    for child in container:
        tag = _local(child)
        if tag in ("p", "tbl"):
            yield child
        elif tag in _TRANSPARENT_BLOCK_WRAPPERS and not (
            tag == "sdt" and (_shows_placeholder(child) or _is_contents_list(child))
        ):
            yield from _blocks(child)


# The limitation each kind of content is reported under, by the element that
# holds it. No text is read from these elements.
_UNREAD_ELEMENTS = {
    "oMath": "equations_not_extracted",
    "chart": "charts_not_extracted",
    "relIds": "diagrams_not_extracted",
    "OLEObject": "embedded_objects_not_extracted",
    "altChunk": "imported_documents_not_extracted",
    "subDoc": "imported_documents_not_extracted",
    "ddList": "form_values_not_extracted",
}
# Text that no rule leaves out and no reading reached, or a notes part that
# cannot be parsed.
_OTHER_TEXT = "other_text_not_extracted"
_SYMBOLS = "symbols_not_extracted"

# Elements that hold no text of the document as it reads now: what was deleted
# or moved away, and properties.
_PASSED_OVER = frozenset({"", "del", "moveFrom", "sdtPr", "pPr", "rPr"})


def _is_passed_over(element) -> bool:
    """Whether an element and all it holds are no text: a comment, a prompt, a deletion."""
    tag = _local(element)
    return tag in _PASSED_OVER or (tag == "sdt" and _shows_placeholder(element))


def _unread(container, found: _Found, is_contents_entry) -> set[str]:
    """The kinds of content in ``container`` that reading it left out.

    What is left out by rule is not reported: text deleted or moved away,
    placeholder prompts, contents entries, and the second copy of a text box.
    """
    kinds: set[str] = set()
    stack = [container]
    while stack:
        for child in stack.pop():
            tag = _local(child)
            if _is_passed_over(child) or (tag == "sdt" and _is_contents_list(child)):
                continue
            if tag == "p" and is_contents_entry(child):
                continue
            if tag == "AlternateContent":
                stack.extend(_chosen(child))
            elif tag in _UNREAD_ELEMENTS:
                kinds.add(_UNREAD_ELEMENTS[tag])
            elif tag == "textpath":
                # Older WordArt holds its words in an attribute.
                if child.get("string", "").strip():
                    kinds.add(_OTHER_TEXT)
            elif tag == "t":
                if child not in found.read and (child.text or "").strip():
                    kinds.add(_OTHER_TEXT)
            elif tag == "sym":
                if child not in found.read:
                    kinds.add(_SYMBOLS)
            else:
                stack.append(child)
    return kinds


def _is_on(flag) -> bool:
    return flag.get(qn("w:val"), "true").lower() not in _FALSE_ON_OFF_VALUES


def _is_contents_list(sdt) -> bool:
    """Whether a content control holds the table of contents Word inserted."""
    return any(
        gallery.get(qn("w:val")) == "Table of Contents"
        for gallery in sdt.iterfind(
            f"{qn('w:sdtPr')}/{qn('w:docPartObj')}/{qn('w:docPartGallery')}"
        )
    )


def _shows_placeholder(sdt) -> bool:
    """Whether a content control is showing its placeholder prompt."""
    flag = sdt.find(f"{qn('w:sdtPr')}/{qn('w:showingPlcHdr')}")
    if flag is None:
        return False
    return _is_on(flag)


_PAGE_FIELD = re.compile(r"\s*(PAGE|NUMPAGES|SECTIONPAGES)\b", re.IGNORECASE)
_PAGE_WORDS = frozenset({"page", "of"})


def _shown(container, *, boxes: bool = True) -> Iterator:
    """What is below ``container``, in order, of what a header or footer shows.

    Of a text box stored in two copies, one is entered; without ``boxes``, none.
    What a field stored as one element holds is computed, so it is not entered.
    """
    for child in container:
        tag = _local(child)
        if _is_passed_over(child) or (tag == "txbxContent" and not boxes):
            continue
        yield child
        if tag == "AlternateContent":
            yield from _shown(_chosen(child), boxes=boxes)
        elif tag != "fldSimple":
            yield from _shown(child, boxes=boxes)


def _own_parts(p_elem) -> Iterator[str]:
    """The parts of a header or footer paragraph that are its own text.

    A tab divides a paragraph, as it does "Annual Report" from the page number
    across the line. What a field computes is no text, and the words that go
    with a page number ("Page 2 of 9") are part of it. A text box anchored in
    the paragraph is not part of its text.
    """
    parts = [""]
    numbered: set[int] = set()  # the parts that hold a page number
    fields: list[str] = []  # the instructions of the fields that are open
    for element in _shown(p_elem, boxes=False):
        tag = _local(element)
        instruction = None
        if tag == "fldSimple":
            instruction = element.get(qn("w:instr"), "")
        elif tag == "fldChar":
            kind = element.get(qn("w:fldCharType"))
            if kind == "begin":
                fields.append("")
            elif kind == "end" and fields:
                instruction = fields.pop()
        elif fields:
            if tag == "instrText":
                fields[-1] += element.text or ""
        elif tag == "t":
            parts[-1] += element.text or ""
        elif tag == "sym":
            parts[-1] += _symbol_character(element) or ""
        elif tag == "br":
            parts[-1] += " "
        elif _RUN_CHARACTER_ELEMENTS.get(tag) == "\t":
            parts.append("")
        elif tag in _RUN_CHARACTER_ELEMENTS:
            parts[-1] += _RUN_CHARACTER_ELEMENTS[tag]
        if instruction and _PAGE_FIELD.match(instruction):
            numbered.add(len(parts) - 1)
    for index, part in enumerate(parts):
        words = re.findall(r"\w+", part)
        if index in numbered and all(word.lower() in _PAGE_WORDS for word in words):
            continue
        if words:
            yield " ".join(part.split())


class _DocumentReader:
    """Reads the parts of one document's text that stand outside its paragraphs."""

    def __init__(self, doc, engine: _NumberingEngine, style_names: dict[str, str]) -> None:
        self.found = _Found()
        self._doc = doc
        self._engine = engine
        self._style_names = style_names
        self._damaged: set[str] = set()
        self._notes = {
            "footnoteReference": self._note_elements(RT.FOOTNOTES),
            "endnoteReference": self._note_elements(RT.ENDNOTES),
        }
        self._notes_read: list = []

    def _parts(self, *kinds: str) -> Iterator:
        """The parsed root of each part the document relates to as one of ``kinds``.

        A footnotes or endnotes part that cannot be parsed is reported, and the
        document's own text stands without it. The other parts were parsed when
        the document was opened.
        """
        for relation in self._doc.part.rels.values():
            if relation.reltype in kinds and not relation.is_external:
                part = relation.target_part
                element = getattr(part, "element", None)
                try:
                    yield element if element is not None else parse_xml(part.blob)
                except etree.XMLSyntaxError:
                    self._damaged.add(_OTHER_TEXT)

    def _note_elements(self, kind: str) -> dict[str, object]:
        """The notes in the part of ``kind``, by id."""
        return {note.get(qn("w:id")): note for root in self._parts(kind) for note in root}

    def style_name(self, p_elem) -> str | None:
        p_style = p_elem.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        style_id = p_style.get(qn("w:val")) if p_style is not None else None
        return self._style_names.get(style_id, style_id) if style_id is not None else None

    def is_contents_entry(self, p_elem) -> bool:
        name = self.style_name(p_elem)
        return bool(name and _CONTENTS_LIST_STYLE.fullmatch(name))

    def _lines(self, container) -> list[str]:
        """The text under ``container``, one line per paragraph or table row."""
        lines: list[str] = []
        for block in _blocks(container):
            if _local(block) == "tbl":
                lines.append(self.table(block))
            elif not self.is_contents_entry(block):
                self._engine.number(block)
                lines.append(_extract_paragraph_text(block, self.found))
                lines.extend(self.anchored_lines())
        return [line for line in lines if line.strip()]

    def anchored_lines(self) -> list[str]:
        """The text boxes and notes anchored in the paragraph just read, in order.

        A note is one marked line, read where it is first cited.
        """
        lines: list[str] = []
        for anchor in self.found.take_anchored():
            if _local(anchor) == "txbxContent":
                lines.extend(self._lines(anchor))
                continue
            note = self._notes[_local(anchor)].pop(anchor.get(qn("w:id")), None)
            if note is not None:
                self._notes_read.append(note)
                if text := _single_line(" ".join(self._lines(note))).strip():
                    lines.append(f"[Note: {text}]")
        return lines

    def table(self, tbl_elem) -> str:
        """A table as pipe-delimited rows; a table in a cell reads as cell text."""
        rows: list[str] = []
        for row, row_blank in _entered(tbl_elem, "tr"):
            cells = [
                "" if blank else self._cell(cell)
                for cell, blank in _entered(row, "tc", blank=row_blank)
            ]
            rows.append("| " + " | ".join(cells) + " |")
        return "\n".join(rows)

    def _cell(self, tc_elem) -> str:
        parts: list[str] = []
        for block in _blocks(tc_elem):
            if _local(block) == "tbl":
                for row, row_blank in _entered(block, "tr"):
                    for cell, blank in _entered(row, "tc", blank=row_blank):
                        if not blank and (text := self._cell(cell)):
                            parts.append(text)
            elif not self.is_contents_entry(block):
                self._engine.number(block)
                parts.append(_extract_paragraph_text(block, self.found))
                parts.extend(self.anchored_lines())
        return _single_line(" ".join(parts)).strip()

    def limitations(self, projected: str) -> tuple[str, ...]:
        """The kinds of content the document holds that its projection does not."""
        kinds: set[str] = set()
        for container in (self._doc.element.body, *self._notes_read):
            kinds |= _unread(container, self.found, self.is_contents_entry)
        shown = " ".join(projected.split())
        for root in self._parts(RT.HEADER, RT.FOOTER):
            elements = list(_shown(root))
            kinds.update(
                _UNREAD_ELEMENTS[tag] for e in elements if (tag := _local(e)) in _UNREAD_ELEMENTS
            )
            if any(_local(e) == "sym" and _symbol_character(e) is None for e in elements):
                kinds.add(_SYMBOLS)
            paragraphs = (element for element in elements if _local(element) == "p")
            for part in (part for paragraph in paragraphs for part in _own_parts(paragraph)):
                if not re.search(rf"(?<!\w){re.escape(part)}(?!\w)", shown):
                    kinds.add("headers_and_footers_not_extracted")
        for root in self._parts(RT.COMMENTS):
            if any((t.text or "").strip() for t in root.iter(qn("w:t"))):
                kinds.add("comments_not_extracted")
        return tuple(sorted(kinds | self._damaged))


class DocxAdapter(SourceAdapter):
    """Source adapter for Microsoft Word (.docx) documents and (.dotx) templates."""

    # 0.3.0: chunks indexed with heading-context (heading_path embedded with
    # content, plus FTS index on heading_path) — see ingestion._stage2_indexing.
    # 0.4.0: chunker emits one chunk per heading regardless of body content,
    # so heading paragraphs whose next paragraph is another heading still
    # have their heading_path indexed (Word-Find equivalence).
    # 0.5.0: paragraphs and tables before the first heading are reported as
    # the projection's preamble rather than discarded; a template's
    # style-surface description opens that preamble.
    # 0.6.0: a heading-styled paragraph with no text, and no number, is not a
    # heading; the paragraphs under it join the section before it.
    # 0.7.0: text in runs nested in hyperlinks, tracked insertions and move
    # destinations, content controls and other run wrappers is read; tracked
    # deletions still are not. A content control showing its placeholder and a
    # contents or figure-list paragraph contribute nothing; tabs and line breaks
    # inside runs are read, and headings and table cells stay on one line.
    # 0.8.0: paragraphs, tables, rows and cells in content controls and custom XML
    # are read, as are tables in cells, text boxes and notes; content that is not
    # read is reported. A heading's number is the one Word shows, whether its
    # list is set on the paragraph or its style, and a numbered heading paragraph
    # with no text is not a heading.
    # 0.9.0: a symbol is read as the character its font shows, or reported.
    VERSION = "0.9.0"
    EXTENSIONS = [".docx", ".dotx"]

    def check_config(self, config: dict | None) -> None:
        super().check_config(config)
        self._build_style_map(config)

    def effective_config(self, config: dict | None) -> dict:
        """Include internal defaults through the same resolvers projection uses."""
        return {
            **super().effective_config(config),
            "heading_style_map": self._build_style_map(config),
        }

    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        style_map = self._build_style_map(config)
        raw_bytes = source_path.read_bytes()
        content_hash = hashlib.sha256(raw_bytes).hexdigest()

        is_template = source_path.suffix.lower() == ".dotx"
        doc = self._open_document(source_path, raw_bytes, is_template)
        # A document part whose root is another element has no ``body`` to ask for.
        if getattr(doc.element, "body", None) is None:
            raise SourceReadError(f"Document has no body: {source_path}")
        style_id_to_name = self._build_style_id_to_name(doc)

        # Initialize numbering engine
        numbering_part = None
        try:
            numbering_part = doc.part.numbering_part
        except Exception:  # noqa: S110 -- optional docx feature; absence is expected
            pass
        engine = _NumberingEngine(
            numbering_part,
            {
                style_id: element
                for element in doc.styles.element.iter(qn("w:style"))
                if (style_id := element.get(qn("w:styleId")))
            },
        )
        reader = _DocumentReader(doc, engine, style_id_to_name)

        headings: list[HeadingNode] = []
        text_parts: list[str] = []
        stack: list[tuple[int, str]] = []
        current_content_lines: list[str] = []
        current_heading_idx = -1
        preamble = ""
        starts: tuple[int, ...] = ()
        title_style_text: str | None = None
        first_body_para: str | None = None

        # Walk document body children in order (paragraphs and tables)
        for element in _blocks(doc.element.body):
            tag = _local(element)

            if tag == "p":
                style_name = reader.style_name(element)
                # Contents and figure-list entries are left out.
                if reader.is_contents_entry(element):
                    continue

                # Every numbered paragraph advances its list, heading or not.
                prefix = engine.number(element)
                para_text = _extract_paragraph_text(element, reader.found)
                level = style_map.get(style_name) if style_name else None

                # Capture first paragraph with Title style
                if title_style_text is None and style_name == "Title" and para_text.strip():
                    title_style_text = _single_line(para_text).strip()

                heading_text = None
                if level is not None:
                    heading_line = _single_line(para_text)
                    # A heading with no text of its own names nothing, though
                    # its number counts: its path would be the empty path that
                    # addresses text under no heading, carry an empty segment,
                    # or be a bare number. It is read as the body text it holds,
                    # which is none, so what follows it stays in the current
                    # section.
                    if heading_line.strip():
                        heading_text = f"{prefix} {heading_line}" if prefix else heading_line

                if heading_text is not None:
                    # Flush content to the previous heading, or, before the
                    # first heading, to the preamble.
                    if current_heading_idx >= 0:
                        _fill(headings[current_heading_idx], current_content_lines)
                    else:
                        preamble, starts = _section_text(current_content_lines)
                    current_content_lines = []

                    # Update heading stack
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    stack.append((level, heading_text))

                    path = HEADING_PATH_SEPARATOR.join(h[1] for h in stack)

                    headings.append(
                        HeadingNode(
                            level=level,
                            text=heading_text,
                            path=path,
                            content="",
                        )
                    )
                    current_heading_idx = len(headings) - 1
                    text_parts.append(heading_text)
                else:
                    if para_text.strip():
                        current_content_lines.append(para_text)
                        text_parts.append(para_text)
                        # Capture first non-heading, non-title body paragraph
                        if first_body_para is None and style_name != "Title":
                            first_body_para = para_text.strip()

                # What the paragraph anchors, in the section it stands in.
                for line in reader.anchored_lines():
                    current_content_lines.append(line)
                    text_parts.append(line)

            elif tag == "tbl":
                table_text = reader.table(element)
                if table_text:
                    current_content_lines.append(table_text)
                    text_parts.append(table_text)

        # Flush final heading content
        if current_heading_idx >= 0:
            _fill(headings[current_heading_idx], current_content_lines)
        else:
            starts = paragraph_starts(text_parts)

        title = self._extract_title(
            title_style_text,
            first_body_para,
            source_path,
        )

        source_mtime = datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc)

        metadata: dict = {"source_modified_at": source_mtime.isoformat()}
        adapter_tier3 = extract_adr_id_from_filename(source_path.stem)
        if adapter_tier3 is not None:
            metadata["adapter_tier3_metadata"] = adapter_tier3

        projected_text = "\n".join(text_parts)
        limitations = reader.limitations(projected_text)

        # Template-only enrichment: style inventory, namespaced tags, and
        # a synthesized prose projection derived from the style surface.
        # Gated on extension, not on content heuristics, so document
        # metadata and text stay lean for .docx files.
        if is_template:
            inventory = self._build_template_style_inventory(doc)
            metadata["template_style_inventory"] = inventory
            metadata["adapter_tags"] = self._build_template_tags(inventory)
            metadata["adapter_tag_prefixes"] = list(_ADAPTER_TAG_PREFIXES)

            # Prepend a synthesized prose description of the template's
            # style surface. Templates are style-rich and content-thin; a
            # raw body parse usually produces near-zero text, which
            # blocks retrieval indexing. Prepending (rather than
            # appending) puts the template-identity signal at the head
            # of the text so the embedding captures "Word template with
            # these styles" as the dominant topic, and so BM25 matches
            # on custom style names surface with strong weights.
            style_surface_text = self._synthesize_template_text(title, inventory)
            shift = len(style_surface_text) + 2
            starts = tuple(start + shift for start in starts)
            if projected_text.strip():
                projected_text = style_surface_text + "\n\n" + projected_text
            else:
                projected_text = style_surface_text
            # With headings, the description precedes the first of them, so it
            # is the start of the preamble rather than text no passage carries.
            if headings:
                preamble = f"{style_surface_text}\n\n{preamble}" if preamble else style_surface_text

        return ProjectionResult(
            text=projected_text,
            headings=headings,
            content_hash=content_hash,
            adapter_version=self.VERSION,
            title=title,
            metadata=metadata,
            preamble=preamble,
            paragraph_starts=starts,
            projection_complete=not limitations,
            projection_limitations=limitations,
        )

    @staticmethod
    def _synthesize_template_text(title: str, inventory: list[dict]) -> str:
        """Build a prose description of a template's style surface.

        Designed for retrieval indexing: lists every custom style by its
        human name, notes which built-in styles the template wires to
        active auto-numbering, and identifies the artifact as a Word
        template. Built-in styles whose behavior is unchanged are
        omitted to prevent every template's text from collapsing into
        an identical list of stock Word styles.
        """
        custom = [e for e in inventory if e.get("is_custom")]
        builtin_with_numbering = [
            e for e in inventory if not e.get("is_custom") and e.get("has_numbering")
        ]

        lines: list[str] = [
            f"Microsoft Word template: {title}.",
        ]

        if custom:
            by_type: dict[str, list[dict]] = {}
            for e in custom:
                by_type.setdefault(e["type"], []).append(e)

            # Stable type ordering for deterministic projection output
            type_order = ["paragraph", "character", "table", "numbering"]
            custom_count = len(custom)
            lines.append("")
            lines.append(
                f"This template defines {custom_count} user-authored "
                f"style{'s' if custom_count != 1 else ''}:"
            )
            for t in type_order:
                entries = by_type.get(t) or []
                if not entries:
                    continue
                names = ", ".join(_format_style_name_with_numbering(e) for e in entries)
                plural = "styles" if len(entries) != 1 else "style"
                lines.append(f"  {t.capitalize()} {plural}: {names}.")

        if builtin_with_numbering:
            names = ", ".join(e["name"] for e in builtin_with_numbering)
            lines.append("")
            lines.append(f"Built-in styles carrying template-local auto-numbering: {names}.")

        return "\n".join(lines)

    def _open_document(self, source_path: Path, raw_bytes: bytes, is_template: bool) -> Document:
        """Load a .docx or .dotx into a python-docx Document.

        python-docx rejects .dotx at load time because the main part's OPC
        content type is the template flavor, not the document flavor. We
        work around this by copying the ZIP into a temp file and rewriting
        the [Content_Types].xml entry. The body XML and all other parts are
        unchanged, so the rest of the adapter is unaffected.
        """
        package = SourceBytes(raw_bytes, source_path)
        check_zip_package(package)
        if not is_template:
            try:
                return Document(package)
            except Exception as exc:
                # An OSError is this process failing, over a file of the library's
                # own, say. The source's bytes are already in memory.
                error = ValueError if isinstance(exc, OSError) else SourceReadError
                raise error(f"Failed to open document {source_path}: {exc}") from exc

        tmp_dir = Path(tempfile.mkdtemp(prefix="sage_dotx_"))
        try:
            shadow = tmp_dir / "shadow.docx"
            try:
                with zipfile.ZipFile(package, "r") as z_in:
                    with zipfile.ZipFile(shadow, "w", zipfile.ZIP_DEFLATED) as z_out:
                        for item in z_in.namelist():
                            data = z_in.read(item)
                            if item == "[Content_Types].xml":
                                data = data.replace(
                                    _DOTX_CONTENT_TYPE.encode("utf-8"),
                                    _DOCX_CONTENT_TYPE.encode("utf-8"),
                                )
                            z_out.writestr(item, data)
            except (zipfile.BadZipFile, KeyError, OSError) as exc:
                # Covers the shadow write as well as the source read, so the
                # failure can name either file. An OSError is this process's
                # filesystem failing, not the package, so it is not a read error.
                detail = respell_created_path(str(exc), shadow, source_path)
                error = ValueError if isinstance(exc, OSError) else SourceReadError
                raise error(f"Failed to read document package {source_path}: {detail}") from exc
            try:
                return Document(SourceBytes(shadow.read_bytes(), shadow))
            except Exception as exc:
                # The library names whichever file it was given, which on this
                # branch is always the shadow. The branch is entered on the
                # filename suffix rather than the package's content type, so a
                # file named .dotx carrying a third flavor reaches the library's
                # own content-type complaint with the shadow's path in it.
                detail = respell_created_path(str(exc), shadow, source_path)
                error = ValueError if isinstance(exc, OSError) else SourceReadError
                raise error(f"Failed to open document template {source_path}: {detail}") from exc
        finally:
            # python-docx has loaded the file into memory by the time
            # Document() returns, so the temp dir is safe to remove.
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _build_template_style_inventory(self, doc: Document) -> list[dict]:
        """Build a structured inventory of the template's style surface.

        Returns a list of entries, each with keys:
        - id: XML style ID (e.g., "Heading1")
        - name: human-readable style name (e.g., "Heading 1")
        - type: one of "paragraph", "character", "table", "numbering"
        - based_on: XML style ID this style inherits from, or None
        - has_numbering: True iff a paragraph style carries a numPr whose
          numId resolves to an active abstract numbering definition
        - is_custom: True iff the style element carries w:customStyle="1"
        - numbering_detail: resolved numbering definition (dict) when
          has_numbering is True, otherwise None. See _resolve_numbering.
        """
        # Resolve numbering references to know which numIds are "active"
        # and to have the full numbering map available for numbering_detail.
        num_map, abstract_defs, num_overrides = self._build_numbering_maps(doc)
        active_num_ids = set(num_map.keys())

        type_map = {
            "PARAGRAPH": "paragraph",
            "CHARACTER": "character",
            "TABLE": "table",
            "LIST": "numbering",
        }

        inventory: list[dict] = []
        for style in doc.styles:
            if not style.style_id or not style.name:
                continue
            type_name = getattr(style.type, "name", "") or ""
            style_type = type_map.get(type_name, "paragraph")

            # basedOn (inheritance parent) -- read from XML directly; python-docx
            # exposes this inconsistently across style types.
            based_on: str | None = None
            based_on_elem = style.element.find(qn("w:basedOn"))
            if based_on_elem is not None:
                based_on = based_on_elem.get(qn("w:val"))

            has_numbering = False
            numbering_detail: dict | None = None
            style_num_ref = self._extract_style_numbering_reference(style)
            if style_type == "paragraph" and style_num_ref is not None:
                num_id_val, ilvl_val = style_num_ref
                if num_id_val != 0 and num_id_val in active_num_ids:
                    has_numbering = True
                    numbering_detail = self._resolve_numbering(
                        num_id_val,
                        ilvl_val,
                        num_map,
                        abstract_defs,
                        num_overrides,
                    )

            is_custom = style.element.get(qn("w:customStyle")) == "1"

            inventory.append(
                {
                    "id": style.style_id,
                    "name": style.name,
                    "type": style_type,
                    "based_on": based_on,
                    "has_numbering": has_numbering,
                    "is_custom": is_custom,
                    "numbering_detail": numbering_detail,
                }
            )

        return inventory

    @staticmethod
    def _build_numbering_maps(
        doc: Document,
    ) -> tuple[dict[int, int], dict[int, dict[int, dict]], dict[int, dict[int, dict]]]:
        """Parse the document's numbering part into three lookup maps.

        Returns:
        - num_map: numId -> abstractNumId
        - abstract_defs: abstractNumId -> {ilvl -> {num_fmt, lvl_text}}
        - num_overrides: numId -> {ilvl -> {num_fmt, lvl_text}} (from
          <w:lvlOverride><w:lvl>...</w:lvl></w:lvlOverride> entries).
          Overrides may be partial -- only the fields set in the XML
          are present.
        """
        num_map: dict[int, int] = {}
        abstract_defs: dict[int, dict[int, dict]] = {}
        num_overrides: dict[int, dict[int, dict]] = {}

        try:
            numbering_part = doc.part.numbering_part
        except Exception:
            numbering_part = None
        if numbering_part is None:
            return num_map, abstract_defs, num_overrides

        numbering_elm = numbering_part.numbering_definitions._numbering

        for abstract in numbering_elm.findall(qn("w:abstractNum")):
            abs_id_attr = abstract.get(qn("w:abstractNumId"))
            if abs_id_attr is None:
                continue
            try:
                abs_id = int(abs_id_attr)
            except ValueError:
                continue
            levels: dict[int, dict] = {}
            for lvl in abstract.findall(qn("w:lvl")):
                ilvl_attr = lvl.get(qn("w:ilvl"))
                if ilvl_attr is None:
                    continue
                try:
                    ilvl = int(ilvl_attr)
                except ValueError:
                    continue
                fmt_elem = lvl.find(qn("w:numFmt"))
                text_elem = lvl.find(qn("w:lvlText"))
                levels[ilvl] = {
                    "num_fmt": (fmt_elem.get(qn("w:val")) if fmt_elem is not None else "decimal"),
                    "lvl_text": (text_elem.get(qn("w:val")) if text_elem is not None else ""),
                }
            abstract_defs[abs_id] = levels

        for num in numbering_elm.findall(qn("w:num")):
            num_id_attr = num.get(qn("w:numId"))
            if num_id_attr is None:
                continue
            try:
                num_id = int(num_id_attr)
            except ValueError:
                continue
            abs_ref = num.find(qn("w:abstractNumId"))
            if abs_ref is not None:
                try:
                    num_map[num_id] = int(abs_ref.get(qn("w:val")))
                except TypeError, ValueError:
                    continue

            # Capture lvlOverride entries. A lvlOverride may contain a
            # <w:lvl> that replaces the abstract's level definition for
            # this num only (e.g., to force numFmt=none for suppression).
            overrides: dict[int, dict] = {}
            for ovr in num.findall(qn("w:lvlOverride")):
                ovr_ilvl_attr = ovr.get(qn("w:ilvl"))
                if ovr_ilvl_attr is None:
                    continue
                try:
                    ovr_ilvl = int(ovr_ilvl_attr)
                except ValueError:
                    continue
                lvl = ovr.find(qn("w:lvl"))
                if lvl is None:
                    continue
                level_patch: dict = {}
                fmt_elem = lvl.find(qn("w:numFmt"))
                if fmt_elem is not None:
                    level_patch["num_fmt"] = fmt_elem.get(qn("w:val"))
                text_elem = lvl.find(qn("w:lvlText"))
                if text_elem is not None:
                    level_patch["lvl_text"] = text_elem.get(qn("w:val"))
                if level_patch:
                    overrides[ovr_ilvl] = level_patch
            if overrides:
                num_overrides[num_id] = overrides

        return num_map, abstract_defs, num_overrides

    @staticmethod
    def _extract_style_numbering_reference(style) -> tuple[int, int] | None:
        """Read a paragraph style's numPr (numId, ilvl).

        Returns None if the style has no numPr. Absent ilvl defaults
        to 0 per OOXML convention. A numId of 0 is returned as (0, 0)
        and the caller is expected to treat it as "numbering suppressed
        on this style".
        """
        pPr = style.element.find(qn("w:pPr"))
        if pPr is None:
            return None
        numPr = pPr.find(qn("w:numPr"))
        if numPr is None:
            return None
        num_id_elem = numPr.find(qn("w:numId"))
        if num_id_elem is None:
            return None
        try:
            num_id_val = int(num_id_elem.get(qn("w:val")))
        except TypeError, ValueError:
            return None
        ilvl_elem = numPr.find(qn("w:ilvl"))
        ilvl_val = 0
        if ilvl_elem is not None:
            try:
                ilvl_val = int(ilvl_elem.get(qn("w:val")))
            except TypeError, ValueError:
                ilvl_val = 0
        return num_id_val, ilvl_val

    @staticmethod
    def _resolve_numbering(
        num_id: int,
        ilvl: int,
        num_map: dict[int, int],
        abstract_defs: dict[int, dict[int, dict]],
        num_overrides: dict[int, dict[int, dict]],
    ) -> dict:
        """Resolve a (num_id, ilvl) reference into a concrete definition.

        Looks up the abstract's level definition, applies any
        lvlOverride patches from the num, and returns the flattened
        numbering_detail dict. `suppressed` is True iff the resolved
        num_fmt is "none".
        """
        abstract_num_id = num_map.get(num_id)
        base_def: dict = {}
        if abstract_num_id is not None:
            levels = abstract_defs.get(abstract_num_id) or {}
            base_def = dict(levels.get(ilvl) or {})

        # Apply any override at this ilvl
        override = (num_overrides.get(num_id) or {}).get(ilvl)
        if override:
            base_def.update(override)

        num_fmt = base_def.get("num_fmt") or "decimal"
        lvl_text = base_def.get("lvl_text") or ""
        return {
            "num_id": num_id,
            "abstract_num_id": abstract_num_id if abstract_num_id is not None else -1,
            "ilvl": ilvl,
            "num_fmt": num_fmt,
            "lvl_text": lvl_text,
            "suppressed": num_fmt == "none",
        }

    @staticmethod
    def _build_template_tags(inventory: list[dict]) -> list[str]:
        """Build the namespaced tag list for a template's style inventory.

        `template:style:*` is restricted to custom (user-authored) styles
        so stock Word styles do not flood every template's tag set.
        `template:has_numbering:*` applies to any style carrying active
        numbering, including built-in heading styles that the template
        has wired up with its own numbering definition -- that wiring is
        a meaningful discriminator and would be lost if limited to
        custom-only.
        """
        tags: list[str] = []
        for entry in inventory:
            if entry.get("is_custom"):
                tags.append(f"template:style:{entry['name']}")
        for entry in inventory:
            if entry.get("has_numbering"):
                tags.append(f"template:has_numbering:{entry['name']}")
        return tags

    def _build_style_map(self, config: dict | None) -> dict[str, int]:
        """Build heading style map from config, merging with defaults.

        Raises:
            AdapterConfigError: ``heading_style_map`` is not a mapping of style
                names to heading levels 1 through 9.
        """
        style_map = dict(_DEFAULT_STYLE_MAP)
        if config and "heading_style_map" in config:
            configured = config["heading_style_map"]
            if not isinstance(configured, dict) or not all(
                isinstance(style, str)
                and isinstance(level, int)
                and not isinstance(level, bool)
                and 1 <= level <= 9
                for style, level in configured.items()
            ):
                raise AdapterConfigError(
                    "heading_style_map",
                    configured,
                    "expected a mapping of style names to heading levels 1 through 9",
                )
            style_map.update(configured)
        return style_map

    def _build_style_id_to_name(self, doc: Document) -> dict[str, str]:
        """Build a mapping from style_id (XML) to style name (human)."""
        mapping: dict[str, str] = {}
        for style in doc.styles:
            if style.style_id and style.name:
                mapping[style.style_id] = style.name
        return mapping

    def _extract_title(
        self,
        title_style_text: str | None,
        first_body_para: str | None,
        source_path: Path,
    ) -> str:
        """Extract document title with priority chain.

        1. First paragraph with Word "Title" style.
        2. Filename stem (often contains a short title or document code).
        3. Key terms from the first body paragraph (stop-word filtered).
        """
        if title_style_text:
            return title_style_text
        stem = source_path.stem
        # Reject stems that are empty or just a dotfile extension
        if stem and not stem.startswith("."):
            return stem
        if first_body_para:
            return _extract_key_terms(first_body_para)
        return "Untitled"
