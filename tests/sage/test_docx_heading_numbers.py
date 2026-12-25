"""A Word heading carries the number Word shows for it."""

from dataclasses import dataclass, field

import docx
import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from sage.source_adapters.docx_adapter import DocxAdapter
from tests.sage.test_docx_authored_text import (
    _box,
    _control,
    _para,
    _relate,
    _row,
    _run,
    _table,
    _text,
)

W = nsdecls("w")
ONE, TWO = "Heading 1", "Heading 2"
_START_AT_5 = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="5"/></w:lvlOverride>'


def _level(ilvl: int, text: str, *, style: str = "", extra: str = "", form: str = "decimal") -> str:
    linked = f'<w:pStyle w:val="{style}"/>' if style else ""
    return (
        f'<w:lvl w:ilvl="{ilvl}"><w:start w:val="1"/><w:numFmt w:val="{form}"/>'
        f'{extra}{linked}<w:lvlText w:val="{text}"/></w:lvl>'
    )


# A level is tied to each heading style, so a style that names only the list
# still has a level.
_LINKED = _level(0, "%1", style="Heading1") + _level(1, "%1.%2", style="Heading2")


@dataclass
class _Case:
    # Each paragraph: its text, its style, and the list settings on it, if any,
    # as (numId, level); None leaves a setting out.
    paragraphs: list[tuple]
    headings: list[str]
    # The list settings of a style, in the same form.
    styles: dict[str, tuple] = field(default_factory=dict)
    # Instances of the one definition: numId -> overrides.
    instances: dict[int, str] = field(default_factory=lambda: {50: ""})
    levels: str = _LINKED
    # A style and the one it is based on, by name.
    based_on: dict[str, str] = field(default_factory=dict)


CASES = {
    "on-the-style": _Case(
        [("A", ONE), ("B", TWO), ("C", TWO), ("D", ONE), ("E", TWO)],
        ["1 A", "1.1 B", "1.2 C", "2 D", "2.1 E"],
        styles={ONE: (50, None), TWO: (50, None)},
    ),
    "on-style-and-paragraph": _Case(
        [("A", ONE), ("B", ONE, 50, 0), ("C", ONE), ("D", TWO, 50, 1), ("E", TWO)],
        ["1 A", "2 B", "3 C", "3.1 D", "3.2 E"],
        styles={ONE: (50, None), TWO: (50, 1)},
    ),
    "start-override": _Case(
        [("A", ONE, 50, 0), ("B", ONE, 51, 0), ("C", ONE, 51, 0)],
        ["1 A", "5 B", "6 C"],
        instances={50: "", 51: _START_AT_5},
    ),
    "instances-share-a-count": _Case(
        [("A", ONE, 50, 0), ("B", ONE, 51, 0), ("C", ONE, 50, 0)],
        ["1 A", "2 B", "3 C"],
        instances={50: "", 51: ""},
    ),
    "turned-off-on-the-paragraph": _Case(
        [("A", ONE), ("B", ONE, 0, 0), ("C", ONE)],
        ["1 A", "B", "2 C"],
        styles={ONE: (50, None)},
    ),
    "body-paragraphs-count": _Case(
        [("A", ONE), ("x", "Normal", 50, 0), ("C", ONE)],
        ["1 A", "3 C"],
        styles={ONE: (50, None)},
    ),
    "level-on-the-paragraph-alone": _Case(
        [("A", ONE), ("B", ONE, None, 1)],
        ["1 A", "1.1 B"],
        styles={ONE: (50, None)},
    ),
    # Heading 2 is based on Heading 1, so its chain holds a style tied to the
    # level above its own.
    "based-on-the-level-above": _Case(
        [("A", ONE), ("B", TWO), ("C", TWO), ("D", ONE)],
        ["1 A", "1.1 B", "1.2 C", "2 D"],
        styles={ONE: (50, None), TWO: (None, 1)},
        based_on={TWO: ONE},
    ),
    "based-on-a-tied-style": _Case(
        [("A", ONE), ("B", TWO), ("C", TWO), ("D", ONE)],
        ["1 A", "1.1 B", "1.2 C", "2 D"],
        styles={ONE: (50, None), TWO: (None, 1)},
        based_on={TWO: ONE},
        levels=_level(0, "%1", style="Heading1") + _level(1, "%1.%2"),
    ),
    "no-level-on-the-paragraph": _Case(
        [("A", ONE, 50, None), ("B", TWO, 50, None)],
        ["1 A", "1.1 B"],
        styles={TWO: (None, 1)},
        based_on={TWO: ONE},
        levels=_level(0, "%1") + _level(1, "%1.%2"),
    ),
    "empty-heading": _Case(
        [("A", ONE), ("", ONE), ("B", ONE)],
        ["1 A", "3 B"],
        styles={ONE: (50, None)},
    ),
    "level-restarts-after-none": _Case(
        [("A", ONE, 50, 0), ("B", TWO, 50, 1), ("C", ONE, 50, 0), ("D", TWO, 50, 1)],
        ["1 A", "1.1 B", "2 C", "2.2 D"],
        levels=_level(0, "%1") + _level(1, "%1.%2", extra='<w:lvlRestart w:val="0"/>'),
    ),
    "legal": _Case(
        [("A", ONE, 50, 0), ("B", TWO, 50, 1)],
        ["I A", "1.1 B"],
        levels=_level(0, "%1", form="upperRoman") + _level(1, "%1.%2", extra="<w:isLgl/>"),
    ),
    "two-digits": _Case([("A", ONE, 50, 0)], ["01 A"], levels=_level(0, "%1", form="decimalZero")),
    "bullet": _Case([("A", ONE, 50, 0)], ["A"], levels=_level(0, "o", form="bullet")),
    "lower-level-first": _Case(
        [("A", TWO, 50, 1), ("B", ONE, 50, 0), ("C", TWO, 50, 1)],
        ["1.1 A", "1 B", "1.1 C"],
    ),
}


def _set_list(element, num_id: int | None, ilvl: int | None) -> None:
    level = f'<w:ilvl w:val="{ilvl}"/>' if ilvl is not None else ""
    instance = f'<w:numId w:val="{num_id}"/>' if num_id is not None else ""
    element.get_or_add_pPr().append(parse_xml(f"<w:numPr {W}>{level}{instance}</w:numPr>"))


def _define(document, instances: dict[int, str], levels: str) -> None:
    root = document.part.numbering_part.numbering_definitions._numbering
    root.insert(0, parse_xml(f'<w:abstractNum {W} w:abstractNumId="100">{levels}</w:abstractNum>'))
    for num_id, overrides in instances.items():
        root.append(
            parse_xml(
                f'<w:num {W} w:numId="{num_id}"><w:abstractNumId w:val="100"/>{overrides}</w:num>'
            )
        )


@pytest.mark.parametrize("name", CASES)
async def test_ad_320_a_heading_has_the_number_word_shows(tmp_path, name):
    """AD-320: A heading's number follows its list, wherever the list is set."""
    case = CASES[name]
    document = docx.Document()
    _define(document, case.instances, case.levels)
    for style, settings in case.styles.items():
        _set_list(document.styles[style].element, *settings)
    for style, base in case.based_on.items():
        document.styles[style].base_style = document.styles[base]
    for text, style, *settings in case.paragraphs:
        paragraph = document.add_paragraph(text, style=style)
        if settings:
            _set_list(paragraph._p, *settings)
    document.save(tmp_path / "a.docx")
    result = await DocxAdapter().project(tmp_path / "a.docx")
    assert [heading.text for heading in result.headings] == case.headings


async def test_ad_320_a_style_has_the_list_of_the_style_it_is_based_on(tmp_path):
    """AD-320: The list is found through the chain of styles."""
    document = docx.Document()
    _define(document, {50: ""}, _LINKED)
    _set_list(document.styles[ONE].element, 50, None)
    document.styles.add_style("Chapter", 1).base_style = document.styles[ONE]
    for text, style in (("A", "Chapter"), ("B", ONE)):
        document.add_paragraph(text, style=style)
    document.save(tmp_path / "a.docx")
    config = {"heading_style_map": {"Chapter": 1}}
    result = await DocxAdapter().project(tmp_path / "a.docx", config)
    assert [heading.text for heading in result.headings] == ["1 A", "2 B"]


async def test_ad_320_a_list_defined_by_a_list_style(tmp_path):
    """AD-320: A definition that names a list style counts on that style's definition."""
    document = docx.Document()
    _define(document, {50: ""}, _LINKED)
    root = document.part.numbering_part.numbering_definitions._numbering
    link = '<w:numStyleLink w:val="Outline"/>'
    root.insert(0, parse_xml(f'<w:abstractNum {W} w:abstractNumId="101">{link}</w:abstractNum>'))
    root.append(
        parse_xml(f'<w:num {W} w:numId="51"><w:abstractNumId w:val="101"/></w:num>'),
    )
    document.styles.element.append(
        parse_xml(
            f'<w:style {W} w:type="numbering" w:styleId="Outline"><w:name w:val="Outline"/>'
            '<w:pPr><w:numPr><w:numId w:val="50"/></w:numPr></w:pPr></w:style>'
        )
    )
    for text, num_id in (("A", 50), ("B", 51)):
        _set_list(document.add_paragraph(text, style=ONE)._p, num_id, 0)
    document.save(tmp_path / "a.docx")
    result = await DocxAdapter().project(tmp_path / "a.docx")
    assert [heading.text for heading in result.headings] == ["1 A", "2 B"]


async def test_ad_321_numbered_paragraphs_in_cells_and_controls_count(tmp_path):
    """AD-321: A numbered paragraph advances its list wherever it stands."""
    document = docx.Document()
    _define(document, {50: ""}, _LINKED)
    numbered = _para("x").replace(
        "<w:p>", '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="50"/></w:numPr></w:pPr>'
    )
    for part in ("A", _table(_row(f"<w:tc>{numbered}</w:tc>")), _control(numbered), "B"):
        if part.startswith("<"):
            content = parse_xml(f"<w:body {W}>{part}</w:body>")[0]
            document.element.body.sectPr.addprevious(content)
        else:
            _set_list(document.add_paragraph(part, style=ONE)._p, 50, 0)
    document.save(tmp_path / "a.docx")
    result = await DocxAdapter().project(tmp_path / "a.docx")
    assert [heading.text for heading in result.headings] == ["1 A", "4 B"]
    assert result.text == "1 A\n| x |\nx\n4 B"


async def test_ad_321_numbered_paragraphs_in_text_boxes_and_notes_count(tmp_path):
    """AD-321: A numbered paragraph a paragraph anchors is counted where it is read."""
    numbered = _para("x").replace(
        "<w:p>", '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="50"/></w:numPr></w:pPr>'
    )
    document = docx.Document()
    _define(document, {50: ""}, _LINKED)
    note = f'<w:footnotes {W}><w:footnote w:id="2">{numbered}</w:footnote></w:footnotes>'
    _relate(document, RT.FOOTNOTES, "footnote", note.encode())
    _set_list(document.add_paragraph("A", style=ONE)._p, 50, 0)
    for anchored in (
        _run(f"<w:pict>{_box(numbered)}</w:pict>"),
        _run('<w:footnoteReference w:id="2"/>'),
    ):
        paragraph = parse_xml(f"<w:p {W}>{_text('Body')}{anchored}</w:p>")
        document.element.body.sectPr.addprevious(paragraph)
        _set_list(document.add_paragraph("B", style=ONE)._p, 50, 0)
    document.save(tmp_path / "a.docx")
    result = await DocxAdapter().project(tmp_path / "a.docx")
    assert [heading.text for heading in result.headings] == ["1 A", "3 B", "5 B"]
