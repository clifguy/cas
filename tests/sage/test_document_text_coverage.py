"""What an ingested document's coverage says of text its adapter did not read."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf.generic import TextStringObject

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import StubAbstractionProvider, StubEmbeddingProvider
from sage.api.errors import ProcessingAllowanceUnavailableError
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.ingestion import IngestionService
from sage.source_adapters.docx_adapter import DocxAdapter
from sage.source_adapters.pdf_adapter import PdfAdapter
from sage.source_adapters.pptx_adapter import PptxAdapter
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.sage import test_pdf_authored_text as pdfs
from tests.sage import test_pptx_authored_text as decks
from tests.sage.test_docx_authored_text import (
    UNREAD,
    _control,
    _header,
    _para,
    word_document,
)


@pytest.fixture
async def vault(graph_store, lock_manager, pg_pool, minimal_config, lifecycle_service):
    store = PostgresContentStore(pg_pool)
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=store,
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
        config=minimal_config,
        source_adapters={
            SourceType.DOCX: DocxAdapter(),
            SourceType.PPTX: PptxAdapter(),
            SourceType.PDF: PdfAdapter(),
        },
        lifecycle_service=lifecycle_service,
    )
    sources = Path(minimal_config.vault.storage_root)

    async def settled(document_id):
        await await_pipeline_idle(
            graph_store, document_id, service=service, accept=TERMINAL_PIPELINE_STATES
        )
        return await graph_store.get_document(document_id)

    async def ingest(name, source_type, **request):
        result = await service.ingest(
            IngestRequest(source=name, source_type=source_type, **request)
        )
        return await settled(result.document.id)

    async def words(document_id):
        return "\n".join(chunk.content for chunk in await store.get_all_chunks(document_id))

    yield SimpleNamespace(
        service=service, sources=sources, ingest=ingest, settled=settled, words=words
    )
    await service.stop_worker(restamp=False)


def _assert_projection(document, limitations):
    """The document finished, and its projection coverage names ``limitations``."""
    assert (document.pipeline_status, document.pipeline_error) == ("abstraction_complete", None)
    projection = document.processing_coverage.projection
    named = ["adapter_projection_limited", *limitations] if limitations else []
    assert list(projection.limitations) == named
    assert projection.scope == ("limited" if limitations else "complete")
    assert projection.unknown_remainder is bool(limitations)


async def test_ad_318_a_word_document_read_in_full_stays_complete(vault):
    """AD-318: A document in which nothing was left unread is complete."""
    word_document(vault.sources / "a.docx", _control(_para()))
    document = await vault.ingest("a.docx", SourceType.DOCX)
    _assert_projection(document, [])
    assert "MARK" in await vault.words(document.id)


async def test_ad_318_a_word_document_with_every_unread_kind_is_ingested(vault):
    """AD-318: Every limitation together fits the coverage record, and none fails the document."""

    def setup(document):
        _header("Secret")(document)
        document.add_comment(document.add_paragraph("Noted").runs, text="Why?")

    blocks = [block for block, _ in UNREAD.values()]
    word_document(vault.sources / "a.docx", _para("Body"), *blocks, setup=setup)
    document = await vault.ingest("a.docx", SourceType.DOCX)
    kinds = {limitation for _, limitation in UNREAD.values()}
    kinds |= {"comments_not_extracted", "headers_and_footers_not_extracted"}
    _assert_projection(document, sorted(kinds))


class _EarlierWord(DocxAdapter):
    """The adapter one version back, with less of the document read."""

    VERSION = "0.8.0"

    async def project(self, source_path, config=None):
        projection = await super().project(source_path, config)
        projection.text = projection.text.replace("MARK", "").strip()
        projection.projection_complete, projection.projection_limitations = None, ()
        return projection


async def _stored_earlier(vault):
    word_document(vault.sources / "a.docx", _para("Body"), _control(_para()))
    vault.service._adapters = {SourceType.DOCX: _EarlierWord()}
    document = await vault.ingest("a.docx", SourceType.DOCX)
    assert await vault.words(document.id) == "Body"
    vault.service._adapters = {SourceType.DOCX: DocxAdapter()}
    return document


def _again(document, **request):
    return {"force": True, "document_id": document.id, **request}


async def test_ad_319_an_earlier_document_keeps_its_text_until_a_reason_is_given(vault):
    """AD-319: Without a reason, a recompute and a forced ingest leave the document as it was."""
    stored = await _stored_earlier(vault)
    for refused in (
        lambda: vault.service.recompute_pipeline(stored.id),
        lambda: vault.ingest("a.docx", SourceType.DOCX, **_again(stored)),
    ):
        with pytest.raises(ProcessingAllowanceUnavailableError) as refusal:
            await refused()
        detail = refusal.value.detail
        assert (detail["allowance"], detail["reason"]) == ("embedding", "changed")
        document = await vault.settled(stored.id)
        assert (document.adapter_version, document.pipeline_status) == (
            "0.8.0",
            "abstraction_complete",
        )
        assert await vault.words(stored.id) == "Body"


@pytest.mark.parametrize("how", ["reason", "config"])
async def test_ad_319_an_earlier_document_gains_its_text(vault, how):
    """AD-319: A recompute with a reason, or a forced ingest with another config, reads it again."""
    stored = await _stored_earlier(vault)
    if how == "reason":
        await vault.service.recompute_pipeline(stored.id, reprocessing_decision="Read again")
        document = await vault.settled(stored.id)
    else:
        config = {"heading_style_map": {"Chapter": 1}}
        document = await vault.ingest("a.docx", SourceType.DOCX, **_again(stored, config=config))
    assert document.adapter_version == DocxAdapter.VERSION
    assert document.pipeline_status == "abstraction_complete"
    assert document.semantic_abstract
    assert await vault.words(stored.id) == "Body\nMARK"


async def test_ad_325_a_deck_with_every_unread_kind_is_ingested(vault):
    """AD-325: Every limitation of a deck reaches its coverage, and none fails it."""
    presentation, slide = decks.deck()
    for add, _ in decks.UNREAD.values():
        add(slide)
    presentation.slides.add_slide(presentation.slide_layouts[5])
    presentation.save(vault.sources / "a.pptx")
    document = await vault.ingest("a.pptx", SourceType.PPTX, config={"max_slides": 1})
    kinds = {limitation for _, limitation in decks.UNREAD.values()}
    _assert_projection(document, sorted({*kinds, "max_slides"}))


async def test_ad_325_a_deck_read_in_full_stays_complete(vault):
    """AD-325: A deck in which nothing was left unread is complete."""
    presentation, slide = decks.deck()
    decks.text_box(slide.shapes, "Larkspur")
    presentation.save(vault.sources / "a.pptx")
    document = await vault.ingest("a.pptx", SourceType.PPTX)
    _assert_projection(document, [])


async def _assert_a_reason_is_needed(vault, source_type, adapter, version):
    """The document the adapter stored at ``version`` is processed again only for a reason."""
    vault.service._adapters = {source_type: type("Earlier", (adapter,), {"VERSION": version})()}
    stored = await vault.ingest(f"a.{source_type.value}", source_type)
    vault.service._adapters = {source_type: adapter()}
    with pytest.raises(ProcessingAllowanceUnavailableError) as refusal:
        await vault.service.recompute_pipeline(stored.id)
    detail = refusal.value.detail
    assert (detail["allowance"], detail["reason"]) == ("embedding", "changed")


async def test_ad_325_an_earlier_deck_needs_a_reason(vault):
    """AD-325: A deck stored by the adapter before this one is not processed again unasked."""
    presentation, slide = decks.deck()
    decks.text_box(slide.shapes, "Larkspur")
    presentation.save(vault.sources / "a.pptx")
    await _assert_a_reason_is_needed(vault, SourceType.PPTX, PptxAdapter, "0.2.0")


async def test_ad_329_a_pdf_with_every_unread_kind_and_many_pages_is_ingested(vault, monkeypatch):
    """AD-329: Hundreds of separate pages without text do not fail the document."""
    from sage.source_adapters import pdf_adapter

    def no_text(*args):
        return pdf_adapter._Extraction([], [], None, 0, [], set())

    monkeypatch.setattr(pdf_adapter, "_ocr_and_extract", no_text)

    def change(writer):
        pdfs.form("/Tx", TextStringObject("Smith"))(writer)
        field = writer.pages[0]["/Annots"][0]
        pdfs.annotation("/Text", "note")(writer)
        writer.pages[0]["/Annots"].append(field)

    pages = ["typed", *["curves", "typed"] * 500, "past the limit"]
    pdfs.pdf(vault.sources / "a.pdf", *pages, change=change)
    document = await vault.ingest("a.pdf", SourceType.PDF, config={"max_pages": 1001})
    named = document.processing_coverage.projection.limitations[-1]
    assert named.startswith("pages_without_text: 2, 4, 6,")
    kinds = ["annotations_not_extracted", "form_values_not_extracted", "max_pages"]
    _assert_projection(document, [*kinds, named])


async def test_ad_329_a_pdf_read_in_full_stays_complete(vault):
    """AD-329: A PDF with a blank page, in which nothing was left unread, is complete."""
    pdfs.pdf(vault.sources / "a.pdf", "typed", "blank")
    document = await vault.ingest("a.pdf", SourceType.PDF)
    _assert_projection(document, [])


async def test_ad_329_an_earlier_pdf_needs_a_reason(vault):
    """AD-329: A PDF stored by the adapter before this one is not processed again unasked."""
    pdfs.pdf(vault.sources / "a.pdf", "typed")
    await _assert_a_reason_is_needed(vault, SourceType.PDF, PdfAdapter, "0.8.0")
