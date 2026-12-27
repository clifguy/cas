"""Recognition on unread pages alongside native text."""

import sys

import pypdf
import pytest

from sage.maintenance.recompute_bulk import recompute_bulk, select_documents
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
    assert result.projection_limitations == (
        "text_recognition_failed",
        "pages_without_text: 2, 4",
    )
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


def recognizer(monkeypatch, gives):
    """Make recognition fail, find nothing, or give the unread pages ``gives``."""

    def recognize(path, limit, pages=None):
        if gives is None:
            raise ValueError("recognizer refused")
        read = pdf._extract_from_bytes(path.read_bytes(), path, limit)
        read.page_texts = [t or gives for t in read.page_texts]
        return read

    monkeypatch.setattr(pdf, "_ocr_and_extract", recognize)


async def test_the_migration_tries_a_failed_recognition_again(
    vault, shipped, tmp_path, monkeypatch
):
    """A failure of the moment is reported on every run and never settles the document."""
    recognizer(monkeypatch, None)
    d = await vault.ingest("mixed.pdf", mixed(tmp_path).read_bytes(), SourceType.PDF)
    g, service = vault.graph_store, vault.ingestion
    await g.update_document(d, {"adapter_version": "0.5.0"})
    for _ in range(2):
        assert await service.store_text_before_first_heading() == (
            0,
            [(d, "text recognition failed")],
        )
    assert (await g.get_document(d)).adapter_version == "0.5.0"
    assert d not in await g.reprojection_skips()
    recognizer(monkeypatch, "")
    assert (await service.store_text_before_first_heading())[1] == []
    assert (await g.get_document(d)).adapter_version == pdf.PdfAdapter.VERSION


async def test_the_migration_leaves_newly_recognized_text_to_a_recompute(
    vault, shipped, tmp_path, monkeypatch
):
    """It keeps the abstract, which must not go on describing the typed pages alone."""
    recognizer(monkeypatch, None)
    d = await vault.ingest("mixed.pdf", mixed(tmp_path).read_bytes(), SourceType.PDF)
    g, service = vault.graph_store, vault.ingestion
    await g.update_document(d, {"adapter_version": "0.5.0"})
    before = await vault.store.get_all_chunks(d)
    recognizer(monkeypatch, "recognized words")
    rewritten, left = await service.store_text_before_first_heading()
    assert rewritten == 0 and [i for i, _ in left] == [d] and "recompute_pipeline" in left[0][1]
    assert await vault.store.get_all_chunks(d) == before
    assert (await g.get_document(d)).adapter_version == "0.5.0"
    assert (await g.reprojection_skips())[d] == pdf.PdfAdapter.VERSION


async def test_only_text_added_beside_typed_pages_is_marked_as_added(tmp_path, monkeypatch):
    """A scan's whole text always came from recognition, so an old reading has it already."""
    recognizer(monkeypatch, "recognized words")
    added = await pdf.PdfAdapter().project(mixed(tmp_path))
    whole = await pdf.PdfAdapter().project(_scan(tmp_path / "whole.pdf"))
    assert "recognized words" in added.text and "recognized words" in whole.text
    assert added.metadata["recognized_beside_text"] is True
    assert whole.metadata["recognized_beside_text"] is False


# Stand in for pdfminer's literal placeholders at the text layer. Decoding
# the printable ones first would leave too few codes to trigger recognition.
_GLYPHS = "(cid:65)(cid:66)(cid:67)(cid:135)"


async def test_glyph_only_file_retries_with_force(tmp_path, fake_ocr):
    path = _text_pdf(tmp_path / "codes.pdf", [[_GLYPHS], ["(cid:0)(cid:300)"]])
    calls = fake_ocr([["first"], ["second"]], ("PriorOcrFoundError",))
    result = await pdf.PdfAdapter().project(path)
    assert result.text == "first\n\nsecond"
    assert [(c["pages"], c.get("force_ocr", False)) for c in calls] == [
        ("1-2", False),
        ("1-2", True),
    ]
    assert not result.projection_limitations


async def test_glyph_share_is_measured_before_decoding_on_each_page(tmp_path, fake_ocr):
    # Eight of ten characters are codes on page 2, eight of eleven on page 3.
    path = _text_pdf(
        tmp_path / "mixed.pdf",
        [
            ["typed (cid:135) with a logo"],
            ["ab(cid:31)"],
            ["abc(cid:31)"],
            ["(cid:32)(cid:65)(cid:126)"],
            [_GLYPHS],
        ],
    )
    calls = fake_ocr([["wrong"], ["two"], ["wrong"], ["wrong"], ["five"]])
    result = await pdf.PdfAdapter().project(path)
    assert [c["pages"] for c in calls] == ["2,5"]
    assert result.text == "typed (cid:135) with a logo\n\ntwo\n\nabc(cid:31)\n\nA~\n\nfive"
    assert not result.projection_limitations


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("output", [None, [], [_GLYPHS]], ids=["failed", "empty", "codes"])
async def test_unrecovered_glyph_pages_are_named(tmp_path, fake_ocr, typed, output):
    pages = [[_GLYPHS]] + ([["native"]] if typed else [])
    path = _text_pdf(tmp_path / "unread.pdf", pages)
    calls = fake_ocr([output or []], ("InputFileError",) if output is None else ())
    result = await pdf.PdfAdapter().project(path)
    assert result.text == ("native" if typed else "")
    assert result.projection_limitations == (
        ("text_recognition_failed", "pages_without_text: 1")
        if output is None
        else ("pages_without_text: 1",)
    )
    assert len(calls) == 1


async def _stored_glyph_page(vault, tmp_path, monkeypatch, version):
    path = _text_pdf(tmp_path / "old.pdf", [[_GLYPHS]])
    # Reproduce the old stored reading, preserving the same source bytes.
    with monkeypatch.context() as old:
        old.setattr(pdf, "_mostly_undecoded", lambda text: False, raising=False)
        d = await vault.ingest("old.pdf", path.read_bytes(), SourceType.PDF)
    await vault.graph_store.update_document(d, {"adapter_version": version})
    assert "(cid:135)" in (await vault.store.get_all_chunks(d))[0].content
    return d


@pytest.mark.parametrize("output", [["recovered"], []], ids=["recovered", "empty"])
async def test_migration_leaves_glyph_replacement_to_recompute(
    vault, tmp_path, fake_ocr, monkeypatch, output
):
    d = await _stored_glyph_page(vault, tmp_path, monkeypatch, "0.5.0")
    before = await vault.store.get_all_chunks(d)
    calls = fake_ocr([output])
    rewritten, left = await vault.ingestion.store_text_before_first_heading()
    assert rewritten == 0 and [i for i, _ in left] == [d] and "recompute_pipeline" in left[0][1]
    assert len(calls) == 1
    assert await vault.store.get_all_chunks(d) == before
    assert (await vault.graph_store.get_document(d)).adapter_version == "0.5.0"
    assert (await vault.graph_store.reprojection_skips())[d] == pdf.PdfAdapter.VERSION


async def test_previous_reader_glyph_page_is_selected_until_recomputed(
    vault, tmp_path, fake_ocr, monkeypatch
):
    d = await _stored_glyph_page(vault, tmp_path, monkeypatch, "0.10.0")
    graph, service = vault.graph_store, vault.ingestion
    assert [doc.id for doc in await select_documents(graph, service, {"pdf"})] == [d]
    calls = fake_ocr([["recovered"]])
    assert (
        await recompute_bulk(
            graph_store=graph,
            ingestion_service=service,
            source_types={"pdf"},
            apply=True,
            reason="Recover unreadable page text",
            limit=1,
        )
        == 0
    )
    assert len(calls) == 1
    assert (await graph.get_document(d)).adapter_version == pdf.PdfAdapter.VERSION
    chunks = await vault.store.get_all_chunks(d)
    assert (
        len(chunks) == 1 and "recovered" in chunks[0].content and "(cid:" not in chunks[0].content
    )
    assert await select_documents(graph, service, {"pdf"}) == []
