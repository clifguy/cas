"""No reader blames a source, or loses part of it in silence, when the disk fails.

One small sample stands for each extension. The disk's own error is simulated, for
reads made in this process: text recognition, whose tools read the file themselves,
is outside these tests.
"""

import builtins
import errno
import io
import os
import zipfile
from pathlib import Path

import docx
import openpyxl
import pptx
import pytest
from PIL import Image
from reportlab.pdfgen import canvas

from sage.services.ingestion import _run_inspected_projection
from sage.source_adapters import image_adapter
from sage.source_adapters.base import SourceBytes, SourceReadError
from sage.source_adapters.registry import build_source_adapter_registry
from tests.helpers import media_fixtures as fx

_ADAPTERS = {
    extension: adapter
    for adapter in build_source_adapter_registry().values()
    for extension in adapter.EXTENSIONS
}
_TEXTS = {
    ".md": "# Heading\n\nWords.\n",
    ".markdown": "# Heading\n\nWords.\n",
    ".json": '{"a": [1, "two"]}',
    ".jsonl": '{"a": 1}\n{"a": 2}\n',
    ".yaml": "a: [1, two]\n",
    ".yml": "a: [1, two]\n",
    ".toml": 'a = 1\nb = "two"\n',
    ".xml": "<a><b>two</b></a>",
    ".csv": "a,b\n1,two\n",
    ".tsv": "a\tb\n1\ttwo\n",
}
_IMAGES = {".jpg": "JPEG", ".jpeg": "JPEG", ".heic": "HEIF", ".heif": "HEIF", ".tif": "TIFF"}


def _movie() -> bytes:
    return fx.Movie(tracks=[fx.hd_video(), fx.stereo_aac()]).bytes()


def _song() -> bytes:
    return fx.Movie(brand=b"M4A ", timescale=48000, tracks=[fx.stereo_aac()]).bytes()


_RECORDINGS = {
    ".mp4": _movie,
    ".m4v": _movie,
    ".mov": _movie,
    ".m4a": _song,
    ".wav": fx.wav,
    ".flac": fx.flac,
    ".mp3": fx.mp3,
    ".ogg": fx.ogg_vorbis,
    ".oga": fx.ogg_vorbis,
    ".opus": fx.ogg_opus,
    ".webm": fx.standard_matroska,
    ".mkv": lambda: fx.standard_matroska("matroska"),
}


def _write(path: Path) -> Path:
    suffix = path.suffix
    if suffix in _TEXTS:
        path.write_text(_TEXTS[suffix])
    elif suffix in {".docx", ".dotx"}:
        document = docx.Document()
        document.add_paragraph("Words.")
        document.save(path)
    elif suffix in {".pptx", ".potx"}:
        deck = pptx.Presentation()
        deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "Words"
        deck.save(path)
    elif suffix == ".xlsx":
        book = openpyxl.Workbook()
        book.active.append(["a", 1])
        book.save(path)
    elif suffix == ".pdf":
        page = canvas.Canvas(str(path))
        for words in ("First page.", "Second page."):
            page.drawString(72, 700, words)
            page.showPage()
        page.save()
    elif suffix in image_adapter.ImageAdapter.EXTENSIONS:
        picture = Image.effect_noise((200, 200), 80).convert("RGB")
        exif = Image.Exif()
        exif[0x0110] = "Camera"
        picture.save(path, format=_IMAGES.get(suffix), exif=exif)
    else:
        path.write_bytes(_RECORDINGS[suffix]())
    if suffix in {".dotx", ".potx"}:
        kind = "document" if suffix == ".dotx" else "presentation"
        with zipfile.ZipFile(path) as package:
            parts = {name: package.read(name) for name in package.namelist()}
        types = "[Content_Types].xml"
        parts[types] = parts[types].replace(f"{kind}.main+xml".encode(), b"template.main+xml")
        with zipfile.ZipFile(path, "w") as package:
            for name, content in parts.items():
                package.writestr(name, content)
    return path


class _Disk:
    """Counts the reads of one file, and fails some of them.

    Nothing is read ahead, so a small sample is read from the disk as often as a
    file larger than a read buffer would be.
    """

    def __init__(self, path: Path, monkeypatch) -> None:
        self.opens, self.reads, self.fails = 0, 0, lambda nth: False
        real, disk = io.open, self

        class Handle(io.FileIO):
            def read(self, size=-1):
                disk.read()
                return super().read(size)

            def readall(self):
                disk.read()
                return super().readall()

            def readinto(self, buffer):
                disk.read()
                return super().readinto(buffer)

        def opened(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, **more):
            if isinstance(file, int) or os.fspath(file) != str(path) or set(mode) & set("wax+"):
                return real(file, mode, buffering, encoding, errors, newline, **more)
            disk.opens += 1
            handle = Handle(file)
            if buffering == 0:
                return handle
            buffered = io.BufferedReader(handle, 1)
            return (
                buffered if "b" in mode else io.TextIOWrapper(buffered, encoding, errors, newline)
            )

        monkeypatch.setattr(io, "open", opened)
        monkeypatch.setattr(builtins, "open", opened)

    def read(self) -> None:
        self.reads += 1
        if self.fails(self.reads):
            raise OSError(errno.EIO, "Input/output error")


def _told(projection) -> tuple:
    evidence = projection.discovery_evidence
    return (
        projection.text,
        projection.headings,
        projection.media_properties,
        projection.projection_complete,
        projection.projection_limitations,
        projection.content_hash,
        evidence.model_dump() if hasattr(evidence, "model_dump") else evidence,
    )


@pytest.mark.parametrize("lasting", [True, False], ids=["lasting", "passing"])
@pytest.mark.parametrize("suffix", sorted(_ADAPTERS))
async def test_a_failed_read_is_never_the_sources_fault(tmp_path, monkeypatch, suffix, lasting):
    """Whichever read fails, the ingest fails as the server's, or tells all there is."""
    monkeypatch.setattr(image_adapter, "_tesseract_available", lambda: False)
    path = _write(tmp_path / f"a{suffix}")
    disk = _Disk(path, monkeypatch)
    adapter = _ADAPTERS[suffix]
    whole = _told(await _run_inspected_projection(adapter, path, None))
    reads, wrong = disk.reads, []
    assert reads
    for nth in range(1, reads + 1):
        disk.reads = 0
        disk.fails = (lambda read, n=nth: read >= n) if lasting else (lambda read, n=nth: read == n)
        try:
            told = _told(await _run_inspected_projection(adapter, path, None))
        except SourceReadError as blamed:
            wrong.append((nth, str(blamed)))
        except Exception:  # noqa: S110 -- any other failure is the server's
            pass
        else:
            if told != whole:
                wrong.append((nth, "part of the source is missing, and nothing says so"))
    assert not wrong, f"{len(wrong)} of {reads} reads"


@pytest.mark.parametrize(
    "suffix", [".docx", ".dotx", ".pptx", ".potx", ".pdf", *image_adapter.ImageAdapter.EXTENSIONS]
)
async def test_a_source_a_library_reads_is_opened_once(tmp_path, monkeypatch, suffix):
    """The library is given the bytes. Rival: letting it, or a check, open the file again."""
    monkeypatch.setattr(image_adapter, "_tesseract_available", lambda: False)
    path = _write(tmp_path / f"a{suffix}")
    disk = _Disk(path, monkeypatch)
    await _ADAPTERS[suffix].project(path)
    assert disk.opens == 1


async def test_a_refusal_names_the_file_and_not_the_object_read(tmp_path):
    """Rival: the image library's own text, which would be an address in memory."""
    path = tmp_path / "a.png"
    path.write_bytes(b"not an image")
    with pytest.raises(SourceReadError) as refused:
        await _ADAPTERS[".png"].project(path)
    assert str(refused.value).count(str(path)) == 2
    assert "object at 0x" not in str(refused.value)


def test_a_source_in_memory_reads_as_its_path():
    """Each form alone, since a library may use either and one falls back to the other."""
    path = Path("folder") / "a.docx"
    source = SourceBytes(b"", path)
    assert (str(source), repr(source)) == (str(path), repr(str(path)))
