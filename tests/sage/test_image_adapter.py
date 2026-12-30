"""Image source adapter (CAS-ADR-061): TEST-SAGE-AD-263 through AD-293.

Specifications are in ``tests/sage/adapter_tests.md`` section 14. Fixtures are
drawn with Pillow at test time. Cases that need the real ``tesseract`` binary
are marked and skip without it; the rest stub the capability probe or the
tesseract call, or run a stand-in binary, so a runner without tesseract still
exercises every adapter branch and the command line. Only the marked cases show
that real tesseract reads the raster it is given.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from sage.models.enums import SourceType
from sage.source_adapters import image_adapter as image_mod
from sage.source_adapters.base import AdapterConfigError, SourceReadError
from sage.source_adapters.image_adapter import ImageAdapter

requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None, reason="tesseract binary not available"
)

_TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
    "left\ttop\twidth\theight\tconf\ttext\n"
)

_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _png(path: Path, size: tuple[int, int] = (40, 30), color: str = "grey") -> Path:
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _screenshot(path: Path) -> Path:
    """A white canvas with two well-separated lines of large black text."""
    image = Image.new("RGB", (900, 300), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=40)
    draw.text((40, 30), "Error 4012", fill="black", font=font)
    draw.text((40, 200), "Connection refused by host", fill="black", font=font)
    image.save(path, format="PNG")
    return path


def _dms(value: float) -> tuple[Fraction, Fraction, Fraction]:
    degrees = int(value)
    minutes_full = (value - degrees) * 60
    minutes = int(minutes_full)
    seconds = round((minutes_full - minutes) * 60, 3)
    return (Fraction(degrees), Fraction(minutes), Fraction(seconds).limit_denominator(1000))


def _exif_jpeg(
    path: Path,
    *,
    device: tuple[str, str] | None = None,
    original: str | None = None,
    offset: str | None = None,
    gps: dict[int, object] | None = None,
    modified: tuple[str, str] | None = None,
    orientation: int | None = None,
    image: Image.Image | None = None,
) -> Path:
    image = image if image is not None else Image.new("RGB", (64, 48), "white")
    exif = Image.Exif()
    if device is not None:
        exif[0x010F], exif[0x0110] = device
    if orientation is not None:
        exif[0x0112] = orientation
    if modified is not None:
        # DateTime (file change) in IFD0 with its OffsetTime in the Exif IFD.
        exif[0x0132] = modified[0]
        exif.get_ifd(_EXIF_IFD)[0x9010] = modified[1]
    if original is not None or offset is not None:
        sub = exif.get_ifd(_EXIF_IFD)
        if original is not None:
            sub[0x9003] = original
        if offset is not None:
            sub[0x9011] = offset
    if gps is not None:
        exif.get_ifd(_GPS_IFD).update(gps)
    image.save(path, format="JPEG", exif=exif.tobytes())
    return path


_PITTSBURGH_GPS = {
    1: "N",
    2: (Fraction(40), Fraction(26), Fraction(46302, 1000)),
    3: "W",
    4: (Fraction(79), Fraction(58), Fraction(56)),
    5: b"\x00",
    6: Fraction(300),
}


def _stub_ocr(monkeypatch, tsv: str = _TSV_HEADER, record: list | None = None) -> None:
    """Report tesseract present and answer every call with ``tsv``."""
    monkeypatch.setattr(image_mod, "_tesseract_available", lambda: True)

    def fake(raster: Path, dpi: int | None, timeout: float) -> str:
        if record is not None:
            with Image.open(raster) as seen:
                record.append(
                    {
                        "raster": raster,
                        "exists": raster.exists(),
                        "size": seen.size,
                        "dpi": dpi,
                        "corner": seen.convert("RGB").getpixel((0, 0)),
                        "mode": seen.mode,
                        "timeout": timeout,
                        "thread": threading.current_thread().name,
                    }
                )
        return tsv

    monkeypatch.setattr(image_mod, "_run_tesseract", fake)


def _forbid_ocr(monkeypatch, *, available: bool) -> None:
    monkeypatch.setattr(image_mod, "_tesseract_available", lambda: available)

    def refuse(*_a, **_k):
        raise AssertionError("tesseract must not run")

    monkeypatch.setattr(image_mod, "_run_tesseract", refuse)


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


@requires_tesseract
async def test_ad_263_screenshot_text_becomes_ordered_passages(tmp_path):
    """AD-263: Two separated text blocks become two ordered sections."""
    path = _screenshot(tmp_path / "dialog.png")
    result = await ImageAdapter().project(path)

    assert [h.path for h in result.headings] == ["Text block 1", "Text block 2"]
    assert result.passages is None
    first, second = (h.content for h in result.headings)
    assert "4012" in first and "refused" not in first
    assert "refused" in second and "4012" not in second
    assert result.content_hash == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result.projection_complete is True
    assert result.projection_limitations == ()


def test_ad_264_tsv_grouping_by_block():
    """AD-264: Words group by block and line; empty and -1 rows drop out.

    The ``ghost`` row is a word-level row with text and confidence -1, so
    only the confidence filter excludes it.
    """
    rows = [
        "1\t1\t0\t0\t0\t0\t0\t0\t900\t300\t-1\t",
        "2\t1\t1\t0\t0\t0\t10\t10\t200\t60\t-1\t",
        "5\t1\t1\t1\t1\t1\t10\t10\t50\t20\t96.1\talpha",
        "5\t1\t1\t1\t1\t2\t70\t10\t50\t20\t95.0\tbeta",
        "5\t1\t1\t1\t2\t1\t10\t40\t50\t20\t94.2\tgamma",
        "5\t1\t1\t1\t2\t2\t70\t40\t50\t20\t90.0\t   ",
        "5\t1\t1\t1\t2\t3\t130\t40\t50\t20\t-1\tghost",
        "2\t1\t2\t0\t0\t0\t10\t200\t200\t60\t-1\t",
        "5\t1\t2\t1\t1\t1\t10\t200\t50\t20\t91.0\tdelta",
    ]
    blocks = image_mod._passages_from_tsv(_TSV_HEADER + "\n".join(rows) + "\n")
    assert blocks == [["alpha beta\ngamma"], ["delta"]]


async def test_ad_265_no_text_is_complete_with_zero_passages(tmp_path, monkeypatch):
    """AD-265: OCR that ran and found nothing is complete, not inapplicable."""
    _stub_ocr(monkeypatch)
    result = await ImageAdapter().project(_png(tmp_path / "blank.png"))
    assert result.text == ""
    assert result.headings == []
    assert result.passages is None
    assert result.projection_complete is True
    assert result.projection_limitations == ()


async def test_ad_266_ocr_unavailable_is_a_limitation(tmp_path, monkeypatch):
    """AD-266: An absent tesseract limits extraction; properties survive."""
    _forbid_ocr(monkeypatch, available=False)
    result = await ImageAdapter().project(_png(tmp_path / "a.png", (40, 30)))
    assert result.projection_complete is False
    assert result.projection_limitations == ("ocr_unavailable",)
    assert result.media_properties is not None
    assert (result.media_properties.width, result.media_properties.height) == (40, 30)


@pytest.mark.parametrize("fmt,suffix", [("PNG", ".png"), ("JPEG", ".jpg")])
async def test_ad_267_pixel_budget_skips_ocr_keeps_dimensions(tmp_path, monkeypatch, fmt, suffix):
    """AD-267: Over max_pixels the image is described from its header only."""
    from PIL import ImageFile

    _forbid_ocr(monkeypatch, available=True)
    path = _exif_jpeg(
        tmp_path / ("big" + suffix),
        device=("Acme", "Cam 9"),
        original="2026:03:04 05:06:07",
        offset="-05:00",
        gps=_PITTSBURGH_GPS,
        image=Image.new("RGB", (400, 300), "white"),
    )
    if fmt == "PNG":
        with Image.open(path) as jpeg:
            jpeg.save(path, format="PNG", exif=jpeg.getexif())

    def refuse_decode(self, *_a, **_k):
        raise AssertionError("an over-budget image must not be decoded")

    monkeypatch.setattr(ImageFile.ImageFile, "load", refuse_decode)
    result = await ImageAdapter().project(path, {"max_pixels": 10_000})
    assert result.projection_complete is False
    assert result.projection_limitations == ("max_pixels",)
    props = result.media_properties
    assert (props.media_type, props.width, props.height) == (
        "image/" + fmt.lower(),
        400,
        300,
    )
    assert (props.capture_time, props.capture_location, props.capture_device) == (
        None,
        None,
        None,
    )


async def test_ad_268_ocr_timeout_is_a_limitation(tmp_path, monkeypatch):
    """AD-268: A tesseract timeout is reported and its raster removed."""
    monkeypatch.setattr(image_mod, "_tesseract_available", lambda: True)
    seen: list[tuple[Path, float]] = []

    def slow(raster: Path, dpi: int, timeout: float) -> str:
        seen.append((raster, timeout))
        raise subprocess.TimeoutExpired(cmd="tesseract", timeout=timeout)

    monkeypatch.setattr(image_mod, "_run_tesseract", slow)
    result = await ImageAdapter().project(_png(tmp_path / "a.png"), {"ocr_timeout_seconds": 1})
    assert result.projection_limitations == ("ocr_timeout",)
    assert result.text == ""
    assert result.media_properties is not None
    assert [t for _, t in seen] == [1]
    assert not seen[0][0].exists()


async def test_ad_269_multi_frame_reads_first_frame_only(tmp_path, monkeypatch):
    """AD-269: Frames after the first are reported as not extracted."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    # Pages of different sizes, so the raster's size names the page read.
    path = tmp_path / "pages.tiff"
    frames = [Image.new("RGB", (30, 20), "red"), Image.new("RGB", (50, 40), "blue")]
    frames[0].save(path, format="TIFF", save_all=True, append_images=frames[1:])
    with Image.open(path) as check:
        sizes = []
        for index in range(check.n_frames):
            check.seek(index)
            sizes.append(check.size)
    assert sizes == [(30, 20), (50, 40)]
    first = sizes[0]
    result = await ImageAdapter().project(path)
    assert [r["size"] for r in record] == [first]
    assert result.projection_limitations == ("additional_frames_not_extracted",)
    assert result.projection_complete is False


async def test_ad_269_multi_picture_jpeg_is_one_image(tmp_path, monkeypatch):
    """AD-269 (MPO): A JPEG's preview frames are not unread content."""
    _stub_ocr(monkeypatch)
    path = tmp_path / "stereo.jpg"
    frames = [Image.new("RGB", (30, 20), "red"), Image.new("RGB", (30, 20), "blue")]
    frames[0].save(path, format="MPO", save_all=True, append_images=frames[1:])
    with Image.open(path) as check:
        assert (check.format, check.n_frames) == ("MPO", 2)
    result = await ImageAdapter().project(path)
    assert result.projection_limitations == ()
    assert result.projection_complete is True
    assert result.media_properties.media_type == "image/jpeg"


# ---------------------------------------------------------------------------
# Intrinsic properties
# ---------------------------------------------------------------------------


async def test_ad_270_exif_capture_facts(tmp_path, monkeypatch):
    """AD-270: Device, offset-aware time and signed location are exact."""
    _stub_ocr(monkeypatch)
    path = _exif_jpeg(
        tmp_path / "photo.jpg",
        device=("Acme", "Cam 9"),
        original="2026:03:04 05:06:07",
        offset="-05:00",
        gps=_PITTSBURGH_GPS,
    )
    props = (await ImageAdapter().project(path)).media_properties
    assert props.media_type == "image/jpeg"
    assert (props.width, props.height) == (64, 48)
    assert props.capture_device == "Acme Cam 9"
    assert props.capture_time == datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=-5)))
    assert props.capture_time.utcoffset() == timedelta(hours=-5)
    assert round(props.capture_location.latitude, 6) == 40.446195
    assert round(props.capture_location.longitude, 6) == -79.982222
    assert props.capture_location.altitude == 300.0


async def test_ad_271a_no_exif_leaves_facts_unset(tmp_path, monkeypatch):
    """AD-271 (a): Without EXIF nothing is invented."""
    _stub_ocr(monkeypatch)
    props = (await ImageAdapter().project(_exif_jpeg(tmp_path / "a.jpg"))).media_properties
    assert props.capture_time is None
    assert props.capture_location is None
    assert props.capture_device is None


async def test_ad_271b_time_without_offset_stays_unset(tmp_path, monkeypatch):
    """AD-271 (b): A naive capture time is not given a guessed offset."""
    _stub_ocr(monkeypatch)
    path = _exif_jpeg(tmp_path / "b.jpg", original="2026:03:04 05:06:07")
    props = (await ImageAdapter().project(path)).media_properties
    assert props.capture_time is None
    assert props.capture_location is None


async def test_ad_271d_file_change_time_is_not_capture_time(tmp_path, monkeypatch):
    """AD-271 (d): DateTime with OffsetTime is an edit time, not a capture."""
    _stub_ocr(monkeypatch)
    path = _exif_jpeg(tmp_path / "d.jpg", modified=("2026:05:06 07:08:09", "+02:00"))
    with Image.open(path) as check:
        assert check.getexif()[0x0132] == "2026:05:06 07:08:09"
    props = (await ImageAdapter().project(path)).media_properties
    assert props.capture_time is None


async def test_ad_271e_southern_western_location_and_guarded_facts(tmp_path, monkeypatch):
    """AD-271 (e): S/W signs; no hemisphere means no location; bad altitude drops alone."""
    _stub_ocr(monkeypatch)
    sydney = {
        1: "S",
        2: (Fraction(33), Fraction(52), Fraction(0)),
        3: "E",
        4: (Fraction(151), Fraction(12), Fraction(0)),
    }
    props = (
        await ImageAdapter().project(_exif_jpeg(tmp_path / "s.jpg", gps=sydney))
    ).media_properties
    assert round(props.capture_location.latitude, 6) == round(-(33 + 52 / 60), 6)
    assert round(props.capture_location.longitude, 6) == round(151 + 12 / 60, 6)
    assert props.capture_location.altitude is None

    no_refs = {k: v for k, v in sydney.items() if k not in (1, 3)}
    props = (
        await ImageAdapter().project(_exif_jpeg(tmp_path / "n.jpg", gps=no_refs))
    ).media_properties
    assert props.capture_location is None

    # An unreadable altitude (a zero-denominator rational reads as NaN) is
    # served through the GPS IFD lookup, since Pillow will not write one.
    with Image.open(_exif_jpeg(tmp_path / "base.jpg", gps=sydney)) as base:
        gps_ifd = dict(base.getexif().get_ifd(_GPS_IFD))
    gps_ifd[5], gps_ifd[6] = b"\x00", float("nan")
    original_get_ifd = Image.Exif.get_ifd
    monkeypatch.setattr(
        Image.Exif,
        "get_ifd",
        lambda self, tag: gps_ifd if tag == _GPS_IFD else original_get_ifd(self, tag),
    )
    props = (
        await ImageAdapter().project(_exif_jpeg(tmp_path / "a.jpg", gps=sydney))
    ).media_properties
    assert props.capture_location is not None
    assert round(props.capture_location.latitude, 6) == round(-(33 + 52 / 60), 6)
    assert props.capture_location.altitude is None


async def test_ad_271c_gps_stamp_is_utc_and_altitude_signed(tmp_path, monkeypatch):
    """AD-271 (c): Below-sea-level altitude is negative; GPS time is UTC."""
    _stub_ocr(monkeypatch)
    gps = dict(_PITTSBURGH_GPS)
    gps[5] = b"\x01"
    gps[6] = Fraction(12)
    gps[7] = (Fraction(10), Fraction(20), Fraction(30))
    gps[29] = "2026:03:04"
    path = _exif_jpeg(tmp_path / "c.jpg", original="2026:03:04 05:06:07", gps=gps)
    props = (await ImageAdapter().project(path)).media_properties
    assert props.capture_location.altitude == -12.0
    assert props.capture_time == datetime(2026, 3, 4, 10, 20, 30, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Registration and refusal
# ---------------------------------------------------------------------------

_IMAGE_EXTENSIONS = [".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff"]


def test_ad_274_registry_and_extension_inference():
    """AD-274: The process registry admits every image extension."""
    from sage.services.ingestion import IngestionService
    from sage.source_adapters.registry import build_source_adapter_registry

    registry = build_source_adapter_registry()
    assert isinstance(registry[SourceType.IMAGE], ImageAdapter)
    assert sorted(ImageAdapter.EXTENSIONS) == sorted(_IMAGE_EXTENSIONS)
    service = IngestionService.__new__(IngestionService)
    service._adapters = registry
    for ext in _IMAGE_EXTENSIONS:
        assert service.infer_source_type("x" + ext) == SourceType.IMAGE, ext


@pytest.mark.parametrize(
    "fmt,suffix,media_type",
    [
        ("PNG", ".png", "image/png"),
        ("JPEG", ".jpg", "image/jpeg"),
        ("GIF", ".gif", "image/gif"),
        ("WEBP", ".webp", "image/webp"),
        ("TIFF", ".tiff", "image/tiff"),
        ("HEIF", ".heic", "image/heic"),
    ],
)
async def test_ad_274_each_encoding_projects(tmp_path, monkeypatch, fmt, suffix, media_type):
    """AD-274: Each supported encoding decodes and reports its media type."""
    image_mod._register_decoders()
    _stub_ocr(monkeypatch)
    path = tmp_path / ("sample" + suffix)
    Image.new("RGB", (32, 24), "white").save(path, format=fmt)
    props = (await ImageAdapter().project(path)).media_properties
    assert props.media_type == media_type
    assert (props.width, props.height) == (32, 24)


async def test_ad_275_non_image_bytes_are_refused(tmp_path):
    """AD-275: A file that is not an image is unreadable, naming the source."""
    path = tmp_path / "broken.png"
    path.write_text("this is not an image")
    with pytest.raises(SourceReadError) as exc:
        await ImageAdapter().project(path)
    assert str(path) in str(exc.value)


def test_ad_276_os_opener_still_excludes_images():
    """AD-276: Registering the adapter does not open images on the host."""
    from sage.source_adapters.registry import openable_source_extensions

    openable = openable_source_extensions()
    assert not set(_IMAGE_EXTENSIONS) & set(openable)
    assert ".pdf" in openable


async def test_ad_277_shared_executor_and_off_tmp_raster(tmp_path, monkeypatch):
    """AD-277: OCR runs on the sage-ocr worker with a raster kept off /tmp."""
    import tempfile

    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")  # noqa: S108 -- the hazard under test
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    await ImageAdapter().project(_png(tmp_path / "a.png"))
    assert len(record) == 1
    assert record[0]["thread"].startswith("sage-ocr")
    assert record[0]["exists"]
    assert not str(record[0]["raster"]).startswith(("/tmp", "/private/tmp"))
    assert not record[0]["raster"].exists()


async def test_ad_278_exif_orientation_is_applied_before_ocr(tmp_path, monkeypatch):
    """AD-278: The raster tesseract reads is the image as displayed."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    stored = Image.new("RGB", (60, 40), "white")
    path = _exif_jpeg(tmp_path / "rotated.jpg", orientation=6, image=stored)
    result = await ImageAdapter().project(path)
    assert [r["size"] for r in record] == [(40, 60)]
    # Properties report the image as displayed, as the raster is read.
    assert (result.media_properties.width, result.media_properties.height) == (40, 60)


@requires_tesseract
@pytest.mark.parametrize(
    "orientation,stored_turn", [(6, Image.Transpose.ROTATE_90), (3, Image.Transpose.ROTATE_180)]
)
async def test_ad_278_rotated_photo_reads_upright(tmp_path, orientation, stored_turn):
    """AD-278 (real OCR): A sideways-stored screenshot still yields its text."""
    upright = Image.open(_screenshot(tmp_path / "upright.png")).convert("RGB")
    path = _exif_jpeg(
        tmp_path / "turned.jpg", orientation=orientation, image=upright.transpose(stored_turn)
    )
    result = await ImageAdapter().project(path)
    assert any("4012" in h.content for h in result.headings)
    assert any("refused" in h.content for h in result.headings)


@pytest.mark.parametrize("mode", ["RGBA", "LA", "P"])
async def test_ad_278_transparency_is_flattened_onto_white(tmp_path, monkeypatch, mode):
    """AD-278 (alpha): Transparent pixels read as paper, not as their stored ink."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    path = tmp_path / "clear.png"
    if mode == "P":
        image = Image.new("P", (20, 20), 0)
        image.putpalette([0, 0, 0] * 256)
        image.save(path, format="PNG", transparency=0)
    else:
        Image.new(mode, (20, 20), (0, 0) if mode == "LA" else (0, 0, 0, 0)).save(path, format="PNG")
    await ImageAdapter().project(path)
    assert [r["corner"] for r in record] == [(255, 255, 255)]


@pytest.mark.parametrize("fmt", ["BMP", "PCX", "ICO"])
async def test_ad_279_unadmitted_formats_are_refused(tmp_path, monkeypatch, fmt):
    """AD-279: A decodable format outside the admitted set is not an image source."""
    _forbid_ocr(monkeypatch, available=True)
    path = tmp_path / "disguised.png"
    Image.new("RGB", (16, 16), "white").save(path, format=fmt)
    with Image.open(path) as check:
        assert check.format == fmt
    with pytest.raises(SourceReadError) as exc:
        await ImageAdapter().project(path)
    assert str(path) in str(exc.value)


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("tesseract exited 1: bad raster"), OSError(13, "Permission denied")],
)
async def test_ad_280_ocr_failure_is_a_limitation(tmp_path, monkeypatch, failure):
    """AD-280: A failed tesseract run limits extraction; the raster is removed."""
    monkeypatch.setattr(image_mod, "_tesseract_available", lambda: True)
    seen: list[Path] = []

    def broken(raster: Path, dpi: int, timeout: float) -> str:
        seen.append(raster)
        raise failure

    monkeypatch.setattr(image_mod, "_run_tesseract", broken)
    result = await ImageAdapter().project(_png(tmp_path / "a.png"))
    assert result.projection_limitations == ("ocr_failed",)
    assert result.text == ""
    assert (result.media_properties.width, result.media_properties.height) == (40, 30)
    assert len(seen) == 1 and not seen[0].exists()


def test_ad_280_nonzero_exit_raises(tmp_path, monkeypatch):
    """AD-280 (exit status): tesseract's failure exit is reported, not parsed."""
    script = tmp_path / "tesseract"
    script.write_text("#!/bin/sh\necho 'level' ; echo boom >&2 ; exit 3\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeError, match="exited 3: boom"):
        image_mod._run_tesseract(tmp_path / "r.png", 300, 5.0)


async def test_ad_281_decompression_bomb_is_a_pixel_limitation(tmp_path, monkeypatch):
    """AD-281: An image Pillow refuses to open is admitted, named by extension."""
    _forbid_ocr(monkeypatch, available=True)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    path = _png(tmp_path / "bomb.png", (40, 30))
    with pytest.raises(Image.DecompressionBombError):
        Image.open(path)
    result = await ImageAdapter().project(path, {"max_pixels": 10**9})
    assert result.projection_limitations == ("max_pixels",)
    props = result.media_properties
    assert (props.media_type, props.width, props.height) == ("image/png", None, None)


@pytest.mark.parametrize(
    "declared,expected", [(None, None), ((144, 144), 144), ((70, 70), 70), ((69, 69), None)]
)
async def test_ad_282_resolution_passed_to_tesseract(tmp_path, monkeypatch, declared, expected):
    """AD-282: A plausible declared resolution is passed; otherwise tesseract estimates."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    path = tmp_path / "dpi.png"
    image = Image.new("RGB", (40, 30), "white")
    if declared is None:
        image.save(path, format="PNG")
    else:
        image.save(path, format="PNG", dpi=declared)
    await ImageAdapter().project(path)
    assert [r["dpi"] for r in record] == [expected]


async def test_ad_283_text_and_display_content(tmp_path, monkeypatch):
    """AD-283: Result text joins blocks; each passage displays its block."""
    rows = [
        "5\t1\t1\t1\t1\t1\t0\t0\t9\t9\t90\tfirst",
        "5\t1\t1\t1\t1\t2\t0\t0\t9\t9\t90\tline",
        "5\t1\t2\t1\t1\t1\t0\t0\t9\t9\t90\tsecond",
    ]
    _stub_ocr(monkeypatch, tsv=_TSV_HEADER + "\n".join(rows) + "\n")
    result = await ImageAdapter().project(_png(tmp_path / "a.png"))
    assert result.text == "# Text block 1\n\nfirst line\n\n# Text block 2\n\nsecond"
    assert [(h.level, h.text, h.path, h.content) for h in result.headings] == [
        (1, "Text block 1", "Text block 1", "first line"),
        (1, "Text block 2", "Text block 2", "second"),
    ]
    assert result.passages is None
    assert result.title == "a"
    assert datetime.fromisoformat(result.metadata["source_modified_at"]) == datetime.fromtimestamp(
        (tmp_path / "a.png").stat().st_mtime, tz=timezone.utc
    )


def test_ad_284_heif_decoder_registers_on_import(tmp_path):
    """AD-284: Importing the adapter alone makes HEIC decodable."""
    image_mod._register_decoders()
    path = tmp_path / "x.heic"
    Image.new("RGB", (32, 24), "white").save(path, format="HEIF")
    probe = (
        "import sys; from PIL import Image\n"
        "import sage.source_adapters.image_adapter\n"
        "print(Image.open(sys.argv[1], formats=('HEIF',)).size)\n"
    )
    done = subprocess.run(  # noqa: S603 -- the test interpreter, fixed argv
        [sys.executable, "-c", probe, str(path)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "(32, 24)"


@pytest.mark.parametrize("key", ["max_pixels", "ocr_timeout_seconds"])
@pytest.mark.parametrize("value", [0, -5, "10", 1.5, True])
def test_ad_285_config_rejects_non_positive_integers(key, value):
    """AD-285: Both budgets must be integers of at least 1."""
    with pytest.raises(AdapterConfigError):
        ImageAdapter().check_config({key: value})


def test_ad_285_effective_config_reports_budgets():
    """AD-285: Defaults and overrides resolve through the same resolver."""
    adapter = ImageAdapter()
    defaults = adapter.effective_config(None)
    assert (defaults["max_pixels"], defaults["ocr_timeout_seconds"]) == (50_000_000, 180)
    chosen = adapter.effective_config({"max_pixels": 7, "ocr_timeout_seconds": 9})
    assert (chosen["max_pixels"], chosen["ocr_timeout_seconds"]) == (7, 9)


# ---------------------------------------------------------------------------
# Through ingestion
# ---------------------------------------------------------------------------


async def _ingest(service, tmp_vault_dir: Path, name: str, data: bytes, *, force: bool = False):
    from sage.models.schemas import IngestRequest

    path = tmp_vault_dir / name
    path.write_bytes(data)
    return await service.ingest(IngestRequest(source=str(path), force=force))


@pytest.fixture
def image_ingestion(ingestion_service, pg_pool):
    from sage.adapters.content_store_postgres import PostgresContentStore

    service = ingestion_service
    service._adapters[SourceType.IMAGE] = ImageAdapter()
    service._content_store = PostgresContentStore(pg_pool)
    return service


async def test_ad_265_ingest_no_text_coverage(
    image_ingestion, graph_store, tmp_vault_dir, monkeypatch
):
    """AD-265 (ingest): zero passages, complete; abstraction not applicable."""
    from sage.models.coverage import EMPTY_READABLE_PROJECTION

    _stub_ocr(monkeypatch)
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "grey").save(buf, format="PNG")
    result = await _ingest(image_ingestion, tmp_vault_dir, "blank.png", buf.getvalue())
    coverage = (await graph_store.get_document(result.document.id)).processing_coverage
    assert coverage.projection.scope == "complete"
    assert coverage.keyword_indexing.scope == "complete"
    assert coverage.abstraction_evidence.scope == "not_applicable"
    assert coverage.abstraction_evidence.limitations == [EMPTY_READABLE_PROJECTION]


async def test_ad_266_ingest_ocr_unavailable_is_limited(
    image_ingestion, graph_store, tmp_vault_dir, monkeypatch
):
    """AD-266 (ingest): limited projection coverage naming the cause."""
    _forbid_ocr(monkeypatch, available=False)
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "grey").save(buf, format="PNG")
    result = await _ingest(image_ingestion, tmp_vault_dir, "shot.png", buf.getvalue())
    doc = await graph_store.get_document(result.document.id)
    assert doc.source_type == SourceType.IMAGE
    assert doc.processing_coverage.projection.scope == "limited"
    assert doc.processing_coverage.projection.limitations[:2] == [
        "adapter_projection_limited",
        "ocr_unavailable",
    ]
    assert (doc.media_properties.width, doc.media_properties.height) == (40, 30)


async def test_ad_272_retention_keeps_embedded_location(
    image_ingestion, graph_store, tmp_vault_dir, tmp_path, monkeypatch
):
    """AD-272: Bytes are retained unaltered, GPS included; record stored."""
    _stub_ocr(monkeypatch)
    source = _exif_jpeg(
        tmp_path / "photo.jpg",
        device=("Acme", "Cam 9"),
        original="2026:03:04 05:06:07",
        offset="-05:00",
        gps=_PITTSBURGH_GPS,
    )
    raw = source.read_bytes()
    expected = (await ImageAdapter().project(source)).media_properties
    # Anchor the comparison below: an extractor that dropped a fact would
    # otherwise compare None with None and pass.
    assert expected.capture_location is not None
    assert expected.capture_time is not None
    assert expected.capture_device == "Acme Cam 9"
    result = await _ingest(image_ingestion, tmp_vault_dir, "photo.jpg", raw)
    doc = await graph_store.get_document(result.document.id)
    retained = tmp_vault_dir / "sources" / doc.source_path
    assert retained.read_bytes() == raw
    assert doc.source_content_hash == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert doc.stored_content_hash == doc.source_content_hash
    with Image.open(retained) as reread:
        assert reread.getexif().get_ifd(_GPS_IFD)[1] == "N"
    assert doc.media_properties == expected


async def test_ad_273_force_reingest_refreshes_properties(
    image_ingestion, graph_store, tmp_vault_dir, monkeypatch
):
    """AD-273: The force branch rewrites the record from the bytes it projects."""
    _stub_ocr(monkeypatch)
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), "grey").save(buf, format="PNG")
    first = await _ingest(image_ingestion, tmp_vault_dir, "pic.png", buf.getvalue())
    # A record written before this adapter described images carries none.
    await graph_store.update_document(first.document.id, {"media_properties": None})
    assert (await graph_store.get_document(first.document.id)).media_properties is None
    second = await _ingest(image_ingestion, tmp_vault_dir, "pic.png", buf.getvalue(), force=True)
    assert second.document.id == first.document.id
    doc = await graph_store.get_document(first.document.id)
    assert doc.media_properties is not None
    assert (doc.media_properties.width, doc.media_properties.height) == (80, 60)


# ---------------------------------------------------------------------------
# Tesseract invocation, damaged images, display size, offsets, guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dpi,expected_args",
    [(None, ["-l", "eng", "tsv"]), (144, ["-l", "eng", "--dpi", "144", "tsv"])],
)
def test_ad_286_tesseract_argv_and_timeout(tmp_path, monkeypatch, dpi, expected_args):
    """AD-286: The resolution flag appears only when given; the timeout is enforced."""
    log = tmp_path / "argv"
    script = tmp_path / "tesseract"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\necho "level"\n')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    raster = tmp_path / "r.png"
    assert image_mod._run_tesseract(raster, dpi, 5.0) == "level\n"
    assert log.read_text().splitlines() == [str(raster), "stdout", *expected_args]

    script.write_text("#!/bin/sh\nexec /bin/sleep 5\n")
    with pytest.raises(subprocess.TimeoutExpired):
        image_mod._run_tesseract(raster, None, 0.5)


def _damaged_two_page_tiff() -> bytes:
    """A two-page TIFF cut inside its second page's directory.

    The first cut at which Pillow opens and decodes page one but its frame
    count raises a ``TypeError``, which ``Image.open`` and ``load`` alone do
    not surface.
    """
    import warnings

    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(
        buf,
        format="TIFF",
        save_all=True,
        append_images=[Image.new("RGB", (20, 10), "black")],
        compression="tiff_lzw",
    )
    data = buf.getvalue()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for cut in range(8, len(data)):
            try:
                image = Image.open(io.BytesIO(data[:cut]))
                image.load()
            except Exception:  # noqa: BLE001, S112 -- searching for a qualifying cut
                continue
            try:
                image.n_frames  # noqa: B018 -- the frame scan is what raises
            except TypeError:
                return data[:cut]
    raise AssertionError("no cut damages only the second page")


async def test_ad_287_damaged_later_frame_is_unreadable(tmp_path, monkeypatch):
    """AD-287: A damaged later frame refuses as unreadable, with or without OCR."""
    path = tmp_path / "damaged.tif"
    path.write_bytes(_damaged_two_page_tiff())
    for available in (True, False):
        _forbid_ocr(monkeypatch, available=available)
        with pytest.raises(SourceReadError, match="Failed to decode image"):
            await ImageAdapter().project(path)


@pytest.mark.parametrize(
    "error",
    [
        OSError("image file is truncated"),
        ValueError("broken data stream"),
        SyntaxError("not a TIFF file"),
        KeyError(259),
        TypeError("Missing dimensions"),
        IndexError("index out of range"),
        RuntimeError("Security limit exceeded"),
        EOFError("eof"),
        __import__("struct").error("unpack"),
    ],
)
async def test_ad_287_decoder_errors_are_unreadable(tmp_path, monkeypatch, error):
    """AD-287 (decoders): Whatever a decoder raises on damaged data is unreadable."""
    from PIL import ImageFile

    _forbid_ocr(monkeypatch, available=True)

    def fail(self, *_a, **_k):
        raise error

    monkeypatch.setattr(ImageFile.ImageFile, "load", fail)
    with pytest.raises(SourceReadError, match="Failed to decode image") as exc:
        await ImageAdapter().project(_png(tmp_path / "a.png"))
    assert exc.value.__cause__ is error


async def test_ad_288_dimensions_are_as_displayed(tmp_path, monkeypatch):
    """AD-288: Every format reports width and height after its orientation."""
    _stub_ocr(monkeypatch)
    stored = Image.new("RGB", (60, 40), "white")
    exif = Image.Exif()
    exif[0x0112] = 6
    jpeg = _exif_jpeg(tmp_path / "a.jpg", orientation=6, image=stored)
    png = tmp_path / "a.png"
    stored.save(png, format="PNG", exif=exif.tobytes())
    webp = tmp_path / "a.webp"
    stored.save(webp, format="WEBP", exif=exif.tobytes())
    tiff = tmp_path / "a.tif"
    stored.save(tiff, format="TIFF", tiffinfo={0x0112: 6})
    heic = tmp_path / "a.heic"
    stored.save(heic, format="HEIF", exif=exif.tobytes())
    upright = tmp_path / "u.jpg"
    _exif_jpeg(upright, orientation=1, image=stored)
    for path in (jpeg, png, webp, tiff, heic):
        props = (await ImageAdapter().project(path)).media_properties
        assert (props.width, props.height) == (40, 60), path.name
    props = (await ImageAdapter().project(upright)).media_properties
    assert (props.width, props.height) == (60, 40)


@pytest.mark.parametrize("suffix", [".jpg", ".tif"])
async def test_ad_288_over_budget_dimensions_are_as_displayed(tmp_path, monkeypatch, suffix):
    """AD-288 (header only): The over-budget description applies the orientation."""
    _forbid_ocr(monkeypatch, available=True)
    stored = Image.new("RGB", (60, 40), "white")
    path = tmp_path / ("a" + suffix)
    if suffix == ".jpg":
        _exif_jpeg(path, orientation=6, image=stored)
    else:
        stored.save(path, format="TIFF", tiffinfo={0x0112: 6})
    result = await ImageAdapter().project(path, {"max_pixels": 100})
    assert result.projection_limitations == ("max_pixels",)
    assert (result.media_properties.width, result.media_properties.height) == (40, 60)


@pytest.mark.parametrize("offset", ["+25:00", "-24:00", "+05:60", "+5:000", "+01:-5", "+-1:00"])
async def test_ad_289_impossible_offset_falls_back_to_gps(tmp_path, monkeypatch, offset):
    """AD-289: An offset no clock can have declares none; the GPS time stands."""
    _stub_ocr(monkeypatch)
    gps = dict(_PITTSBURGH_GPS)
    gps[7] = (Fraction(10), Fraction(20), Fraction(30))
    gps[29] = "2026:03:04"
    path = _exif_jpeg(tmp_path / "o.jpg", original="2026:03:04 05:06:07", offset=offset, gps=gps)
    props = (await ImageAdapter().project(path)).media_properties
    assert props.capture_time == datetime(2026, 3, 4, 10, 20, 30, tzinfo=timezone.utc)


async def test_ad_289_original_time_takes_precedence_over_gps(tmp_path, monkeypatch):
    """AD-289 (precedence): A valid original time with offset wins over the GPS stamp."""
    _stub_ocr(monkeypatch)
    gps = dict(_PITTSBURGH_GPS)
    gps[7] = (Fraction(10), Fraction(20), Fraction(30))
    gps[29] = "2026:03:04"
    path = _exif_jpeg(tmp_path / "p.jpg", original="2026:03:04 05:06:07", offset="+14:00", gps=gps)
    props = (await ImageAdapter().project(path)).media_properties
    assert props.capture_time == datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=14)))


async def test_ad_290_pixel_budget_boundary_is_inclusive(tmp_path, monkeypatch):
    """AD-290: An image of exactly max_pixels is decoded and read."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    result = await ImageAdapter().project(_png(tmp_path / "a.png", (40, 30)), {"max_pixels": 1200})
    assert result.projection_limitations == ()
    assert len(record) == 1


async def test_ad_290_one_malformed_fact_leaves_the_rest(tmp_path, monkeypatch):
    """AD-290 (guards): A failing extractor unsets its fact alone."""
    _stub_ocr(monkeypatch)
    path = _exif_jpeg(
        tmp_path / "g.jpg",
        device=("Acme", "Cam 9"),
        original="2026:03:04 05:06:07",
        offset="-05:00",
        gps=_PITTSBURGH_GPS,
    )

    def broken(_exif):
        raise ValueError("malformed")

    monkeypatch.setattr(image_mod, "_capture_device", broken)
    props = (await ImageAdapter().project(path)).media_properties
    assert props.capture_device is None
    assert props.capture_location is not None
    assert props.capture_time == datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=-5)))


async def test_ad_290_unreadable_exif_leaves_dimensions(tmp_path, monkeypatch):
    """AD-290 (EXIF read): EXIF that cannot be read unsets the EXIF facts only."""
    _stub_ocr(monkeypatch)
    path = _exif_jpeg(
        tmp_path / "e.jpg", device=("Acme", "Cam 9"), image=Image.new("RGB", (64, 48))
    )

    def broken(self):
        raise SyntaxError("bad exif")

    monkeypatch.setattr(Image.Image, "getexif", broken)
    props = (await ImageAdapter().project(path)).media_properties
    assert (props.media_type, props.width, props.height) == ("image/jpeg", 64, 48)
    assert props.capture_device is None


@pytest.mark.parametrize(
    "device,expected",
    [
        (("Canon", "Canon EOS R5"), "Canon EOS R5"),
        (("Acme\x00", "Cam\x009"), "Acme Cam9"),
        (("Acme", ""), "Acme"),
    ],
)
async def test_ad_290_device_text(tmp_path, monkeypatch, device, expected):
    """AD-290 (device): NULs are dropped and a make the model repeats is not doubled."""
    _stub_ocr(monkeypatch)
    path = _exif_jpeg(tmp_path / "d.jpg", device=device)
    assert (await ImageAdapter().project(path)).media_properties.capture_device == expected


def test_ad_290_malformed_tsv_row_is_skipped():
    """AD-290 (TSV): A row with a non-numeric field contributes nothing."""
    rows = [
        "5\t1\t1\t1\t1\t1\t0\t0\t9\t9\tninety\tlost",
        "5\t1\t1\t1\t1\t2\t0\t0\t9\t9\t90\tkept",
    ]
    assert image_mod._passages_from_tsv(_TSV_HEADER + "\n".join(rows) + "\n") == [["kept"]]


@pytest.mark.parametrize(
    "image",
    [Image.new("CMYK", (40, 30), (0, 0, 0, 0)), Image.new("I;16", (40, 30), 65535)],
    ids=["CMYK", "I;16"],
)
async def test_ad_290_opaque_modes_are_converted(tmp_path, monkeypatch, image):
    """AD-290 (modes): An opaque frame in another mode reaches tesseract as RGB."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    path = tmp_path / "m.tif"
    image.save(path, format="TIFF")
    result = await ImageAdapter().project(path)
    assert result.projection_limitations == ()
    assert [r["mode"] for r in record] == ["RGB"]


def test_ad_291_vault_config_schema_declares_image_parameters():
    """AD-291: The vault configuration schema declares both image parameters."""
    import json

    schema = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "docs"
            / "fs"
            / "sage"
            / "vault_config.schema.json"
        ).read_text()
    )
    properties = schema["properties"]["adapter_defaults"]["additionalProperties"]["properties"]
    for key in ("max_pixels", "ocr_timeout_seconds"):
        assert (properties[key]["type"], properties[key]["minimum"]) == ("integer", 1)
        assert properties[key]["description"].startswith("For the image adapter:")


async def test_ad_292_long_block_is_divided_and_embedded(
    image_ingestion, graph_store, tmp_vault_dir, monkeypatch
):
    """AD-292: A block longer than the embedder's bound is divided; every passage embeds."""
    words = [f"word{n}" for n in range(700)]
    rows = [
        f"5\t1\t1\t1\t{n // 10 + 1}\t{n % 10 + 1}\t0\t0\t9\t9\t90\t{word}"
        for n, word in enumerate(words)
    ]
    _stub_ocr(monkeypatch, tsv=_TSV_HEADER + "\n".join(rows) + "\n")
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "grey").save(buf, format="PNG")
    result = await _ingest(image_ingestion, tmp_vault_dir, "long.png", buf.getvalue())
    doc = await graph_store.get_document(result.document.id)
    chunks = await image_ingestion._content_store.get_all_chunks(doc.id)
    assert len(chunks) >= 2
    assert {c.heading_path for c in chunks} == {"Text block 1"}
    assert {c.section_index for c in chunks} == {0}
    joined = " ".join(c.content for c in chunks)
    assert all(word in joined for word in (words[0], words[350], words[-1]))
    coverage = doc.processing_coverage
    assert coverage.projection.scope == "complete"
    assert coverage.keyword_indexing.scope == "complete"
    assert coverage.passage_embeddings.scope == "complete"


async def test_ad_293_unreadable_header_orientation_keeps_stored_size(tmp_path, monkeypatch):
    """AD-293: Over budget, an unreadable orientation leaves the stored dimensions."""
    _forbid_ocr(monkeypatch, available=True)

    def broken(_image):
        raise SyntaxError("bad exif")

    monkeypatch.setattr(image_mod, "_header_orientation", broken)
    path = _exif_jpeg(tmp_path / "h.jpg", orientation=6, image=Image.new("RGB", (60, 40)))
    result = await ImageAdapter().project(path, {"max_pixels": 100})
    assert result.projection_limitations == ("max_pixels",)
    assert (result.media_properties.width, result.media_properties.height) == (60, 40)


async def test_ad_293_rejected_record_keeps_type_and_dimensions(tmp_path, monkeypatch):
    """AD-293 (record): A fact the record refuses drops the EXIF facts, not the image."""
    _stub_ocr(monkeypatch)
    monkeypatch.setattr(image_mod, "_capture_device", lambda _exif: "cam\x00era")
    path = _exif_jpeg(
        tmp_path / "r.jpg",
        original="2026:03:04 05:06:07",
        offset="-05:00",
        image=Image.new("RGB", (64, 48)),
    )
    props = (await ImageAdapter().project(path)).media_properties
    assert (props.media_type, props.width, props.height) == ("image/jpeg", 64, 48)
    assert (props.capture_time, props.capture_location, props.capture_device) == (None, None, None)


class _NoFirstElement:
    """A truthy resolution with no first element."""

    def __bool__(self) -> bool:
        return True

    def __getitem__(self, index: int) -> object:
        raise IndexError(index)


@pytest.mark.parametrize(
    "bad_dpi",
    [("wide", "tall"), (None, None), (float("inf"), float("inf")), _NoFirstElement()],
    ids=["text", "none", "infinite", "no-first-element"],
)
async def test_ad_293_malformed_resolution_declares_none(tmp_path, monkeypatch, bad_dpi):
    """AD-293 (resolution): A resolution that is not a usable number is not passed."""
    record: list[dict] = []
    _stub_ocr(monkeypatch, record=record)
    real_open = Image.open

    def open_with_bad_dpi(*args, **kwargs):
        image = real_open(*args, **kwargs)
        image.info["dpi"] = bad_dpi
        return image

    monkeypatch.setattr(Image, "open", open_with_bad_dpi)
    result = await ImageAdapter().project(_png(tmp_path / "a.png"))
    assert result.projection_limitations == ()
    assert [r["dpi"] for r in record] == [None]


def test_ad_293_non_ascii_offset_digits_declare_none():
    """AD-293 (offset): Digits outside ASCII declare no offset."""
    assert image_mod._parse_offset("+\u0660\u0661:00".encode()) is None


def test_ad_293_byte_offset_is_decoded():
    """AD-293 (offset): An offset stored as bytes is read like text."""
    assert image_mod._parse_offset(b"+01:00") == timezone(timedelta(hours=1))


def test_ad_293_missing_binary_raises(tmp_path, monkeypatch):
    """AD-293 (binary): With no tesseract on PATH the run raises, naming the cause."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeError, match="tesseract is not on PATH"):
        image_mod._run_tesseract(tmp_path / "r.png", None, 5.0)
