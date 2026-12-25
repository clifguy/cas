"""A PDF outline entry's text starts where the entry points."""

import io
import re

import pdfplumber
import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NullObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
)
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from sage.source_adapters.pdf_adapter import PdfAdapter
from tests.sage.test_adapters import requires_ocr
from tests.sage.test_pdf_authored_text import pdf

FIT = (NameObject("/Fit"),)


def _top(row, above=14):
    """The top of a row's heading, or its baseline when ``above`` is 0."""
    return 700 - 150 * row + above


def _at(x, y):
    values = (NullObject() if value is None else FloatObject(value) for value in (x, y))
    return (NameObject("/XYZ"), *values, NullObject())


def _area(left, bottom, right, top):
    return (NameObject("/FitR"), *(FloatObject(value) for value in (left, bottom, right, top)))


def _rows(pages=1):
    """Pages of four headings, each with three lines under it."""
    drawn = io.BytesIO()
    page = canvas.Canvas(drawn, pagesize=(612, 792))
    for number in range(pages):
        for row in range(4):
            page.setFont("Helvetica-Bold", 16)
            page.drawString(72, 700 - 150 * row, f"Head {number}{row}")
            page.setFont("Helvetica", 11)
            for line in range(3):
                page.drawString(72, 678 - 150 * row - 14 * line, f"body {number}{row} line {line}")
        page.showPage()
    page.save()
    return drawn


def _outline(writer, entries):
    """Give the file an outline of (title, page index, destination) entries."""
    root = DictionaryObject({NameObject("/Type"): NameObject("/Outlines")})
    parent = writer._add_object(root)
    items = []
    for title, page, place in entries:
        target = ArrayObject([writer.pages[page].indirect_reference, *place])
        item = DictionaryObject(
            {
                NameObject("/Title"): TextStringObject(title),
                NameObject("/Parent"): parent,
                NameObject("/Dest"): target,
            }
        )
        items.append(writer._add_object(item))
    for before, after in zip(items, items[1:], strict=False):
        before.get_object()[NameObject("/Next")] = after
        after.get_object()[NameObject("/Prev")] = before
    root[NameObject("/First")], root[NameObject("/Last")] = items[0], items[-1]
    root[NameObject("/Count")] = NumberObject(len(items))
    writer._root_object[NameObject("/Outlines")] = parent


async def _sections(tmp_path, drawn, entries, change=None):
    """Each entry's title with the rows its text is from; no text is lost or repeated."""
    writer = PdfWriter(clone_from=drawn)
    if change:
        change(writer.pages[0])
    _outline(writer, entries)
    writer.write(tmp_path / "a.pdf")
    result = await PdfAdapter().project(tmp_path / "a.pdf")
    given = result.preamble + "".join(heading.content for heading in result.headings)
    assert sorted("".join(given.split())) == sorted("".join(result.text.split()))
    assert "body 03 line 2" in result.text
    return {
        heading.text: sorted(set(re.findall(r"(?:Head|body) \d(\d)", heading.content)))
        for heading in result.headings
    }


def _crop(page):
    page.cropbox = RectangleObject((36, 36, 576, 756))


def _shift(page):
    page.add_transformation(Transformation().translate(100, 200))
    page.mediabox = page.cropbox = RectangleObject((100, 200, 712, 992))


def _turn(degrees, x=0, y=0, *, swapped=False):
    """Turn a page, with its text placed to read upright when it is shown.

    The page's corner lies at ``x``, ``y``. With ``swapped`` its box gives the
    upper corner first.
    """
    turned = {
        90: Transformation().rotate(90).translate(792, 0),
        180: Transformation().rotate(180).translate(612, 792),
        270: Transformation().rotate(-90).translate(0, 612),
        0: Transformation(),
    }[degrees]

    def change(page):
        page.add_transformation(turned.translate(x, y))
        width, height = (612, 792) if degrees in (0, 180) else (792, 612)
        box = (x, y, x + width, y + height)
        if swapped:
            box = box[2:] + box[:2]
        page[NameObject("/MediaBox")] = ArrayObject(FloatObject(value) for value in box)
        page[NameObject("/CropBox")] = page["/MediaBox"]
        page[NameObject("/Rotate")] = NumberObject(degrees)

    return change


@pytest.mark.parametrize(
    ("place", "change"),
    [
        (lambda row: _at(72, _top(row)), None),
        (lambda row: _at(72, _top(row, above=0)), None),
        (lambda row: _at(72, 798.4 - 150 * row), None),
        (lambda row: (NameObject("/FitH"), FloatObject(_top(row))), None),
        (lambda row: _at(72, _top(row)), _crop),
        (lambda row: _at(172, _top(row) + 200), _shift),
        (lambda row: _at(792 - _top(row), 72), _turn(90)),
        (lambda row: _at(540, 792 - _top(row)), _turn(180)),
        (lambda row: _at(_top(row), 540), _turn(270)),
        (lambda row: _at(892 - _top(row), 72), _turn(90, 100, 200)),
        (lambda row: _at(640, 992 - _top(row)), _turn(180, 100, 200)),
        (lambda row: _area(72, _top(row) - 60, 540, _top(row)), None),
        (lambda row: _area(72, 792 - _top(row), 540, 852 - _top(row)), _turn(180)),
        (lambda row: _area(_top(row) - 60, 72, _top(row), 540), _turn(270)),
        (lambda row: _at(72, _top(row)), _turn(0, swapped=True)),
        (lambda row: _at(792 - _top(row), 72), _turn(90, swapped=True)),
        (lambda row: _at(540, 792 - _top(row)), _turn(180, swapped=True)),
        (lambda row: _at(_top(row), 540), _turn(270, swapped=True)),
    ],
    ids=[
        "top",
        "baseline",
        "touching-the-line-above",
        "fit-width",
        "cropped",
        "shifted",
        "turned-90",
        "turned-180",
        "turned-270",
        "turned-90-and-shifted",
        "turned-180-and-shifted",
        "area",
        "area-turned-180",
        "area-turned-270",
        "corners-swapped",
        "corners-swapped-turned-90",
        "corners-swapped-turned-180",
        "corners-swapped-turned-270",
    ],
)
async def test_ad_330_entries_on_one_page_have_their_own_text(tmp_path, place, change):
    """AD-330: Entries on one page divide it at the places they point to."""
    entries = [(f"H{row}", 0, place(row)) for row in range(4)]
    sections = await _sections(tmp_path, _rows(), entries, change)
    assert sections == {f"H{row}": [str(row)] for row in range(4)}


_ROW = [(f"H{row}", 0, _at(72, _top(row))) for row in range(4)]


@pytest.mark.parametrize(
    ("entries", "sections"),
    [
        pytest.param(
            [_ROW[2], _ROW[0], _ROW[3], _ROW[1]],
            {"H2": ["2"], "H0": ["0"], "H3": ["3"], "H1": ["1"]},
            id="out-of-order",
        ),
        pytest.param(
            [_ROW[0], ("none", 0, FIT), _ROW[2]],
            {"H0": ["0", "1"], "none": [], "H2": ["2", "3"]},
            id="one-names-no-place",
        ),
        pytest.param(
            [_ROW[0], ("null", 0, _at(None, None)), _ROW[2]],
            {"H0": ["0", "1"], "null": [], "H2": ["2", "3"]},
            id="one-has-null-places",
        ),
        pytest.param(
            [("none", 0, FIT), _ROW[1], _ROW[2]],
            {"none": ["0"], "H1": ["1"], "H2": ["2", "3"]},
            id="the-first-names-no-place",
        ),
        pytest.param(
            [_ROW[0], ("same", 0, _at(72, _top(0))), _ROW[2]],
            {"H0": [], "same": ["0", "1"], "H2": ["2", "3"]},
            id="two-at-one-place",
        ),
        pytest.param(
            [("A", 0, _at(0, 0)), ("B", 0, _at(0, 0))],
            {"A": ["0", "1", "2", "3"], "B": []},
            id="all-at-the-corner",
        ),
        pytest.param([_ROW[1]], {"H1": ["1", "2", "3"]}, id="text-above-the-first-entry"),
    ],
)
async def test_ad_331_each_line_belongs_to_one_entry(tmp_path, entries, sections):
    """AD-331: Whatever the entries say, no line is lost, repeated or given to a wrong entry."""
    assert await _sections(tmp_path, _rows(), entries) == sections


async def test_ad_331_an_entry_ends_partway_down_a_later_page(tmp_path):
    """AD-331: An entry's text runs over the page break, up to the next entry in the text."""
    entries = [("B2", 1, _at(72, _top(2))), _ROW[1], ("B0", 1, _at(72, _top(0)))]
    sections = await _sections(tmp_path, _rows(2), entries)
    assert sections == {"B2": ["2", "3"], "H1": ["1", "2", "3"], "B0": ["0", "1"]}


async def test_ad_331_entries_past_the_pages_read_take_no_text(tmp_path):
    """AD-331: With every entry past the page limit, the text read has no heading over it."""
    writer = PdfWriter(clone_from=_rows(3))
    _outline(writer, [("A", 2, FIT), ("B", 2, _at(72, _top(1)))])
    writer.write(tmp_path / "a.pdf")
    result = await PdfAdapter().project(tmp_path / "a.pdf", {"max_pages": 2})
    assert result.headings == []
    assert "body 03 line 2" in result.text and "body 13 line 2" in result.text
    assert result.preamble == result.text


async def test_ad_331_columns_are_divided_straight_across(tmp_path):
    """AD-331: On a page of two columns the entries divide the lines, and lose none."""
    drawn = io.BytesIO()
    page = canvas.Canvas(drawn, pagesize=(612, 792))
    for column in (72, 340):
        for row in range(2):
            page.drawString(column, 700 - 100 * row, f"Part {column} {row}")
            page.drawString(column, 680 - 100 * row, f"words {column} {row}")
    page.save()
    writer = PdfWriter(clone_from=drawn)
    places = [("A", 72, 0), ("B", 72, 1), ("C", 340, 0), ("D", 340, 1)]
    _outline(writer, [(t, 0, _at(x, 712 - 100 * row)) for t, x, row in places])
    writer.write(tmp_path / "a.pdf")
    result = await PdfAdapter().project(tmp_path / "a.pdf")
    assert {heading.text: heading.content for heading in result.headings} == {
        "A": "",
        "B": "",
        "C": "Part 72 0 Part 340 0\nwords 72 0 words 340 0",
        "D": "Part 72 1 Part 340 1\nwords 72 1 words 340 1",
    }


def _fail(lines):
    raise RuntimeError("no geometry")


@pytest.mark.parametrize("answer", [_fail, lambda lines: lines[1:]], ids=["fails", "disagrees"])
async def test_ad_332_a_page_without_usable_places_keeps_its_text(tmp_path, monkeypatch, answer):
    """AD-332: Without places the entries start at the top of their pages, and the text is clean."""
    page = pdfplumber.page.Page
    read, find = page.extract_text, page.extract_text_lines
    monkeypatch.setattr(page, "extract_text", lambda self: "\x00(cid:65)" + read(self))
    monkeypatch.setattr(page, "extract_text_lines", lambda self, **how: answer(find(self, **how)))
    sections = await _sections(tmp_path, _rows(), _ROW)
    assert sections == {"H0": ["0", "1", "2", "3"], "H1": [], "H2": [], "H3": []}
    result = await PdfAdapter().project(tmp_path / "a.pdf")
    assert result.headings[0].content.startswith("AHead 00")
    assert "\x00" not in result.text
    assert result.projection_complete is not False


async def test_ad_332_a_blank_page_without_usable_places_is_not_reported(tmp_path, monkeypatch):
    """AD-332: Failing to place an entry says nothing about the page it points to."""

    def change(writer):
        _outline(writer, [("typed", 0, _at(72, 714)), ("blank", 1, _at(72, 714))])

    path = pdf(tmp_path / "a.pdf", "words", "blank", change=change)
    monkeypatch.setattr(pdfplumber.page.Page, "extract_text_lines", lambda self, **how: _fail([]))
    result = await PdfAdapter().project(path)
    assert [(h.text, h.content) for h in result.headings] == [("typed", "words"), ("blank", "")]
    assert result.projection_limitations == ()


async def test_ad_332_a_line_that_cleaning_empties_moves_no_place(tmp_path, monkeypatch):
    """AD-332: Lines are counted as they were drawn, not as they were cleaned."""
    page = pdfplumber.page.Page
    read = page.extract_text
    monkeypatch.setattr(
        page, "extract_text", lambda self: read(self).replace("body 00 line 1", "\x00")
    )
    sections = await _sections(tmp_path, _rows(), _ROW)
    assert sections == {f"H{row}": [str(row)] for row in range(4)}


@requires_ocr
async def test_ad_332_a_recognized_scan_is_divided_by_its_outline(tmp_path):
    """AD-332: The entries of a scan divide the text that recognition gave."""

    def change(writer):
        _outline(writer, [("S", 0, FIT), ("T", 1, FIT)])

    path = pdf(tmp_path / "a.pdf", "scan", "scan", change=change)
    assert len(PdfReader(path).outline) == 2
    result = await PdfAdapter().project(path)
    assert [heading.text for heading in result.headings] == ["S", "T"]
    assert all("SCANNED" in heading.content for heading in result.headings)


@requires_ocr
async def test_ad_332_entries_on_one_scanned_page_have_their_own_text(tmp_path):
    """AD-332: Recognized text has places too, so entries on one scanned page divide it."""
    image = Image.new("RGB", (1224, 1584), "white")
    for top, words in ((160, "FIRST PART"), (900, "SECOND PART")):
        ImageDraw.Draw(image).text((160, top), words, fill="black", font_size=60)
    drawn = io.BytesIO()
    page = canvas.Canvas(drawn, pagesize=(612, 792))
    page.drawImage(ImageReader(image), 0, 0, 612, 792)
    page.save()
    writer = PdfWriter(clone_from=drawn)
    _outline(writer, [("A", 0, _at(72, 720)), ("B", 0, _at(72, 350))])
    writer.write(tmp_path / "a.pdf")
    result = await PdfAdapter().project(tmp_path / "a.pdf")
    assert {heading.text: heading.content for heading in result.headings} == {
        "A": "FIRST PART",
        "B": "SECOND PART",
    }
