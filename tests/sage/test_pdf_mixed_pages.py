"""Recognition on unread pages alongside native text."""

import sys

import pypdf
import pytest

from sage.models.enums import SourceType
from sage.source_adapters import pdf_adapter as pdf
from tests.sage.test_pdf_authored_text import pdf as draw
from tests.sage.test_pdf_scans_and_memory import (
    _mark_tagged,
    _scan,
    _sign,
    _text_pdf,
    requires_ocr,
)
from tests.sage.test_pdf_scans_and_memory import (
    fake_ocr as fake_ocr,
)
from tests.sage.test_processing_allowance import shipped as shipped
from tests.sage.test_processing_allowance import vault as vault


def mixed(root, kind="plain"):
    writer = pypdf.PdfWriter()
    typed = pypdf.PdfReader(_text_pdf(root / "typed.pdf", [["typed one"], ["typed three"]]))
    scan = pypdf.PdfReader(_scan(root / "scan.pdf"))
    for page in (typed.pages[0], scan.pages[0], typed.pages[1], scan.pages[0]):
        writer.add_page(page)
    if "tagged" in kind:
        _mark_tagged(writer)
    if "signed" in kind:
        _sign(writer)
    path = root / "mixed.pdf"
    writer.write(path)
    return path


@requires_ocr
@pytest.mark.parametrize("kind", ["plain", "tagged", "signed", "signed_tagged"])
async def test_scanned_pages_are_read_into_their_place(tmp_path, kind):
    result = await pdf.PdfAdapter().project(mixed(tmp_path, kind))
    assert result.text.splitlines()[::2] == [
        "typed one",
        "SCANNED PAGE",
        "typed three",
        "SCANNED PAGE",
    ]
    assert not result.projection_limitations


async def test_typed_pages_read_as_they_do_without_recognition(tmp_path, fake_ocr):
    fake_ocr([["wrong"], ["two"], ["wrong"], ["four"]])
    result = await pdf.PdfAdapter().project(mixed(tmp_path))
    assert result.text == "typed one\n\ntwo\n\ntyped three\n\nfour"


async def test_only_unread_pages_within_the_limit_are_asked_for(tmp_path, fake_ocr):
    calls = fake_ocr([["word"]] * 6)
    path = draw(tmp_path / "a.pdf", *(["typed", "scan"] * 3))
    result = await pdf.PdfAdapter().project(path, {"max_pages": 5})
    assert [c["pages"] for c in calls] == ["2,4"]
    assert result.projection_limitations == ("max_pages",)


async def test_a_long_list_of_pages_reaches_the_tool_complete(tmp_path, fake_ocr):
    calls = fake_ocr([[]] * 320)
    path = draw(tmp_path / "long.pdf", *(["typed", "curves"] * 160))
    result = await pdf.PdfAdapter().project(path, {"max_pages": 320})
    assert [c["pages"] for c in calls] == [",".join(map(str, range(2, 321, 2)))]
    assert result.projection_limitations[0].endswith(" more")


async def test_lettering_drawn_as_curves_is_recognized(tmp_path, fake_ocr):
    calls = fake_ocr([[], ["lettering"]])
    result = await pdf.PdfAdapter().project(draw(tmp_path / "a.pdf", "typed", "curves"))
    assert result.text == "typed\n\nlettering"
    assert calls[0]["pages"] == "2"


async def test_a_page_where_nothing_was_found_stays_named(tmp_path, fake_ocr):
    fake_ocr([[], ["found"], [], []])
    result = await pdf.PdfAdapter().project(mixed(tmp_path))
    assert result.projection_limitations == ("pages_without_text: 4",)


@pytest.mark.parametrize("matches", [True, False])
async def test_recognized_text_lands_once_in_its_section(tmp_path, monkeypatch, matches):
    def outline(writer):
        for name, page in [("First", 0), ("Second", 1), ("Third", 1)]:
            writer.add_outline_item(title=name, page_number=page)

    path = draw(tmp_path / "a.pdf", "typed", "scan", change=outline)

    def recognize(*args):
        read = pdf._extract_from_bytes(path.read_bytes(), path, 2)
        read.page_texts = ["wrong", "top\nbottom"]
        read.lines = {2: 1}
        if not matches:
            read.outline.pop(0)
        return read

    monkeypatch.setattr(pdf, "_ocr_and_extract", recognize)
    result = await pdf.PdfAdapter().project(path)
    expected = ["top", "bottom"] if matches else ["top\nbottom", ""]
    assert [h.content for h in result.headings] == ["typed", *expected]


@pytest.mark.parametrize("missing", [True, False])
async def test_a_failed_recognition_keeps_the_typed_text(tmp_path, monkeypatch, caplog, missing):
    path = mixed(tmp_path)
    if missing:
        monkeypatch.setitem(sys.modules, "ocrmypdf", None)
    else:

        def fail(*args):
            raise ValueError("recognizer refused")

        monkeypatch.setattr(pdf, "_ocr_and_extract", fail)
    result = await pdf.PdfAdapter().project(path)
    assert result.text == "typed one\n\ntyped three"
    assert result.projection_limitations == ("pages_without_text: 2, 4",)
    assert not any(t.startswith("pdf:ocr_") for t in result.metadata.get("adapter_tags", []))
    assert ("ocrmypdf" if missing else "recognizer refused") in caplog.text


@pytest.mark.parametrize("words,tag", [([], "pdf:ocr_no_text"), (["new"], "pdf:ocr_applied")])
async def test_tags_say_whether_recognition_gave_text(tmp_path, fake_ocr, words, tag):
    fake_ocr([[], words, [], []])
    result = await pdf.PdfAdapter().project(mixed(tmp_path))
    assert result.metadata.get("adapter_tags", []) == [tag]


async def test_a_blank_page_is_not_sent_to_recognition(tmp_path, fake_ocr):
    calls = fake_ocr([[], []])
    await pdf.PdfAdapter().project(draw(tmp_path / "a.pdf", "typed", "blank"))
    assert not calls


async def test_a_recovered_page_forgets_where_its_headings_were(tmp_path):
    path = draw(
        tmp_path / "a.pdf",
        "typed",
        "scan",
        change=lambda w: w.add_outline_item(title="Second", page_number=1),
    )
    read = pdf._extract_from_bytes(path.read_bytes(), path, 2)
    found = pdf._extract_from_bytes(path.read_bytes(), path, 2)
    assert read.outline
    read.lines, read.unread_pages = {0: 7}, [2]
    found.page_texts, found.outline, found.lines = ["", "top\nbottom"], [], {}
    pdf._merge_recognized_pages(read, found)
    assert read.lines == {}


async def test_startup_repair_does_not_record_a_failed_recognition(
    vault, shipped, tmp_path, monkeypatch
):
    """The older version is what keeps the document selected for a new reading."""

    def fail(*args):
        raise ValueError("recognizer refused")

    monkeypatch.setattr(pdf, "_ocr_and_extract", fail)
    d = await vault.ingest("mixed.pdf", mixed(tmp_path).read_bytes(), SourceType.PDF)
    g = vault.graph_store
    await g.update_document(d, {"adapter_version": "0.5.0"})
    await vault.ingestion.store_text_before_first_heading()
    assert (await g.get_document(d)).adapter_version == "0.5.0"
    assert (await g.reprojection_skips())[d] == pdf.PdfAdapter.VERSION
