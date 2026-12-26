"""Text a PDF holds outside what was read from it is reported."""

import io

import pdfplumber
import pytest
from PIL import Image, ImageDraw
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    RectangleObject,
    StreamObject,
    TextStringObject,
)
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from sage.source_adapters import pdf_adapter
from sage.source_adapters.pdf_adapter import PdfAdapter
from tests.sage.test_adapters import requires_ocr


def _scan() -> ImageReader:
    image = Image.new("RGB", (1200, 1600), "white")
    ImageDraw.Draw(image).text((80, 100), "SCANNED WORDS", fill="black", font_size=60)
    return ImageReader(image)


def pdf(path, *pages, change=None):
    """A PDF with one page for each name: scan, curves, rules, blank, or words to type."""
    drawn = io.BytesIO()
    page = canvas.Canvas(drawn, pagesize=(612, 792))
    scan = _scan() if "scan" in pages else None
    for name in pages:
        if name == "scan":
            page.drawImage(scan, 0, 0, 612, 792)
        elif name == "curves":
            page.circle(100, 100, 20)
        elif name == "rules":
            page.setFillGray(1)
            page.rect(0, 0, 612, 792, fill=1, stroke=0)
            page.line(10, 10, 500, 10)
        elif name != "blank":
            page.drawString(72, 700, name)
        page.showPage()
    page.save()
    writer = PdfWriter(clone_from=drawn)
    if change:
        change(writer)
    writer.write(path)
    return path


@pytest.fixture
def no_recognized_text(monkeypatch):
    """Recognition runs and finds nothing, whether or not the tool is installed."""

    def no_text(*args):
        return pdf_adapter._Extraction([], [], None, 0, [], set())

    monkeypatch.setattr(pdf_adapter, "_ocr_and_extract", no_text)


async def _limitations(path, config=None):
    result = await PdfAdapter().project(path, config)
    assert (result.projection_complete is False) is bool(result.projection_limitations)
    return list(result.projection_limitations)


@pytest.mark.parametrize(
    ("pages", "limitations"),
    [
        (("typed", "scan"), ["pages_without_text: 2"]),
        (("typed", "curves"), ["pages_without_text: 2"]),
        (("typed", "scan", "scan", "typed", "scan"), ["pages_without_text: 2-3, 5"]),
        (("typed", "blank", "rules", "typed"), []),
    ],
)
async def test_ad_326_a_page_that_gave_no_text_is_named(
    tmp_path, pages, limitations, no_recognized_text
):
    """AD-326: A page with an image or curves and no text is named; a blank one is not."""

    assert await _limitations(pdf(tmp_path / "a.pdf", *pages)) == limitations


async def test_ad_326_a_page_whose_reading_fails_is_named(
    tmp_path, monkeypatch, no_recognized_text
):
    """AD-326: A page that cannot be read is named, and the others are read."""
    read = pdfplumber.page.Page.extract_text

    def failing(page, *args, **kwargs):
        if page.page_number == 2:
            raise RuntimeError("cannot be read")
        return read(page, *args, **kwargs)

    monkeypatch.setattr(pdfplumber.page.Page, "extract_text", failing)
    result = await PdfAdapter().project(pdf(tmp_path / "a.pdf", "one", "two", "three"))
    assert result.text == "one\n\nthree"
    assert result.projection_limitations == ("pages_without_text: 2",)


async def test_ad_326_a_page_whose_stream_is_damaged_is_named(tmp_path, no_recognized_text):
    """AD-326: A page whose content does not decode is not taken for a blank one."""

    def damage(writer):
        stream = StreamObject()
        stream._data = b"not compressed"
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
        writer.pages[1][NameObject("/Contents")] = writer._add_object(stream)

    path = pdf(tmp_path / "a.pdf", "one", "two", change=damage)
    assert await _limitations(path) == ["pages_without_text: 2"]


@requires_ocr
async def test_ad_326_pages_whose_recognition_ran_out_of_time_are_named(tmp_path, monkeypatch):
    """AD-326: Pages that recognition gave nothing for are named."""
    monkeypatch.setattr(pdf_adapter, "_OCR_TESSERACT_TIMEOUT_SECONDS", 0.01)
    assert await _limitations(pdf(tmp_path / "a.pdf", "scan", "scan")) == [
        "pages_without_text: 1-2"
    ]


@requires_ocr
async def test_ad_326_pages_that_recognition_read_are_not_named(tmp_path):
    """AD-326: A scan that was read is complete, its blank page included."""
    result = await PdfAdapter().project(pdf(tmp_path / "a.pdf", "scan", "blank"))
    assert "SCANNED" in result.text
    assert result.projection_complete is not False


async def test_ad_326_the_source_says_which_pages_hold_something(tmp_path, monkeypatch):
    """AD-326: Recognition can turn a blank page into an image of one, which is not named."""

    def recognized(path, page_limit):
        return pdf_adapter._Extraction(["words", "", ""], [], None, 3, [2, 3], set())

    monkeypatch.setattr(pdf_adapter, "_ocr_and_extract", recognized)
    path = pdf(tmp_path / "a.pdf", "scan", "blank", "scan")
    assert await _limitations(path) == ["pages_without_text: 3"]


async def test_ad_326_pages_past_the_limit_are_reported(tmp_path):
    """AD-326: Pages past max_pages are reported, and not read for anything else."""
    path = pdf(tmp_path / "a.pdf", "one", "scan")
    assert await _limitations(path, {"max_pages": 1}) == ["max_pages"]


def form(kind, value):
    """One form field, holding ``value``."""

    def change(writer):
        field = DictionaryObject(
            {
                NameObject("/FT"): NameObject(kind),
                NameObject("/T"): TextStringObject("F"),
                NameObject("/Subtype"): NameObject("/Widget"),
                NameObject("/Rect"): RectangleObject((10, 10, 50, 50)),
            }
        )
        if value is not None:
            field[NameObject("/V")] = value
        field = writer._add_object(field)
        writer._root_object[NameObject("/AcroForm")] = DictionaryObject(
            {NameObject("/Fields"): ArrayObject([field])}
        )
        writer.pages[0][NameObject("/Annots")] = ArrayObject([field])

    return change


@pytest.mark.parametrize(
    ("kind", "value", "reported"),
    [
        ("/Tx", TextStringObject("Smith"), True),
        ("/Tx", TextStringObject("  "), False),
        ("/Tx", None, False),
        ("/Ch", ArrayObject([TextStringObject("a")]), True),
        ("/Ch", ArrayObject([]), False),
        ("/Btn", NameObject("/Yes"), True),
        ("/Btn", NameObject("/Off"), False),
        ("/Sig", DictionaryObject({NameObject("/M"): TextStringObject("D:2026")}), False),
    ],
    ids=["text", "spaces", "empty", "choice", "no-choice", "ticked", "unticked", "signature"],
)
async def test_ad_327_a_filled_form_field_is_reported(tmp_path, kind, value, reported):
    """AD-327: A form field that holds a value is reported; an empty one is not."""
    path = pdf(tmp_path / "a.pdf", "typed", change=form(kind, value))
    assert await _limitations(path) == (["form_values_not_extracted"] if reported else [])


def annotation(kind, text, page=0):
    """An annotation holding ``text``, after a link."""

    def change(writer):
        link = DictionaryObject({NameObject("/Subtype"): NameObject("/Link")})
        note = DictionaryObject(
            {
                NameObject("/Subtype"): NameObject(kind),
                NameObject("/Contents"): TextStringObject(text),
                NameObject("/Rect"): RectangleObject((1, 1, 2, 2)),
            }
        )
        writer.pages[page][NameObject("/Annots")] = ArrayObject([link, note])

    return change


@pytest.mark.parametrize(
    ("kind", "text", "reported"),
    [
        ("/Text", "note", True),
        ("/FreeText", "typed on", True),
        ("/Highlight", "", False),
        ("/Link", "x", False),
    ],
)
async def test_ad_327_an_annotation_with_text_is_reported(tmp_path, kind, text, reported):
    """AD-327: A note or typed annotation is reported; a link or a bare highlight is not."""
    path = pdf(tmp_path / "a.pdf", "typed", change=annotation(kind, text))
    assert await _limitations(path) == (["annotations_not_extracted"] if reported else [])


async def test_ad_327_a_damaged_annotation_hides_no_other(tmp_path):
    """AD-327: An annotation that is no annotation is passed over, and the next is read."""

    def change(writer):
        annotation("/Text", "note")(writer)
        writer.pages[0]["/Annots"].insert(0, TextStringObject("not an annotation"))

    path = pdf(tmp_path / "a.pdf", "typed", change=change)
    assert await _limitations(path) == ["annotations_not_extracted"]


async def test_ad_327_an_annotation_past_the_limit_is_not_looked_for(tmp_path):
    """AD-327: Annotations are looked for on the pages that were read."""
    path = pdf(tmp_path / "a.pdf", "one", "two", change=annotation("/Text", "note", 1))
    assert await _limitations(path, {"max_pages": 1}) == ["max_pages"]


def test_ad_328_page_numbers_are_ranges():
    """AD-328: Neighbouring pages are given as one range."""
    assert pdf_adapter._page_ranges([1, 2, 3, 7, 9, 10]) == "1-3, 7, 9-10"


@pytest.mark.parametrize("first", [1, 95, 995, 9995])
@pytest.mark.parametrize("count", [50, 120, 500, 5000])
def test_ad_328_a_long_list_of_pages_fits_and_counts_the_rest(first, count):
    """AD-328: However many pages there are, the entry fits and accounts for each."""
    text = pdf_adapter._page_ranges(list(range(first, first + 2 * count, 2)))
    assert len(f"pages_without_text: {text}") <= 512
    shown, _, rest = text.partition(" and ")
    assert len(shown.split(", ")) + int((rest or "0 more").removesuffix(" more")) == count
