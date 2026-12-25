"""A Word document's authored text is read, or its absence is reported."""

import unicodedata

import docx
import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from sage.source_adapters import docx_adapter
from sage.source_adapters.docx_adapter import DocxAdapter

W = nsdecls("w")
_NAMESPACES = (
    f"{W} "
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" '
    'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
    'xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
    'xmlns:v="urn:schemas-microsoft-com:vml" '
    'xmlns:o="urn:schemas-microsoft-com:office:office"'
)
_PLACEHOLDER = "<w:showingPlcHdr/>"
_EQUATION = "<m:oMath><m:r><m:t>E=mc</m:t></m:r></m:oMath>"


def _run(content: str) -> str:
    return f"<w:r>{content}</w:r>"


def _text(words: str) -> str:
    return _run(f'<w:t xml:space="preserve">{words}</w:t>')


def _symbol(font: str, char: str) -> str:
    return _run(f'<w:sym w:font="{font}" w:char="{char}"/>')


def _para(words: str = "MARK") -> str:
    return f"<w:p>{_text(words)}</w:p>"


def _control(content: str, properties: str = "") -> str:
    return f"<w:sdt><w:sdtPr>{properties}</w:sdtPr><w:sdtContent>{content}</w:sdtContent></w:sdt>"


def _cell(content: str) -> str:
    return f"<w:tc>{content}</w:tc>"


def _row(content: str) -> str:
    return f"<w:tr>{content}</w:tr>"


def _table(content: str) -> str:
    return f"<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>{content}</w:tbl>"


def word_document(path, *blocks: str, setup=None):
    """Save a document whose body is ``blocks``, given as WordprocessingML."""
    document = docx.Document()
    end = document.element.body.sectPr
    for block in blocks:
        for element in parse_xml(f"<w:body {_NAMESPACES}>{block}</w:body>"):
            end.addprevious(element)
    if setup is not None:
        setup(document)
    document.save(path)
    return path


async def _project(tmp_path, *blocks: str, setup=None):
    return await DocxAdapter().project(word_document(tmp_path / "a.docx", *blocks, setup=setup))


@pytest.mark.parametrize(
    ("block", "line"),
    [
        pytest.param(_control(_para()), "MARK", id="block"),
        pytest.param(_control(_control(_para())), "MARK", id="nested"),
        pytest.param(
            f'<w:customXml w:element="x">{_para()}</w:customXml>', "MARK", id="custom-xml"
        ),
        pytest.param(_control(_table(_row(_cell(_para())))), "| MARK |", id="table"),
        pytest.param(_table(_control(_row(_cell(_para())))), "| MARK |", id="row"),
        pytest.param(
            _table(_row(_cell(_para("A")) + _control(_cell(_para())) + _cell(_para("B")))),
            "| A | MARK | B |",
            id="cell",
        ),
        pytest.param(
            _table(
                _row(
                    _cell(_para("A"))
                    + _control(_cell(_para("prompt")), _PLACEHOLDER)
                    + _cell(_para("B"))
                )
            ),
            "| A |  | B |",
            id="prompt-around-a-cell",
        ),
        pytest.param(_table(_row(_cell(_control(_para())))), "| MARK |", id="in-a-cell"),
        pytest.param(
            _table(
                _row(
                    _cell(
                        _para("A")
                        + _table(_row(_cell(_para())) + _row(_cell(_para("Z"))))
                        + "<w:p/>"
                    )
                    + _cell(_para("B"))
                )
            ),
            "| A MARK Z | B |",
            id="table-in-a-cell",
        ),
    ],
)
async def test_ad_311_text_is_read_whatever_wraps_it(tmp_path, block, line):
    """AD-311: Text in content controls, custom XML and nested tables is read in place."""
    result = await _project(tmp_path, _para("Before"), block, _para("After"))
    assert result.text == f"Before\n{line}\nAfter"
    assert result.projection_complete is not False
    assert result.projection_limitations == ()


@pytest.mark.parametrize(
    "properties",
    [
        pytest.param(_PLACEHOLDER, id="prompt"),
        pytest.param(
            '<w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj>',
            id="contents",
        ),
    ],
)
async def test_ad_312_prompts_and_the_generated_contents_stay_out(tmp_path, properties):
    """AD-312: A prompt and the generated contents list, title included, are left out."""
    left_out = _control(_para("Contents") + _para("Intro 1"), properties)
    result = await _project(tmp_path, left_out, _para("Body"))
    assert result.text == "Body"
    assert result.projection_complete is not False


async def test_ad_312_a_heading_in_a_content_control_is_a_heading(tmp_path):
    """AD-312: The content of a control is read as it would be outside it."""
    heading = f'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>{_text("Cover")}</w:p>'
    result = await _project(tmp_path, _control(heading + _para("Inside")), _para("After"))
    assert [(h.text, h.content) for h in result.headings] == [("Cover", "Inside\nAfter")]


def _box(content: str) -> str:
    return f"<w:txbxContent>{content}</w:txbxContent>"


async def test_ad_313_a_text_box_is_read_once(tmp_path):
    """AD-313: A text box stored in two copies follows its paragraph, once."""
    stored_twice = _run(
        '<mc:AlternateContent><mc:Choice Requires="wps">'
        f"<w:drawing>{_box(_para('newer'))}</w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict>{_box(_para('older'))}</w:pict></mc:Fallback></mc:AlternateContent>"
    )
    result = await _project(tmp_path, f"<w:p>{_text('Before')}{stored_twice}</w:p>", _para("After"))
    assert result.text == "Before\nnewer\nAfter"
    assert result.projection_complete is True


async def test_ad_313_a_text_box_in_the_older_format_is_read(tmp_path):
    """AD-313: The older copy is read where there is no newer one."""
    older = _run(f"<w:pict>{_box(_para())}</w:pict>")
    result = await _project(tmp_path, f"<w:p>{older}</w:p>")
    assert result.text == "MARK"
    assert result.projection_complete is True


@pytest.mark.parametrize("style", ["Heading1", "Normal"])
async def test_ad_313_what_a_paragraph_anchors_belongs_to_its_section(tmp_path, style):
    """AD-313, AD-314: Text boxes and notes are section content, which passages are made from."""
    note = _run('<w:footnoteReference w:id="2"/>')
    box = _run(f"<w:pict>{_box(_para('Boxed'))}</w:pict>")
    heading = '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
    first, second = (
        (_text("Cover") + note + box, "") if style == "Heading1" else (_text("Cover"), note + box)
    )
    result = await _project(
        tmp_path, f"{heading}{first}</w:p>", f"<w:p>{_text('Claim.')}{second}</w:p>", setup=_notes
    )
    anchored = ["[Note: The footnote.]", "Boxed"]
    content = [*anchored, "Claim."] if style == "Heading1" else ["Claim.", *anchored]
    assert [(h.text, h.content) for h in result.headings] == [("Cover", "\n".join(content))]


def _notes(document) -> None:
    for kind, tag in ((RT.FOOTNOTES, "footnote"), (RT.ENDNOTES, "endnote")):
        separator = _run("<w:separator/>")
        content = (
            f'<w:{tag}s {W}><w:{tag} w:type="separator" w:id="-1"><w:p>{separator}</w:p></w:{tag}>'
            f'<w:{tag} w:id="2"><w:p>{_run(f"<w:{tag}Ref/>")}{_text(f" The {tag}.")}</w:p>'
            f"</w:{tag}></w:{tag}s>"
        )
        _relate(document, kind, tag, content.encode())


def _relate(document, kind: str, tag: str, content: bytes) -> None:
    media_type = f"application/vnd.openxmlformats-officedocument.wordprocessingml.{tag}s+xml"
    part = Part(PackURI(f"/word/{tag}s.xml"), media_type, content, document.part.package)
    document.part.relate_to(part, kind)


async def test_ad_314_a_note_follows_the_paragraph_that_cites_it(tmp_path):
    """AD-314: A note is read once, after the first paragraph that cites it."""
    footnote = _run('<w:footnoteReference w:id="2"/>')
    endnote = _run('<w:endnoteReference w:id="2"/>')
    result = await _project(
        tmp_path,
        f"<w:p>{_text('Claim.')}{footnote}</w:p>",
        f"<w:p>{_text('Next')}{footnote}</w:p>",
        _table(_row(_cell(f"<w:p>{_text('Cell')}{endnote}</w:p>"))),
        setup=_notes,
    )
    assert result.text == ("Claim.\n[Note: The footnote.]\nNext\n| Cell [Note: The endnote.] |")
    assert result.projection_complete is True


@pytest.mark.parametrize(
    ("note", "text"),
    [
        pytest.param(_para("One.") + _para("Two."), "Claim.\n[Note: One. Two.]", id="paragraphs"),
        pytest.param(
            _table(_row(_cell(_para("A"))) + _row(_cell(_para("B")))),
            "Claim.\n[Note: | A | | B |]",
            id="table",
        ),
        pytest.param("<w:p/>", "Claim.", id="empty"),
    ],
)
async def test_ad_314_a_note_is_one_marked_line(tmp_path, note, text):
    """AD-314: However many paragraphs a note has, it is one line, and none when empty."""
    content = f'<w:footnotes {W}><w:footnote w:id="2">{note}</w:footnote></w:footnotes>'
    result = await _project(
        tmp_path,
        f"<w:p>{_text('Claim.')}{_run('<w:footnoteReference w:id="2"/>')}</w:p>",
        setup=lambda document: _relate(document, RT.FOOTNOTES, "footnote", content.encode()),
    )
    assert result.text == text
    assert result.projection_complete is not False


async def test_ad_314_an_equation_that_is_all_a_note_holds_is_reported(tmp_path):
    """AD-314: A note that gives no text is still looked at for what was not read."""
    content = (
        f'<w:footnotes {_NAMESPACES}><w:footnote w:id="2"><w:p>{_EQUATION}</w:p></w:footnote>'
        "</w:footnotes>"
    )
    result = await _project(
        tmp_path,
        f"<w:p>{_text('Claim.')}{_run('<w:footnoteReference w:id="2"/>')}</w:p>",
        setup=lambda document: _relate(document, RT.FOOTNOTES, "footnote", content.encode()),
    )
    assert result.text == "Claim."
    assert result.projection_limitations == ("equations_not_extracted",)


# One of each kind of content that is not read, with the limitation it is reported as.
UNREAD = {
    "equation": (f"<w:p>{_text('where ')}{_EQUATION}</w:p>", "equations_not_extracted"),
    "equation-in-a-cell": (
        _table(_row(_cell(f"<w:p>{_EQUATION}</w:p>"))),
        "equations_not_extracted",
    ),
    "chart": (f"<w:p>{_run('<w:drawing><c:chart/></w:drawing>')}</w:p>", "charts_not_extracted"),
    "diagram": (
        f"<w:p>{_run('<w:drawing><dgm:relIds/></w:drawing>')}</w:p>",
        "diagrams_not_extracted",
    ),
    "embedded": (
        f"<w:p>{_run('<w:object><o:OLEObject/></w:object>')}</w:p>",
        "embedded_objects_not_extracted",
    ),
    "imported": ("<w:altChunk/>", "imported_documents_not_extracted"),
    "drop-down": (
        "<w:p>"
        + _run(
            '<w:fldChar w:fldCharType="begin"><w:ffData><w:ddList>'
            '<w:listEntry w:val="Yes"/></w:ddList></w:ffData></w:fldChar>'
        )
        + "</w:p>",
        "form_values_not_extracted",
    ),
    "ruby": (
        "<w:p>"
        + _run(f"<w:ruby><w:rt>{_text('a')}</w:rt><w:rubyBase>{_text('b')}</w:rubyBase></w:ruby>")
        + "</w:p>",
        "other_text_not_extracted",
    ),
    "symbol": (
        f"<w:p>{_text('see ')}{_symbol('Webdings', 'F04A')}</w:p>",
        "symbols_not_extracted",
    ),
    "older-word-art": (
        f"<w:p>{_run('<w:pict><v:shape><v:textpath string="Sale"/></v:shape></w:pict>')}</w:p>",
        "other_text_not_extracted",
    ),
}


@pytest.mark.parametrize("kind", UNREAD)
async def test_ad_315_content_that_is_not_read_is_reported(tmp_path, kind):
    """AD-315: Each kind of unread content is named, alone."""
    block, limitation = UNREAD[kind]
    result = await _project(tmp_path, block)
    assert result.projection_complete is False
    assert result.projection_limitations == (limitation,)


async def test_ad_315_comments_are_reported(tmp_path):
    """AD-315: A document with comments names them."""

    def comment(document):
        paragraph = document.add_paragraph("Reviewed words")
        document.add_comment(paragraph.runs, text="Why?", author="R", initials="R")

    result = await _project(tmp_path, setup=comment)
    assert result.projection_limitations == ("comments_not_extracted",)


async def test_ad_315_what_a_rule_leaves_out_is_not_reported(tmp_path):
    """AD-315: Deleted and moved text, prompts and pictures leave the document complete."""
    result = await _project(
        tmp_path,
        f'<w:p>{_text("Kept")}<w:del w:id="1" w:author="A">{_text("deleted")}</w:del>'
        f'<w:moveFrom w:id="2" w:author="A">{_text("moved")}</w:moveFrom></w:p>',
        f"<w:p>{_control(_text('prompt'), _PLACEHOLDER)}</w:p>",
        f"<w:p>{_run('<w:drawing/>')}</w:p>",
        f"<w:p>{_run('<w:pict><v:shapetype><v:textpath on="t"/></v:shapetype></w:pict>')}</w:p>",
    )
    assert result.text == "Kept"
    assert result.projection_complete is not False


async def test_ad_315_contents_entries_are_not_reported(tmp_path):
    """AD-315: An entry of a generated contents list, known by its style, is left out by rule."""

    def contents(document) -> None:
        document.styles.add_style("toc 1", 1)
        document.add_paragraph("Intro 1", style="toc 1")

    result = await _project(tmp_path, _para("Body"), setup=contents)
    assert result.text == "Body"
    assert result.projection_limitations == ()


@pytest.mark.parametrize("place", ["header", "footer"])
@pytest.mark.parametrize("kind", ["chart", "diagram", "embedded", "drop-down"])
async def test_ad_315_a_header_or_footer_is_looked_at_too(tmp_path, kind, place):
    """AD-315: Unread content is named wherever in the document it stands."""
    block, limitation = UNREAD[kind]
    content = block.removeprefix("<w:p>").removesuffix("</w:p>")
    result = await _project(tmp_path, _para("Body"), setup=_header(content, place=place))
    assert result.projection_complete is False
    assert result.projection_limitations == (limitation,)


def _header(*pieces: str, place: str = "header"):
    """A header of plain runs, computed fields ("@NAME") and WordprocessingML ("<...")."""

    def setup(document) -> None:
        header = getattr(document.sections[0], place)
        header.is_linked_to_previous = False
        paragraph = header.paragraphs[0]._p
        for piece in pieces:
            if piece.startswith("@"):
                content = (
                    _run('<w:fldChar w:fldCharType="begin"/>')
                    + _run(f"<w:instrText> {piece[1:]} </w:instrText>")
                    + _run('<w:fldChar w:fldCharType="separate"/>')
                    + _text("3")
                    + _run('<w:fldChar w:fldCharType="end"/>')
                )
            else:
                content = piece if piece.startswith("<") else _text(piece)
            for run in parse_xml(f"<w:p {_NAMESPACES}>{content}</w:p>"):
                paragraph.append(run)

    return setup


@pytest.mark.parametrize(
    ("pieces", "reported"),
    [
        pytest.param(("Secret",), True, id="own-words"),
        pytest.param(("Secret ", "@PAGE"), True, id="own-words-and-a-page-number"),
        pytest.param(("bod",), True, id="part-of-a-word-of-the-body"),
        pytest.param(("Page ", "@PAGE", " of ", "@NUMPAGES"), False, id="page-number"),
        pytest.param(("- ", "@PAGE", " -"), False, id="page-number-between-dashes"),
        pytest.param(("@STYLEREF Title",), False, id="computed"),
        pytest.param(("body",), False, id="words-of-the-body"),
        pytest.param((), False, id="empty"),
    ],
)
async def test_ad_316_a_header_is_reported_for_words_of_its_own(tmp_path, pieces, reported):
    """AD-316: A header is reported only when it holds words the text does not."""
    result = await _project(tmp_path, _para("The body text"), setup=_header(*pieces))
    assert result.text == "The body text"
    expected = ("headers_and_footers_not_extracted",) if reported else ()
    assert result.projection_limitations == expected


_TAB = "<w:r><w:tab/></w:r>"
_ALIGNMENT_TAB = '<w:r><w:ptab w:relativeTo="margin" w:alignment="right" w:leader="none"/></w:r>'


def _header_box(newer: str, older: str) -> str:
    return _run(
        f'<mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>{_box(newer)}</w:drawing>'
        f"</mc:Choice><mc:Fallback><w:pict>{_box(older)}</w:pict></mc:Fallback>"
        "</mc:AlternateContent>"
    )


@pytest.mark.parametrize(
    ("pieces", "reported"),
    [
        pytest.param(("body", _TAB, "Secret"), True, id="tab-own"),
        pytest.param(("Secret", _TAB, "body"), True, id="own-tab"),
        pytest.param(("body", _header_box(_para("Secret"), _para("body"))), True, id="box-own"),
        pytest.param(("The body", _run("<w:br/>"), "text"), False, id="break-known"),
        pytest.param(("text", _run("<w:br/>"), "The"), True, id="break-does-not-divide"),
        pytest.param(("The", _TAB, "text"), False, id="tab-known"),
        pytest.param(("The", _ALIGNMENT_TAB, "text"), False, id="ptab-known"),
        pytest.param(("body", _TAB, "Page ", "@PAGE"), False, id="tab-page"),
        pytest.param(
            ("body", _header_box(_para("The") + _para("text"), _para("older"))),
            False,
            id="box-known",
        ),
        pytest.param(
            ("body", f'<w:moveFrom w:id="1" w:author="A">{_text("Secret")}</w:moveFrom>'),
            False,
            id="moved",
        ),
        pytest.param(
            ("body", f'<w:del w:id="1" w:author="A">{_text("Secret")}</w:del>'),
            False,
            id="deleted",
        ),
        pytest.param(
            ("body ", f'<w:fldSimple w:instr=" STYLEREF Title ">{_text("Secret")}</w:fldSimple>'),
            False,
            id="computed-in-one-element",
        ),
    ],
)
async def test_ad_316_a_header_is_compared_part_by_part(tmp_path, pieces, reported):
    """AD-316: Each piece between tabs, and each paragraph of a text box, stands by itself."""
    result = await _project(tmp_path, _para("The body text"), setup=_header(*pieces))
    expected = ("headers_and_footers_not_extracted",) if reported else ()
    assert result.projection_limitations == expected


async def test_ad_316_a_footer_is_compared_as_a_header_is(tmp_path):
    """AD-316: Words of its own in a footer are reported."""
    result = await _project(tmp_path, _para("Body"), setup=_header("Secret", place="footer"))
    assert result.projection_limitations == ("headers_and_footers_not_extracted",)


async def test_ad_317_a_damaged_notes_part_is_reported(tmp_path):
    """AD-317: A notes part that does not parse is reported and the body stands."""
    result = await _project(
        tmp_path,
        _para("Body"),
        setup=lambda document: _relate(document, RT.FOOTNOTES, "footnote", b"<w:footnotes"),
    )
    assert result.text == "Body"
    assert result.projection_limitations == ("other_text_not_extracted",)


@pytest.mark.parametrize(
    ("font", "char", "shown"),
    [
        ("Symbol", "F06D", "\u03bc"),
        ("Symbol", "006D", "\u03bc"),
        ("symbol", "f0b3", "\u2265"),
        ("Symbol", "F0B0", "\u00b0"),
        ("Symbol", "F020", " "),
        ("Symbol", "F07E", "\u223c"),
        ("Symbol", "F0A0", "\u20ac"),
        ("Symbol", "F0FE", "\u23ad"),
        ("Wingdings", "F0FE", "\u2611"),
        ("Wingdings", "F0E0", "\u2192"),
        ("Times New Roman", "2014", "\u2014"),
        ("Arial", "00B5", "\u00b5"),
        ("Lucida Sans Unicode", "2212", "\u2212"),
        ("Lucida Sans Unicode", "0100", "\u0100"),
    ],
)
async def test_ad_333_a_symbol_is_read_as_the_character_it_shows(tmp_path, font, char, shown):
    """AD-333: A symbol stands in the text where the document shows it."""
    block = f"<w:p>{_text('dose 5 ')}{_symbol(font, char)}{_text('g daily')}</w:p>"
    result = await _project(tmp_path, block, _table(_row(_cell(block))))
    line = f"dose 5 {shown}g daily"
    assert result.text.splitlines()[0] == line
    assert f"| {line} |" in result.text
    assert result.projection_limitations == ()
    assert result.projection_complete is not False


@pytest.mark.parametrize(
    ("font", "char"),
    [
        ("Symbol", "F0F0"),
        ("Wingdings", "F021"),
        ("Wingdings 2", "0050"),
        ("Webdings", "F061"),
        ("ZapfDingbats", "0034"),
        ("SymbolMT", "006D"),
        ("SymbolMT", "00B3"),
        ("SymbolMT", "00FF"),
        ("Euclid Symbol", "006D"),
        ("Monotype Sorts", "006E"),
        ("", "0041"),
        ("MT Extra", "006C"),
        ("House Icons", "F041"),
        ("Arial", "0007"),
        ("Arial", "D800"),
        ("Arial", "FFFE"),
        ("Arial", "110000"),
        ("Arial", "-41"),
        ("Arial", "zz"),
        ("Arial", ""),
    ],
)
async def test_ad_334_a_symbol_with_no_known_character_is_reported(tmp_path, font, char):
    """AD-334: Rivals: dropping it in silence; reading the code as a letter."""
    result = await _project(tmp_path, f"<w:p>{_text('a')}{_symbol(font, char)}{_text('b')}</w:p>")
    assert result.text == "ab"
    assert result.projection_limitations == ("symbols_not_extracted",)


def test_ad_333_the_symbol_font_agrees_with_adobes_encoding():
    """AD-333: Every code, against another library's table.

    That table gives Adobe's private codes for the pieces of tall brackets and
    the second set of marks, which Unicode has since named, and its older
    choices for Delta, Omega and the angle brackets.
    """
    from pypdf._codecs.symbol import _symbol_encoding

    named = {0x44: "\u0394", 0x57: "\u03a9", 0xE1: "\u27e8", 0xF1: "\u27e9"}
    named |= {0xBD: "\u23d0", 0xBE: "\u23af", 0xF4: "\u23ae"}
    named |= dict(zip((0xD2, 0xD3, 0xD4, 0xE2, 0xE3, 0xE4), "\u00ae\u00a9\u2122" * 2, strict=True))
    named |= {code: chr(0x239B + code - 0xE6) for code in range(0xE6, 0xE9)}
    named |= {code: chr(0x239E + code - 0xF6) for code in range(0xF6, 0xF9)}
    named |= {code: chr(0x23A1 + code - 0xE9) for code in range(0xE9, 0xEC)}
    named |= {code: chr(0x23A4 + code - 0xF9) for code in range(0xF9, 0xFC)}
    named |= {code: chr(0x23A7 + code - 0xEC) for code in range(0xEC, 0xF0)}
    named |= {code: chr(0x23AB + code - 0xFC) for code in range(0xFC, 0xFF)}
    unused = {0x60, 0xF0, 0xFF, *range(0x7F, 0xA0)}
    expected = {
        code: named.get(code, _symbol_encoding[code])
        for code in range(0x20, 0x100)
        if code not in unused
    }
    assert expected == docx_adapter._SYMBOL_FONT


def test_ad_333_the_wingdings_marks_are_the_ones_named():
    """AD-333: Every mark, by its Unicode name."""
    assert {
        code: unicodedata.name(mark) for code, mark in docx_adapter._WINGDINGS_FONT.items()
    } == {
        0x20: "SPACE",
        0x6C: "BLACK CIRCLE",
        0x6E: "BLACK SQUARE",
        0x6F: "WHITE SQUARE",
        0xA7: "BLACK SMALL SQUARE",
        0xA8: "WHITE MEDIUM SQUARE",
        0xDF: "LEFTWARDS ARROW",
        0xE0: "RIGHTWARDS ARROW",
        0xE1: "UPWARDS ARROW",
        0xE2: "DOWNWARDS ARROW",
        0xFB: "BALLOT X",
        0xFC: "CHECK MARK",
        0xFD: "BALLOT BOX WITH X",
        0xFE: "BALLOT BOX WITH CHECK",
    }


async def test_ad_334_a_deleted_symbol_is_not_reported(tmp_path):
    """AD-334: What a tracked deletion removed is left out by rule."""
    gone = _symbol("Webdings", "F04A")
    result = await _project(
        tmp_path, f'<w:p>{_text("Kept")}<w:del w:id="1" w:author="A">{gone}</w:del></w:p>'
    )
    assert (result.text, result.projection_limitations) == ("Kept", ())


@pytest.mark.parametrize(
    ("body", "char", "limitations"),
    [
        ("5 \u03bcg", "F06D", ()),
        ("5 g", "F06D", ("headers_and_footers_not_extracted",)),
        ("5 g", "F0F0", ("symbols_not_extracted",)),
    ],
    ids=["repeated", "own", "unknown"],
)
async def test_ad_335_a_header_is_compared_with_its_symbols(tmp_path, body, char, limitations):
    """AD-335: Rival: reading "5 g" in the header, which the body then seems to repeat."""

    def header(document):
        paragraph = document.sections[0].header.paragraphs[0]._p
        for xml in (_text("5 "), _symbol("Symbol", char), _text("g")):
            paragraph.append(parse_xml(xml.replace("<w:r>", f"<w:r {W}>", 1)))

    result = await _project(tmp_path, _para(body), setup=header)
    assert result.projection_limitations == limitations
