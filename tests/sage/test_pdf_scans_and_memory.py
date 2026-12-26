"""Long PDFs project in bounded memory, and marked scans are read within the page limit.

A page's layout is large, so each page is released once its text is taken. A scan
is a PDF whose projected pages carry no text; it is read by OCR (optical character
recognition) even when it is tagged, digitally signed, or carries only blank text,
and only the projected pages are recognised.

The tests marked ``requires_ocr`` run the real tools and skip where those are not
installed. The others replace the ``ocrmypdf`` module, so they run everywhere.
"""

import errno
import hashlib
import io
import shutil
import subprocess
import sys
from pathlib import Path

import pdfplumber
import pypdf
import pytest
from PIL import Image, ImageDraw, ImageFont
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.ingestion import IngestionService
from sage.source_adapters import pdf_adapter
from sage.source_adapters.base import SourceReadError
from tests.helpers.fake_ocrmypdf import fake_ocrmypdf
from tests.helpers.pipeline_wait import drain_abstraction_queue

try:
    import ocrmypdf as _ocrmypdf  # noqa: F401

    _HAS_OCR = bool(shutil.which("tesseract") and shutil.which("gs"))
except ImportError:
    _HAS_OCR = False

requires_ocr = pytest.mark.skipif(
    not _HAS_OCR, reason="ocrmypdf or tesseract/ghostscript not available"
)

_SCANNED = "SCANNED PAGE"


def _text_pdf(path: Path, pages: list[list[str]], outline: tuple[str, ...] = ()) -> Path:
    """A PDF with a text layer, one page per list of lines, outlined one title a page."""
    c = canvas.Canvas(str(path))
    c.setTitle("")
    for number, lines in enumerate(pages):
        if number < len(outline):
            c.bookmarkPage(f"p{number}")
            c.addOutlineEntry(outline[number], f"p{number}", level=0)
        for row, line in enumerate(lines):
            c.drawString(40, 800 - 15 * row, line)
        c.showPage()
    c.save()
    return path


def _mark_tagged(writer: pypdf.PdfWriter) -> None:
    writer._root_object[NameObject("/MarkInfo")] = DictionaryObject(
        {NameObject("/Marked"): BooleanObject(True)}
    )


def _sign(writer: pypdf.PdfWriter) -> None:
    field = DictionaryObject(
        {
            NameObject("/FT"): NameObject("/Sig"),
            NameObject("/T"): TextStringObject("signature"),
            NameObject("/V"): DictionaryObject({NameObject("/Type"): NameObject("/Sig")}),
        }
    )
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject(
        {
            NameObject("/Fields"): ArrayObject([writer._add_object(field)]),
            NameObject("/SigFlags"): NumberObject(3),
        }
    )


def _scan(path: Path, *, pages: int = 1, kind: str = "plain") -> Path:
    """A PDF whose pages are images of text, optionally marked as ``kind`` says.

    ``blank_text`` draws a run of spaces on the last page only.
    """
    image = Image.new("RGB", (1200, 600), "white")
    ImageDraw.Draw(image).text((60, 200), _SCANNED, fill="black", font=ImageFont.load_default(90))
    data = io.BytesIO()
    image.save(data, "PNG")
    c = canvas.Canvas(str(path))
    c.setTitle("")
    for number in range(pages):
        c.drawImage(ImageReader(io.BytesIO(data.getvalue())), 50, 300, 500, 250)
        if kind == "blank_text" and number == pages - 1:
            c.drawString(72, 72, "   ")
        c.showPage()
    c.save()
    if kind in ("tagged", "signed", "signed_tagged", "encrypted"):
        writer = pypdf.PdfWriter(clone_from=str(path))
        if "tagged" in kind:
            _mark_tagged(writer)
        if "signed" in kind:
            _sign(writer)
        if kind == "encrypted":
            writer.encrypt(user_password="user", owner_password="owner")
        writer.write(str(path))
    return path


@pytest.fixture
def fake_ocr(monkeypatch, tmp_path):
    """Replace the OCR tool: record each call's options, and write ``pages`` as its output.

    The first calls raise the tool's exceptions named in ``failures``, one each.
    """

    def install(pages: list[list[str]], failures: tuple[str, ...] = ()) -> list[dict]:
        calls: list[dict] = []
        pending = list(failures)
        output = _text_pdf(tmp_path / "recognised.pdf", pages)

        def ocr(_source: str, destination: str, **options: object) -> None:
            calls.append(options)
            if pending:
                raise getattr(module.exceptions, pending.pop(0))("refused")
            shutil.copyfile(output, destination)

        module = fake_ocrmypdf(ocr)
        monkeypatch.setitem(sys.modules, "ocrmypdf", module)
        return calls

    return install


# Prints the peak resident memory, in MiB, after projecting each file named.
_PEAK_MEMORY = """
import asyncio, resource, sys
from pathlib import Path
from sage.source_adapters.pdf_adapter import PdfAdapter


def peak_mib():
    # On Linux ru_maxrss starts at the peak of the process that spawned this one,
    # which would hide the growth. VmHWM counts this program alone.
    if sys.platform == "darwin":
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20
    status = Path("/proc/self/status").read_text()
    return int(status.split("VmHWM:")[1].split()[0]) / 2**10


for name in sys.argv[1:]:
    text = asyncio.run(PdfAdapter().project(Path(name))).text
    print(len(text), peak_mib())
"""


def test_peak_memory_does_not_grow_with_the_page_count(tmp_path):
    """The peak is a high-water mark, so one fresh interpreter reads the short file
    and then the long one: what the second adds is what the extra pages cost."""
    lines = [f"line {n} " + "the quick brown fox jumps over the lazy dog " * 2 for n in range(50)]
    short = _text_pdf(tmp_path / "short.pdf", [lines] * 5)
    long = _text_pdf(tmp_path / "long.pdf", [lines] * 25)

    result = subprocess.run(
        [sys.executable, "-c", _PEAK_MEMORY, str(short), str(long)],
        capture_output=True,
        text=True,
        check=True,
    )

    (short_chars, short_peak), (long_chars, long_peak) = (
        (int(chars), float(peak)) for chars, peak in map(str.split, result.stdout.splitlines())
    )
    assert short_chars > 20_000
    assert long_chars > 4.9 * short_chars
    # Holding every layout costs about 10 MiB for each of the 20 extra pages.
    assert long_peak - short_peak < 64


@pytest.mark.parametrize("path_taken", ["native", "ocr"])
@pytest.mark.parametrize("failing_page", [None, 1])
async def test_each_page_is_released_before_the_next_is_read(
    tmp_path, monkeypatch, fake_ocr, path_taken, failing_page
):
    pages = [["page zero"], ["page one"], ["page two"]]
    if path_taken == "native":
        source = _text_pdf(tmp_path / "text.pdf", pages)
        if failing_page is not None:
            fake_ocr(pages)
    else:
        source = _scan(tmp_path / "scan.pdf", pages=3)
        fake_ocr(pages)

    real = pdfplumber.page.Page.extract_text
    seen: list[pdfplumber.page.Page] = []
    held: list[int] = []

    def holds_layout(page: pdfplumber.page.Page) -> bool:
        return any(hasattr(page, name) for name in type(page).cached_properties)

    def extract_text(self, **options: object) -> str:
        held.append(sum(holds_layout(page) for page in seen))
        text = real(self, **options)
        assert holds_layout(self), "precondition: extraction caches the page's layout"
        seen.append(self)
        if text and self.page_number - 1 == failing_page:
            raise RuntimeError("unreadable page")
        return text

    monkeypatch.setattr(pdfplumber.page.Page, "extract_text", extract_text)
    result = await pdf_adapter.PdfAdapter().project(source)

    expected = [line for number, [line] in enumerate(pages) if number != failing_page]
    assert result.text == "\n\n".join(expected)
    passes = 2 if path_taken == "ocr" or failing_page is not None else 1
    assert held == [0] * (3 * passes)
    assert not any(holds_layout(page) for page in seen)


async def test_text_pdf_projects_every_page_in_order(tmp_path):
    pages = [[f"page {n} first line", f"page {n} (second) line"] for n in range(4)]
    source = _text_pdf(tmp_path / "text.pdf", pages, outline=("One", "Two", "Three", "Four"))
    result = await pdf_adapter.PdfAdapter().project(source)
    assert result.text == "\n\n".join("\n".join(lines) for lines in pages)
    assert [(h.path, h.content) for h in result.headings] == [
        (title, "\n".join(lines))
        for title, lines in zip(("One", "Two", "Three", "Four"), pages, strict=True)
    ]


async def test_a_page_the_extractor_cannot_reach_reads_as_empty(tmp_path, monkeypatch):
    """The two libraries can disagree about a damaged file's page count; the pages
    that can be read are still projected."""
    source = _text_pdf(tmp_path / "text.pdf", [["page zero"], ["page one"], ["page two"]])
    real = pdfplumber.pdf.PDF.pages.fget
    monkeypatch.setattr(pdfplumber.pdf.PDF, "pages", property(lambda self: real(self)[:2]))
    result = await pdf_adapter.PdfAdapter().project(source)
    assert result.text == "page zero\n\npage one"
    assert result.metadata["page_count"] == result.metadata["pages_extracted"] == 3


@pytest.mark.parametrize(
    ("max_pages", "read", "truncated"), [(1, 1, True), (2, 2, True), (3, 3, False), (50, 3, False)]
)
async def test_ocr_is_asked_for_the_projected_pages_only(
    tmp_path, fake_ocr, max_pages, read, truncated
):
    calls = fake_ocr([["page zero"], ["page one"], ["page two"]])
    source = _scan(tmp_path / "scan.pdf", pages=3)
    result = await pdf_adapter.PdfAdapter().project(source, {"max_pages": max_pages})
    assert [call.get("pages") for call in calls] == [f"1-{read}"]
    assert result.text == "\n\n".join(["page zero", "page one", "page two"][:read])
    assert result.metadata["page_count"] == 3
    assert result.metadata["pages_extracted"] == read
    assert ("pdf:truncated" in result.metadata["adapter_tags"]) is truncated
    assert "pdf:ocr_applied" in result.metadata["adapter_tags"]


@pytest.mark.parametrize(
    ("failures", "forced", "ingested"),
    [
        ((), [False], True),
        (("TaggedPDFError",), [False, True], True),
        (("PriorOcrFoundError",), [False, True], True),
        (("TaggedPDFError", "PriorOcrFoundError"), [False, True], False),
        (("InputFileError",), [False], False),
    ],
    ids=["accepted", "tagged", "text_found", "refused_twice", "unreadable"],
)
async def test_ocr_is_forced_once_and_only_after_the_tool_refuses(
    tmp_path, fake_ocr, failures, forced, ingested
):
    """Forced OCR replaces every page with an image that can be many times larger, so
    a scan that the tool accepts is never forced. Nor is one it cannot read at all."""
    calls = fake_ocr([["page zero"], ["page one"]], failures)
    source = _scan(tmp_path / "scan.pdf", pages=2)
    if ingested:
        result = await pdf_adapter.PdfAdapter().project(source, {"max_pages": 1})
        assert result.text == "page zero"
    else:
        with pytest.raises(ValueError, match="OCR failed for .*refused"):
            await pdf_adapter.PdfAdapter().project(source, {"max_pages": 1})
    assert [bool(call.pop("force_ocr", False)) for call in calls] == forced
    assert all(call == calls[0] for call in calls)
    assert calls[0].get("invalidate_digital_signatures") is True
    assert calls[0].get("pages") == "1-1"


@pytest.mark.parametrize("kind", ["encrypted", "damaged"])
async def test_a_pdf_whose_pages_cannot_be_counted_never_reaches_ocr(tmp_path, fake_ocr, kind):
    calls = fake_ocr([["page zero"]])
    source = tmp_path / "source.pdf"
    if kind == "encrypted":
        _scan(source, kind="encrypted")
    else:
        source.write_bytes(b"%PDF-1.7\nnot a PDF body\n")
    with pytest.raises(SourceReadError):
        await pdf_adapter.PdfAdapter().project(source, {"max_pages": 1})
    assert calls == []


async def test_a_failed_read_of_the_recognised_text_is_not_the_sources_fault(
    tmp_path, monkeypatch, fake_ocr
):
    """Rival: answering that the scan is unreadable, or that it holds no text."""
    fake_ocr([["page zero"]])
    path = _text_pdf(tmp_path / "scan.pdf", [[]])
    real = Path.read_bytes

    def read_bytes(self):
        if self != path:
            raise OSError(errno.EIO, "Input/output error", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    with pytest.raises(OSError) as failed:
        await pdf_adapter.PdfAdapter().project(path)
    assert str(path) in str(failed.value)


@requires_ocr
@pytest.mark.parametrize(
    ("kind", "forced"),
    [
        ("plain", [False]),
        ("signed", [False]),
        ("tagged", [False, True]),
        ("signed_tagged", [False, True]),
        ("blank_text", [False, True]),
    ],
    ids=["plain", "signed", "tagged", "signed_tagged", "blank_text"],
)
async def test_scan_is_read_and_its_source_is_untouched(tmp_path, monkeypatch, kind, forced):
    import ocrmypdf

    real = ocrmypdf.ocr
    calls: list[bool] = []

    def ocr(*args: object, **options: object) -> object:
        calls.append(options.get("force_ocr", False))
        return real(*args, **options)

    monkeypatch.setattr(ocrmypdf, "ocr", ocr)
    source = _scan(tmp_path / "scan.pdf", pages=2, kind=kind)
    original = source.read_bytes()
    result = await pdf_adapter.PdfAdapter().project(source)
    assert result.text == f"{_SCANNED}\n\n{_SCANNED}"
    assert "pdf:ocr_applied" in result.metadata["adapter_tags"]
    assert source.read_bytes() == original
    assert result.content_hash == hashlib.sha256(original).hexdigest()
    assert calls == forced


@requires_ocr
async def test_ocr_recognises_no_page_past_the_limit(tmp_path, monkeypatch):
    """Reads the tool's own output: only the first page gains a text layer."""
    import ocrmypdf

    real = ocrmypdf.ocr
    recognised: list[list[bool]] = []

    def ocr(source: str, destination: str, **options: object) -> object:
        outcome = real(source, destination, **options)
        with pdfplumber.open(destination) as output:
            recognised.append([_SCANNED in (page.extract_text() or "") for page in output.pages])
        return outcome

    monkeypatch.setattr(ocrmypdf, "ocr", ocr)
    source = _scan(tmp_path / "scan.pdf", pages=3)
    result = await pdf_adapter.PdfAdapter().project(source, {"max_pages": 1})
    assert recognised == [[True, False, False]]
    assert result.text == _SCANNED
    assert result.metadata["page_count"] == 3
    assert result.metadata["pages_extracted"] == 1
    assert "pdf:truncated" in result.metadata["adapter_tags"]


@requires_ocr
async def test_signed_scan_ingests_and_is_retained_byte_for_byte(
    tmp_path,
    pg_pool,
    graph_store,
    lock_manager,
    stub_embedding_provider,
    stub_abstraction_provider,
    minimal_config,
    lifecycle_service,
):
    source = _scan(tmp_path / "signed.pdf", kind="signed")
    original = source.read_bytes()
    store = PostgresContentStore(pg_pool)
    service = IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=minimal_config,
        source_adapters={SourceType.PDF: pdf_adapter.PdfAdapter()},
        lifecycle_service=lifecycle_service,
    )
    result = await service.ingest(IngestRequest(source=str(source), source_type=SourceType.PDF))
    await drain_abstraction_queue(service)
    document = await graph_store.get_document(result.document.id)
    _coverage, chunks, _abstract = await store.read_processing_artifacts(document.id)
    assert any(_SCANNED in chunk.content for chunk in chunks)
    assert document.source_content_hash == "sha256:" + hashlib.sha256(original).hexdigest()
    retained = Path(minimal_config.vault.storage_root) / document.source_path
    assert retained.read_bytes() == original
