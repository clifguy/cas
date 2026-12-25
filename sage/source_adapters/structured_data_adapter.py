"""Structured-data source adapter: JSON, JSON Lines, YAML, TOML, XML, CSV and TSV.

The formats all hold records, so one adapter reads them all, choosing the
parser by extension.

The projection has no headings. A data file's keys are not a document's
sections: a heading per key multiplies passages without giving a search anything
the passage text does not already carry. The whole file is one section, which
the ingestion service divides to fit the embedder at blank lines first, then at
line breaks. The adapter's one structural act is to put a blank line between
records, so that a division falls between records rather than inside one.

A record is a member of a container whose members are all containers: an
object in an array of objects, a table in a map of tables. A container with any
scalar member is a record's own body and stays together.

JSON uses ordered member occurrences and lexical number tokens: projection
never passes through a dict or binary float. String escapes decode to searchable
Unicode (unpaired surrogates remain escaped); re-emission changes only whitespace
and equivalent string-escape spelling. This gives minified JSON useful record
boundaries without dropping duplicates or rounding numbers. YAML and TOML keep their text,
comments included, and gain only blank lines; the result is re-parsed, and a
blank line that would change the data is not made, while the others stand.

XML keeps its text the same way, so attributes, namespaces, comments and
processing instructions need no rendering of their own. Its records are the
repeated elements of an element with no text of its own: a blank line goes above
an element that follows a sibling of the same tag. An element holding text
beside its children is prose, and nothing is inserted inside it, so a
document-style file projects as it was written. XML is read with entity
declarations and external references refused.

CSV and TSV keep their text too. Each row is a record, and a blank line goes
above every row after the first, placed where the parser says the row begins,
so a quoted field spanning lines is never broken apart. An inserted blank
line is a bare line feed whatever the file's line endings, which the passage
splitter takes as a paragraph break after any line end. The extension names the
delimiter -- comma for ``.csv``, tab for ``.tsv`` -- and nothing is sniffed.
A row opening with ``#`` is a row, since delimited text has no comments, and a
line holding only spaces is a row too. A cell longer than the ``csv`` module's
field limit is refused as unreadable rather than cut. A row does not name its
fields, so a passage after the first holds values without the header row's
column names.

Computes SHA-256 of source file bytes for content_hash.
"""

import csv
import hashlib
import io
import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.sax import SAXException
from xml.sax.handler import ContentHandler
from xml.sax.xmlreader import InputSource, Locator

import yaml
from defusedxml import DefusedXmlException
from defusedxml.expatreader import create_parser

from sage.source_adapters.base import (
    ProjectionResult,
    SourceAdapter,
    SourceReadError,
    discovery_configuration,
    extract_adr_id_from_filename,
)
from sage.source_adapters.json_lexical import JsonNumber, JsonObject, loads, string_token

_JSON = ".json"
_JSON_LINES = ".jsonl"
_YAML = (".yaml", ".yml")
_TOML = ".toml"
_XML = ".xml"
# Delimited text, each extension with the delimiter it names.
_DELIMITERS = {".csv": ",", ".tsv": "\t"}

# A TOML table or array-of-tables header line, optionally followed by a comment.
_TOML_HEADER = re.compile(r"[ \t]*\[\[?[^\[\]\n]+\]\]?[ \t]*(?:#.*)?\r?")
_COMMENT = re.compile(r"[ \t]*#")
# A line holding one whole XML comment and nothing else.
_XML_COMMENT = re.compile(r"[ \t]*<!--(?:(?!-->).)*-->[ \t]*\r?$")
# An XML line end: the parser ends a line at CRLF, a lone CR, or a lone LF.
_XML_LINE_END = re.compile(r"(\r\n|\r|\n)")
# The most re-parses the separation pass may spend checking where blank lines
# can go. An ordinary file needs two; each refused insertion costs about two
# per halving step, so a file with many refused candidates falls back to its
# unseparated text rather than re-parsing once per candidate.
_SEPARATION_PARSE_BUDGET = 64
_INDENT = "  "


class StructuredDataAdapter(SourceAdapter):
    NATIVE_FACTS = True
    VERSION = "0.4.0"
    EXTENSIONS = [_JSON, _JSON_LINES, *_YAML, _TOML, _XML, *_DELIMITERS]

    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        from sage.source_adapters.structure import check_projection_work

        check_projection_work(source_path, discovery_configuration(config)[1])
        raw_bytes = source_path.read_bytes()
        content_hash = hashlib.sha256(raw_bytes).hexdigest()
        suffix = source_path.suffix.lower()
        if suffix not in self.EXTENSIONS:
            raise SourceReadError(
                f"Structured-data source has none of the extensions "
                f"{', '.join(self.EXTENSIONS)}, which select its parser: {source_path}"
            )
        try:
            source = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SourceReadError(
                f"Structured-data source is not valid UTF-8: {source_path}: {exc}"
            ) from exc

        try:
            data, text = _project(suffix, source, source_path)
        except (
            json.JSONDecodeError,
            tomllib.TOMLDecodeError,
            yaml.YAMLError,
            SAXException,
            DefusedXmlException,
            csv.Error,
        ) as exc:
            raise SourceReadError(
                f"Structured-data source does not parse as {suffix[1:]}: {source_path}: {exc}"
            ) from exc
        except RecursionError as exc:
            raise SourceReadError(
                f"Structured-data source is nested too deeply to read: {source_path}"
            ) from exc

        source_mtime = datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc)
        metadata: dict = {"source_modified_at": source_mtime.isoformat()}
        adapter_tier3 = extract_adr_id_from_filename(source_path.stem)
        if adapter_tier3 is not None:
            metadata["adapter_tier3_metadata"] = adapter_tier3

        return ProjectionResult(
            text=text,
            headings=[],
            content_hash=content_hash,
            adapter_version=self.VERSION,
            title=_title(data, source_path.stem),
            metadata=metadata,
        )


def _project(suffix: str, source: str, source_path: Path) -> tuple[object, str]:
    """The parsed data of ``source`` and its projection text."""
    if suffix == _JSON:
        data = loads(source)
        return data, _emit_json(data, 0) + "\n"
    if suffix == _JSON_LINES:
        # Not splitlines(), which also divides at U+2028, U+2029 and U+0085:
        # JSON allows those inside a string.
        lines = [line.strip() for line in io.StringIO(source, newline=None) if line.strip()]
        records = [loads(line) for line in lines]
        return records, "\n\n".join(lines) + "\n"
    if suffix in _YAML:
        try:
            documents = list(yaml.safe_load_all(source))
        except (ValueError, LookupError, AttributeError, OverflowError, TypeError) as exc:
            # The parser accepted the text and could not build a value from it.
            raise SourceReadError(
                f"Structured-data source holds a value that cannot be read: {source_path}: {exc}"
            ) from exc
        return (documents[0] if len(documents) == 1 else documents), _yaml_text(source)
    if suffix == _XML:
        root = _xml_parse(source)
        return root, _xml_text(source, root)
    if suffix in _DELIMITERS:
        # PostgreSQL text cannot hold a null character.
        return _delimited_text(source.replace("\x00", ""), _DELIMITERS[suffix])
    try:
        data = tomllib.loads(source)
    except tomllib.TOMLDecodeError:
        raise
    except ValueError as exc:
        raise SourceReadError(
            f"Structured-data source holds a value that cannot be read: {source_path}: {exc}"
        ) from exc
    return data, _toml_text(source, data)


def _separated(members: list) -> bool:
    """Whether a blank line goes between ``members``: every one is a container."""
    return bool(members) and all(isinstance(member, (dict, list, JsonObject)) for member in members)


def _emit_json(value: object, depth: int) -> str:
    """``value`` as indented JSON, with a blank line between the members of a
    container whose members are all containers."""
    if isinstance(value, JsonNumber):
        return str(value)
    if isinstance(value, str):
        return string_token(value)
    if isinstance(value, JsonObject) and value.members:
        opener, closer = "{", "}"
        members = [item for _key, item in value.members]
        rendered = [
            f"{string_token(key)}: {_emit_json(item, depth + 1)}" for key, item in value.members
        ]
    elif isinstance(value, list) and value:
        opener, closer = "[", "]"
        members = value
        rendered = [_emit_json(item, depth + 1) for item in value]
    else:
        return "{}" if isinstance(value, JsonObject) else json.dumps(value, ensure_ascii=False)
    inner = _INDENT * (depth + 1)
    separator = (",\n\n" if _separated(members) else ",\n") + inner
    return f"{opener}\n{inner}{separator.join(rendered)}\n{_INDENT * depth}{closer}"


def _yaml_text(source: str) -> str:
    """``source`` with a blank line above each record of every separated node.

    Positions come from the composed node graph, which records where each node
    starts. A mapping member starts at its key; a sequence member at its item.
    A member on the same line as the one before it -- flow style -- gets none.
    """
    lines = source.split("\n")
    starts: set[int] = set()
    seen: set[int] = set()
    pending = list(yaml.compose_all(source))
    while pending:
        node = pending.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            members = [value for _key, value in node.value]
            anchors = [key.start_mark.line for key, _value in node.value]
        elif isinstance(node, yaml.SequenceNode):
            members = node.value
            anchors = [item.start_mark.line for item in node.value]
        else:
            continue
        pending.extend(members)
        if all(isinstance(member, (yaml.MappingNode, yaml.SequenceNode)) for member in members):
            starts.update(line for previous, line in zip(anchors, anchors[1:]) if line > previous)
    expected = _yaml_events(source)
    return _separate(lines, starts, True, lambda text: _yaml_events(text) == expected, source)


def _yaml_events(text: str) -> list[tuple]:
    """The YAML event stream of ``text``, without positions.

    Compared in place of the loaded data, because an alias is one event here
    and a whole copied subtree there: comparing loaded data walks every alias
    in full, which a small file can make exponentially large.
    """
    return [
        (
            type(event).__name__,
            getattr(event, "anchor", None),
            getattr(event, "tag", None),
            getattr(event, "value", None),
            getattr(event, "implicit", None),
        )
        for event in yaml.parse(text)
    ]


def _toml_text(source: str, data: dict) -> str:
    """``source`` with a blank line above each table header."""
    lines = source.split("\n")
    starts = {index for index, line in enumerate(lines) if _TOML_HEADER.fullmatch(line)}
    return _separate(lines, starts, False, lambda text: tomllib.loads(text) == data, source)


def _delimited_rows(text: str, delimiter: str) -> tuple[list[list[str]], list[int]]:
    """The non-empty rows of ``text``, and the line on which each begins.

    A row begins on the line after the one the row before it ended on, as the
    reader counts lines. An empty row -- a blank line -- is no record, so it is
    neither returned nor separated.
    """
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    rows: list[list[str]] = []
    starts: list[int] = []
    begins = 0
    for row in reader:
        if row:
            rows.append(row)
            starts.append(begins)
        begins = reader.line_num
    return rows, starts


def _delimited_text(source: str, delimiter: str) -> tuple[list[list[str]], str]:
    """The rows of ``source`` and ``source`` with a blank line above each row after the first."""
    rows, starts = _delimited_rows(source, delimiter)
    # Lines are divided where the reader divides them -- at CRLF, a lone CR, or
    # a lone LF -- so a row's line number names the line it is on.
    parts = _XML_LINE_END.split(source)
    lines, terminators = parts[0::2], parts[1::2]

    def render(candidate_lines: list[str], targets: list[int]) -> str:
        targets_set = set(targets)
        out: list[str] = []
        for index, line in enumerate(candidate_lines):
            if index in targets_set:
                out.append(_paragraph_break(_tail(out, 2)))
            out.append(line)
            if index < len(terminators):
                out.append(terminators[index])
        return "".join(out)

    return rows, _separate(
        lines,
        set(starts[1:]),
        False,
        lambda text: _delimited_rows(text, delimiter)[0] == rows,
        source,
        render=render,
        insertion_points=lambda _lines, row_starts: row_starts,
    )


def _tail(parts: list[str], size: int) -> str:
    """The last ``size`` characters of ``parts`` joined, without joining them all."""
    tail = ""
    for part in reversed(parts):
        tail = part + tail
        if len(tail) >= size:
            break
    return tail[-size:]


def _paragraph_break(before: str) -> str:
    """What goes above a row, after ``before``, so a paragraph break precedes it.

    The break is made of bare line feeds whatever the file's line endings,
    which the passage splitter takes as a blank line after any line end:
    none where ``before`` already ends with two, one where it ends with one --
    an LF or CRLF line end, or a blank line of the source's own under CRLF --
    and two after a lone CR, since the reader takes CR LF as a single line end
    and the second line feed is the empty row. A blank line holds no row, so
    its terminator carries no data.
    """
    if before.endswith("\n\n"):
        return ""
    return "\n" if before.endswith("\n") else "\n\n"


@dataclass
class _Element:
    """An XML element: its tag, attributes, content, and where its start tag begins."""

    tag: str
    attributes: tuple[tuple[str, str], ...]
    line: int
    column: int
    content: list["str | _Element"] = field(default_factory=list)

    @property
    def children(self) -> list["_Element"]:
        return [item for item in self.content if isinstance(item, _Element)]

    @property
    def mixed(self) -> bool:
        """Whether any text beside the children is more than whitespace."""
        return any(isinstance(item, str) and item.strip() for item in self.content)

    def canonical(self) -> tuple:
        """The element as nested tuples, with whitespace-only text dropped."""
        return (
            self.tag,
            self.attributes,
            tuple(
                item.canonical() if isinstance(item, _Element) else item
                for item in self.content
                if isinstance(item, _Element) or item.strip()
            ),
        )


class _TreeBuilder(ContentHandler):
    """Builds the ``_Element`` tree, noting where each start tag begins."""

    def __init__(self) -> None:
        super().__init__()
        self.root: _Element | None = None
        self._open: list[_Element] = []
        self._locator: Locator | None = None

    def setDocumentLocator(self, locator: Locator) -> None:  # noqa: N802
        self._locator = locator

    def startElement(self, name: str, attrs: object) -> None:  # noqa: N802
        if self._locator is None:
            raise SAXException("the XML reader supplied no position for an element")
        element = _Element(
            tag=name,
            attributes=tuple(sorted(attrs.items())),  # type: ignore[attr-defined]
            line=self._locator.getLineNumber() - 1,
            column=self._locator.getColumnNumber(),
        )
        if self._open:
            self._open[-1].content.append(element)
        else:
            self.root = element
        self._open.append(element)

    def endElement(self, name: str) -> None:  # noqa: N802
        self._open.pop()

    def characters(self, content: str) -> None:
        if not self._open:
            return
        items = self._open[-1].content
        if items and isinstance(items[-1], str):
            items[-1] += content
        else:
            items.append(content)


def _xml_parse(text: str) -> _Element:
    """The element tree of ``text``, read with entities and external references refused.

    A document type declaration is accepted as long as it declares no entity.
    The text is already decoded, so an encoding the XML declaration names is
    overridden rather than applied a second time.
    """
    parser = create_parser(forbid_dtd=False, forbid_entities=True, forbid_external=True)
    builder = _TreeBuilder()
    parser.setContentHandler(builder)
    source = InputSource()
    source.setByteStream(io.BytesIO(text.encode("utf-8")))
    source.setEncoding("utf-8")
    parser.parse(source)
    if builder.root is None:
        raise SAXException("no root element")
    return builder.root


def _xml_starts(lines: list[str], root: _Element) -> set[int]:
    """The lines of each element that follows a sibling of its own tag in element-only content.

    An element that does not begin its line -- one sharing a line with the
    sibling before it -- gets none, and nothing inside a mixed-content element
    does.
    """
    starts: set[int] = set()
    pending = [root]
    while pending:
        element = pending.pop()
        children = element.children
        pending.extend(children)
        if element.mixed:
            continue
        for previous, current in zip(children, children[1:]):
            if (
                current.tag == previous.tag
                and previous.line < current.line < len(lines)
                and not lines[current.line][: current.column].strip()
            ):
                starts.add(current.line)
    return starts


def _xml_text(source: str, root: _Element) -> str:
    """``source`` with a blank line above each repeated element of element-only content.

    The text is divided into lines exactly as the parser counts them -- at CRLF,
    a lone CR, or a lone LF -- so the line an element's position names is the
    line it is on. Each line keeps its own terminator, and an inserted blank
    line takes the terminator of the line above it, so the text is preserved
    byte for byte whatever its line endings.
    """
    parts = _XML_LINE_END.split(source)
    lines, terminators = parts[0::2], parts[1::2]
    expected = root.canonical()

    def render(candidate_lines: list[str], targets: list[int]) -> str:
        targets_set = set(targets)
        out: list[str] = []
        for index, line in enumerate(candidate_lines):
            if index in targets_set:
                out.append(terminators[index - 1])
            out.append(line)
            if index < len(terminators):
                out.append(terminators[index])
        return "".join(out)

    def agrees(text: str) -> bool:
        try:
            return _xml_parse(text).canonical() == expected
        except SAXException, DefusedXmlException:
            return False

    return _separate(
        lines,
        _xml_starts(lines, root),
        False,
        agrees,
        source,
        comment_start=_xml_comment_start,
        render=render,
    )


def _hash_comment_start(lines: list[str], index: int) -> int | None:
    """``index`` if that line is a ``#`` comment, else ``None``."""
    return index if _COMMENT.match(lines[index]) else None


def _xml_comment_start(lines: list[str], index: int) -> int | None:
    """The first line of an XML comment that ends on line ``index`` and fills its lines.

    A one-line comment starts where it ends. A comment spanning lines is walked
    back to the line that opens it; ``None`` where line ``index`` does not end a
    comment, or where the comment shares a line with anything else.
    """
    line = lines[index]
    if _XML_COMMENT.match(line):
        return index
    if not line.rstrip().endswith("-->") or "<!--" in line:
        return None
    for opener in range(index - 1, -1, -1):
        text = lines[opener]
        if "-->" in text:
            return None
        if "<!--" in text:
            return opener if text.lstrip().startswith("<!--") else None
    return None


def _separate(
    lines: list[str],
    starts: set[int],
    indent_bound: bool,
    agrees: Callable[[str], bool],
    source: str,
    comment_start: Callable[[list[str], int], int | None] = _hash_comment_start,
    render: Callable[[list[str], list[int]], str] | None = None,
    insertion_points: Callable[[list[str], set[int]], set[int]] | None = None,
) -> str:
    """``lines`` with a blank line above each start, keeping only those ``agrees`` accepts.

    ``agrees`` re-parses a candidate text and reports whether it holds the
    source's data. The whole set is tried first; where it is refused, the set is
    halved until each refused insertion stands alone and is dropped, so one
    insertion that would change the data costs only itself. The kept set is
    checked once more as a whole, and the source is returned if even that fails.
    ``render`` joins the lines with the blank lines added; the default joins at
    line feeds. ``insertion_points`` maps the starts to the lines a blank line
    goes above; the default moves each above its leading comments and drops one
    where a blank line is already present.
    """
    render = render or _render
    if insertion_points is None:

        def insertion_points(lines: list[str], starts: set[int]) -> set[int]:
            return _insertion_points(lines, starts, indent_bound, comment_start)

    # Each check re-parses the whole text, so the halving is held to a fixed
    # number of them; once it is spent the source is returned unseparated.
    budget = _SEPARATION_PARSE_BUDGET

    def checked(text: str) -> bool:
        nonlocal budget
        if budget <= 0:
            raise _BudgetSpent
        budget -= 1
        return agrees(text)

    def accepted(candidates: list[int]) -> list[int]:
        if not candidates or checked(render(lines, candidates)):
            return candidates
        if len(candidates) == 1:
            return []
        middle = len(candidates) // 2
        return accepted(candidates[:middle]) + accepted(candidates[middle:])

    try:
        kept = accepted(sorted(insertion_points(lines, starts)))
        text = render(lines, kept)
        return text if checked(text) else source
    except _BudgetSpent:
        return source


class _BudgetSpent(Exception):
    """The separation pass spent its parse budget."""


def _insertion_points(
    lines: list[str],
    starts: set[int],
    indent_bound: bool,
    comment_start: Callable[[list[str], int], int | None],
) -> set[int]:
    """The line indices a blank line goes above, one for each line in ``starts``.

    The blank line goes above any comments immediately preceding the start, so
    a comment stays with what it describes. ``comment_start`` names the first
    line of a comment ending on a given line -- the line itself for a one-line
    comment, the line that opens it for one spanning lines. Where indentation is
    structure (``indent_bound``), only comments indented no deeper than the
    start count: a deeper ``#`` line belongs to the content above. No blank line
    is added at the top of the text or where one is already present.
    """
    targets: set[int] = set()
    for start in starts:
        depth = len(lines[start]) - len(lines[start].lstrip(" \t"))
        index = start
        while index > 0:
            opener = comment_start(lines, index - 1)
            if opener is None or (
                indent_bound and len(lines[opener]) - len(lines[opener].lstrip(" \t")) > depth
            ):
                break
            index = opener
        if index > 0 and lines[index - 1].strip():
            targets.add(index)
    return targets


def _render(lines: list[str], targets: list[int]) -> str:
    """``lines`` joined, with a blank line above each index in ``targets``."""
    targets_set = set(targets)
    out: list[str] = []
    for index, line in enumerate(lines):
        if index in targets_set:
            out.append("\r" if lines[index - 1].endswith("\r") else "")
        out.append(line)
    return "\n".join(out)


def _all_text(element: _Element) -> str:
    """The text of ``element`` and of every element inside it, in document order."""
    return "".join(item if isinstance(item, str) else _all_text(item) for item in element.content)


def _title(data: object, stem: str) -> str:
    """A top-level ``title``, ``name`` or ``info.title`` string, else ``stem``.

    For XML, the root's ``title`` attribute, else the text of its first
    ``<title>`` child -- including text inside markup within it -- with runs of
    whitespace collapsed.
    """
    if isinstance(data, _Element):
        attribute = dict(data.attributes).get("title", "")
        child = next((c for c in data.children if c.tag == "title"), None)
        for candidate in (attribute, " ".join(_all_text(child).split()) if child else ""):
            if candidate.strip():
                return candidate.strip()
        return stem
    if isinstance(data, JsonObject):
        # Preserve historical last-occurrence metadata precedence without a map.
        def last_member(container: JsonObject, name: str) -> object:
            return next((value for key, value in reversed(container.members) if key == name), None)

        info = last_member(data, "info")
        for candidate in (
            last_member(data, "title"),
            last_member(data, "name"),
            last_member(info, "title") if isinstance(info, JsonObject) else None,
        ):
            if (
                isinstance(candidate, str)
                and not isinstance(candidate, JsonNumber)
                and candidate.strip()
            ):
                from sage.source_adapters.json_lexical import string_evidence

                return string_evidence(candidate.strip())
        return stem
    if isinstance(data, dict):
        info = data.get("info")
        for candidate in (
            data.get("title"),
            data.get("name"),
            info.get("title") if isinstance(info, dict) else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return stem
