"""Still-image source adapter (CAS-ADR-061).

An image is retained unaltered: the adapter reads it and never rewrites it.
Two things are derived from it, both deterministically:

- Text the image legibly carries, recovered by OCR. Each block tesseract
  reports becomes a section headed "Text block N", in reading order, so it is
  divided into passages like any other section. An image with no recoverable
  text projects nothing, which is a complete projection of zero passages.
- Intrinsic properties the image declares about itself: media type,
  dimensions as displayed (after its orientation), and the EXIF capture time,
  location and device. They are reported as a system-populated
  ``MediaProperties`` record, never as text.

OCR runs the ``tesseract`` binary directly on a raster the adapter writes off
``/tmp``, upright per the EXIF orientation, on the process-wide OCR executor.
When tesseract is absent, or the image exceeds the pixel budget, or OCR runs
out of time, the image is still admitted and the projection reports the
limitation instead. An image over the pixel budget is described from its
header alone: media type and dimensions, never decoded pixels or EXIF.
"""

import asyncio
import csv
import hashlib
import io
import logging
import math
import struct
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from shutil import which

from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import ValidationError

from sage.models.schemas import MediaCaptureLocation, MediaProperties
from sage.source_adapters._ocr import get_ocr_executor, ocr_tempdir_off_tmp
from sage.source_adapters.base import (
    HeadingNode,
    ProjectionResult,
    SourceAdapter,
    SourceBytes,
    SourceReadError,
    is_disk_fault,
    paragraph_starts,
    positive_int,
    redact_temp_base,
    respell_created_path,
)

logger = logging.getLogger(__name__)

# The largest image, in pixels, decoded for OCR unless the vault sets
# ``max_pixels``. Well above a 4K screenshot or a 24-megapixel photograph, and
# below the size at which Pillow itself starts warning of a decompression bomb.
_DEFAULT_MAX_PIXELS = 50_000_000
_DEFAULT_OCR_TIMEOUT_SECONDS = 180
# The lowest declared resolution passed to tesseract. Below it the declaration
# is not a plausible print resolution, and tesseract estimates its own, as it
# does for an image that declares none: a screen capture rarely declares one,
# and assuming a print resolution for it loses small text.
_MIN_DECLARED_DPI = 70
_OCR_LANGUAGE = "eng"

_MEDIA_TYPES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "MPO": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "TIFF": "image/tiff",
}
# The decoders admitted. Pillow would otherwise identify any format it has a
# plugin for, including ones that run external interpreters.
_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "TIFF", "HEIF")
_HEIF_MEDIA_TYPES = {".heic": "image/heic", ".heif": "image/heif"}
_EXTENSION_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    **_HEIF_MEDIA_TYPES,
}

# EXIF tags and sub-IFDs read for capture facts.
_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_TAG_MAKE = 0x010F
_TAG_MODEL = 0x0110
_TAG_DATETIME_ORIGINAL = 0x9003
_TAG_OFFSET_TIME_ORIGINAL = 0x9011
_GPS_LATITUDE_REF = 1
_GPS_LATITUDE = 2
_GPS_LONGITUDE_REF = 3
_GPS_LONGITUDE = 4
_GPS_ALTITUDE_REF = 5
_GPS_ALTITUDE = 6
_GPS_TIMESTAMP = 7
_GPS_DATESTAMP = 29

_decoders_registered = False


def _register_decoders() -> None:
    """Register the HEIC/HEIF decoder with Pillow, once per process."""
    global _decoders_registered
    if _decoders_registered:
        return
    from pillow_heif import register_heif_opener

    register_heif_opener()
    _decoders_registered = True


_register_decoders()


def _tesseract_available() -> bool:
    """Whether the ``tesseract`` binary is on ``PATH`` in this process."""
    return which("tesseract") is not None


def _run_tesseract(raster: Path, dpi: int | None, timeout: float) -> str:
    """Run tesseract over ``raster`` and return its TSV output.

    ``dpi`` is passed only when the image declares a plausible one.

    Raises:
        subprocess.TimeoutExpired: tesseract ran past ``timeout`` seconds.
        RuntimeError: tesseract is not on ``PATH`` or exited unsuccessfully.
    """
    binary = which("tesseract")
    if binary is None:
        raise RuntimeError("tesseract is not on PATH")
    completed = subprocess.run(  # noqa: S603 -- resolved binary, fixed argv, no shell
        [
            binary,
            str(raster),
            "stdout",
            "-l",
            _OCR_LANGUAGE,
            *(("--dpi", str(dpi)) if dpi is not None else ()),
            "tsv",
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"tesseract exited {completed.returncode}: {completed.stderr.strip()[:500]}"
        )
    return completed.stdout


def _passages_from_tsv(tsv: str) -> list[list[str]]:
    """Group tesseract's TSV words into the paragraphs of each block, in reading order.

    Words join with a space and lines with a newline. Rows without a word
    (confidence -1, or text that is only whitespace) contribute nothing, and
    a block with no words is dropped.
    """
    blocks: dict[tuple[int, int], dict[tuple[int, int], list[str]]] = {}
    reader = csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        try:
            if int(row["level"]) != 5 or float(row["conf"]) < 0:
                continue
            word = (row.get("text") or "").strip()
            if not word:
                continue
            block = (int(row["page_num"]), int(row["block_num"]))
            line = (int(row["par_num"]), int(row["line_num"]))
        except KeyError, TypeError, ValueError:
            continue
        blocks.setdefault(block, {}).setdefault(line, []).append(word)
    return [
        [
            "\n".join(" ".join(words) for _, words in paragraph)
            for _, paragraph in groupby(sorted(lines.items()), key=lambda line: line[0][0])
        ]
        for _, lines in sorted(blocks.items())
    ]


def _media_type(image: Image.Image, source_path: Path) -> str:
    if image.format == "HEIF":
        return _HEIF_MEDIA_TYPES.get(source_path.suffix.lower(), "image/heif")
    return _MEDIA_TYPES.get(image.format or "", "application/octet-stream")


def _text(value: object) -> str | None:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\x00", "").strip()
    return cleaned or None


def _capture_device(exif: Image.Exif) -> str | None:
    make, model = _text(exif.get(_TAG_MAKE)), _text(exif.get(_TAG_MODEL))
    if make and model and model.lower().startswith(make.lower()):
        return model
    return " ".join(part for part in (make, model) if part) or None


def _parse_offset(value: object) -> timezone | None:
    text = _text(value)
    if not text or len(text) != 6 or text[0] not in "+-" or text[3] != ":":
        return None
    digits = text[1:3] + text[4:6]
    if not (digits.isascii() and digits.isdigit()):
        return None
    hours, minutes = int(text[1:3]), int(text[4:6])
    if minutes >= 60:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    try:
        return timezone(-delta if text[0] == "-" else delta)
    except ValueError:
        # A UTC offset is under 24 hours; a larger one declares no offset.
        return None


def _parse_exif_datetime(value: object, offset: timezone | None) -> datetime | None:
    text = _text(value)
    if not text or offset is None:
        return None
    try:
        return datetime.strptime(text[:19], "%Y:%m:%d %H:%M:%S").replace(tzinfo=offset)
    except ValueError:
        return None


def _gps_datetime(gps: dict) -> datetime | None:
    """The GPS fix time, which GPS defines as UTC."""
    date, stamp = _text(gps.get(_GPS_DATESTAMP)), gps.get(_GPS_TIMESTAMP)
    if not date or not stamp:
        return None
    try:
        hours, minutes, seconds = (float(part) for part in stamp)
        day = datetime.strptime(date, "%Y:%m:%d").replace(tzinfo=timezone.utc)
        return day + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    except TypeError, ValueError, ZeroDivisionError:
        return None


def _capture_time(exif: Image.Exif) -> datetime | None:
    """When the image was captured, only where the time is unambiguous.

    The original capture time with its offset, else the GPS fix time. The
    file-change time is not a capture time: an edit rewrites it.
    """
    sub = exif.get_ifd(_EXIF_IFD)
    original = _parse_exif_datetime(
        sub.get(_TAG_DATETIME_ORIGINAL), _parse_offset(sub.get(_TAG_OFFSET_TIME_ORIGINAL))
    )
    if original is not None:
        return original
    return _gps_datetime(exif.get_ifd(_GPS_IFD))


def _degrees(value: object, ref: object, hemispheres: tuple[str, str]) -> float | None:
    """Signed decimal degrees, or None without a hemisphere to sign them by."""
    hemisphere = _text(ref)
    if hemisphere not in hemispheres:
        return None
    try:
        degrees, minutes, seconds = (float(part) for part in value)  # type: ignore[union-attr]
    except TypeError, ValueError, ZeroDivisionError:
        return None
    result = degrees + minutes / 60 + seconds / 3600
    if not math.isfinite(result):
        return None
    return -result if hemisphere == hemispheres[1] else result


def _altitude(gps: dict) -> float | None:
    """Metres above sea level, negative below; None when absent or unreadable."""
    if gps.get(_GPS_ALTITUDE) is None:
        return None
    try:
        altitude = float(gps[_GPS_ALTITUDE])
    except TypeError, ValueError, ZeroDivisionError:
        return None
    if not math.isfinite(altitude):
        return None
    ref = gps.get(_GPS_ALTITUDE_REF)
    below = ref == 1 or (isinstance(ref, bytes) and ref[:1] == b"\x01")
    return -altitude if below else altitude


def _capture_location(exif: Image.Exif) -> MediaCaptureLocation | None:
    gps = exif.get_ifd(_GPS_IFD)
    latitude = _degrees(gps.get(_GPS_LATITUDE), gps.get(_GPS_LATITUDE_REF), ("N", "S"))
    longitude = _degrees(gps.get(_GPS_LONGITUDE), gps.get(_GPS_LONGITUDE_REF), ("E", "W"))
    if latitude is None or longitude is None:
        return None
    try:
        return MediaCaptureLocation(latitude=latitude, longitude=longitude, altitude=_altitude(gps))
    except ValidationError:
        return None


# EXIF orientations 5 to 8 turn the image a quarter, swapping its sides.
_QUARTER_TURNS = {5, 6, 7, 8}
_TAG_ORIENTATION = 0x0112


def _header_orientation(image: Image.Image) -> int | None:
    """The EXIF orientation where the header alone carries it, else None."""
    tags = getattr(image, "tag_v2", None)
    if tags is not None:
        return tags.get(_TAG_ORIENTATION)
    raw = image.info.get("exif")
    if not isinstance(raw, bytes):
        return None
    exif = Image.Exif()
    exif.load(raw)
    return exif.get(_TAG_ORIENTATION)


# Formats whose decoders already report, and decode, the image as displayed.
_ORIENTED_ON_OPEN = {"TIFF", "HEIF"}


def _displayed_size(image: Image.Image, orientation: object) -> tuple[int, int]:
    """Width and height as the image is displayed, after its orientation."""
    width, height = image.size
    if image.format in _ORIENTED_ON_OPEN or orientation not in _QUARTER_TURNS:
        return width, height
    return height, width


def _header_properties(image: Image.Image, source_path: Path) -> MediaProperties:
    """Media type and dimensions, read from the header without decoding."""
    try:
        orientation = _header_orientation(image)
    except Exception:  # noqa: BLE001 -- malformed EXIF leaves the stored orientation
        orientation = None
    width, height = _displayed_size(image, orientation)
    return MediaProperties(media_type=_media_type(image, source_path), width=width, height=height)


def _properties(image: Image.Image, source_path: Path) -> MediaProperties:
    """The image's intrinsic properties; an unreadable fact is left unset."""
    fields: dict = {"media_type": _media_type(image, source_path)}
    try:
        exif = image.getexif()
    except Exception:  # noqa: BLE001 -- malformed EXIF leaves the facts unset
        exif = Image.Exif()
    fields["width"], fields["height"] = _displayed_size(image, exif.get(_TAG_ORIENTATION))
    for name, extract in (
        ("capture_time", _capture_time),
        ("capture_location", _capture_location),
        ("capture_device", _capture_device),
    ):
        try:
            fields[name] = extract(exif)
        except Exception:  # noqa: BLE001 -- one malformed fact does not hide the rest
            fields[name] = None
    try:
        return MediaProperties(**fields)
    except ValidationError:
        return MediaProperties(
            media_type=fields["media_type"], width=fields["width"], height=fields["height"]
        )


def _raster(image: Image.Image) -> Image.Image:
    """The first frame, upright, flattened onto white in a mode tesseract reads."""
    image.seek(0)
    try:
        upright = ImageOps.exif_transpose(image)
    except Exception:  # noqa: BLE001 -- malformed orientation leaves the frame as stored
        upright = image
    if "A" not in upright.getbands() and "transparency" not in upright.info:
        # Nothing to flatten: convert once rather than through RGBA.
        return upright if upright.mode in ("L", "RGB") else upright.convert("RGB")
    frame = upright.convert("RGBA")
    canvas = Image.new("RGB", frame.size, "white")
    canvas.paste(frame, mask=frame.getchannel("A"))
    return canvas


def _ocr(
    image: Image.Image, source_path: Path, timeout: float
) -> tuple[list[list[str]], str | None]:
    """OCR the first frame. Returns the block texts and a limitation, if any."""
    dpi_info = image.info.get("dpi")
    try:
        dpi: int | None = round(float(dpi_info[0])) if dpi_info else None
    except TypeError, ValueError, IndexError, OverflowError:
        dpi = None
    if dpi is not None and dpi < _MIN_DECLARED_DPI:
        dpi = None
    with ocr_tempdir_off_tmp():
        scratch = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        scratch.close()
    raster = Path(scratch.name)
    try:
        try:
            _raster(image).save(raster, format="PNG")
        except OSError as exc:
            # The scratch raster is a path this adapter created, so the message
            # names the caller's file in its place.
            detail = respell_created_path(str(exc), raster, source_path)
            raise ValueError(f"Failed to write the OCR raster for {source_path}: {detail}") from exc
        try:
            tsv = _run_tesseract(raster, dpi, timeout)
        except subprocess.TimeoutExpired:
            return [], "ocr_timeout"
        except (OSError, RuntimeError) as exc:
            detail = respell_created_path(str(exc), raster, source_path)
            detail = redact_temp_base(detail, str(raster.parent), source_path)
            logger.warning("OCR failed for %s: %s", source_path, detail)
            return [], "ocr_failed"
        return _passages_from_tsv(tsv), None
    finally:
        raster.unlink(missing_ok=True)


# What Pillow and its plugins raise for damaged image data. A damaged image is
# unreadable, whatever exception its decoder happens to raise.
_DECODE_ERRORS = (
    OSError,
    ValueError,
    SyntaxError,
    TypeError,
    IndexError,
    KeyError,
    EOFError,
    RuntimeError,
    struct.error,
)


def _extract(
    raw: bytes, source_path: Path, max_pixels: int, timeout: float
) -> tuple[MediaProperties, list[list[str]], tuple[str, ...]]:
    """Decode, describe and OCR the image. Blocking; runs on the OCR executor."""
    try:
        image = Image.open(SourceBytes(raw, source_path), formats=_FORMATS)
    except Image.DecompressionBombError:
        # Pillow refuses to open an image this large at all, so only the
        # declared encoding, read from the name, can be reported.
        media_type = _EXTENSION_MEDIA_TYPES.get(
            source_path.suffix.lower(), "application/octet-stream"
        )
        return MediaProperties(media_type=media_type), [], ("max_pixels",)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        if is_disk_fault(exc):
            raise
        raise SourceReadError(f"Failed to read image {source_path}: {exc}") from exc
    with image:
        width, height = image.size
        if width * height > max_pixels:
            # Header facts only: reading EXIF can decode the whole image.
            return _header_properties(image, source_path), [], ("max_pixels",)
        try:
            image.load()
            # Counting frames walks the later frames in some formats, so some
            # damage to them is found here, whether or not OCR then runs.
            # Later frames are otherwise neither decoded nor validated.
            frames = 1 if image.format == "MPO" else getattr(image, "n_frames", 1)
        except _DECODE_ERRORS as exc:
            if is_disk_fault(exc):
                raise
            raise SourceReadError(f"Failed to decode image {source_path}: {exc}") from exc
        properties = _properties(image, source_path)
        if not _tesseract_available():
            # No frame was read, so the frame limitation does not apply.
            return properties, [], ("ocr_unavailable",)
        limitations: list[str] = []
        blocks, limitation = _ocr(image, source_path, timeout)
        if limitation:
            limitations.append(limitation)
        # An MPO's later frames are previews and depth maps of the same scene.
        if frames > 1:
            limitations.append("additional_frames_not_extracted")
        return properties, blocks, tuple(limitations)


class ImageAdapter(SourceAdapter):
    """Still images: OCR text as sections, intrinsic properties as facts."""

    VERSION = "1.0.0"
    EXTENSIONS = [".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff"]

    def check_config(self, config: dict | None) -> None:
        super().check_config(config)
        positive_int(config, "max_pixels", _DEFAULT_MAX_PIXELS)
        positive_int(config, "ocr_timeout_seconds", _DEFAULT_OCR_TIMEOUT_SECONDS)

    def effective_config(self, config: dict | None) -> dict:
        """Include internal defaults through the same resolvers projection uses."""
        return {
            **super().effective_config(config),
            "max_pixels": positive_int(config, "max_pixels", _DEFAULT_MAX_PIXELS),
            "ocr_timeout_seconds": positive_int(
                config, "ocr_timeout_seconds", _DEFAULT_OCR_TIMEOUT_SECONDS
            ),
        }

    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        self.check_config(config)
        max_pixels = positive_int(config, "max_pixels", _DEFAULT_MAX_PIXELS)
        timeout = positive_int(config, "ocr_timeout_seconds", _DEFAULT_OCR_TIMEOUT_SECONDS)
        try:
            raw = source_path.read_bytes()
        except OSError as exc:
            if is_disk_fault(exc):
                raise
            raise SourceReadError(f"Failed to read image {source_path}: {exc}") from exc
        loop = asyncio.get_running_loop()
        properties, paragraphs, limitations = await loop.run_in_executor(
            get_ocr_executor(), _extract, raw, source_path, max_pixels, float(timeout)
        )
        blocks = ["\n".join(block) for block in paragraphs]
        labels = [f"Text block {n}" for n in range(1, len(blocks) + 1)]
        headings = [
            HeadingNode(1, label, label, text, paragraph_starts=paragraph_starts(block))
            for label, text, block in zip(labels, blocks, paragraphs, strict=True)
        ]
        return ProjectionResult(
            text="\n\n".join(
                f"# {label}\n\n{block}" for label, block in zip(labels, blocks, strict=True)
            ),
            headings=headings,
            content_hash=hashlib.sha256(raw).hexdigest(),
            adapter_version=self.VERSION,
            title=source_path.stem,
            metadata={
                "source_modified_at": datetime.fromtimestamp(
                    source_path.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
            },
            projection_complete=not limitations,
            projection_limitations=limitations,
            media_properties=properties,
        )
