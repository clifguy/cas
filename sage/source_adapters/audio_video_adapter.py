"""Audio and video source adapters (CAS-ADR-061).

A recording is retained unaltered: the adapters read it and never rewrite it.
They derive no text from it. A recording's only derived facts are its
intrinsic properties, reported as a system-populated ``MediaProperties``
record:

- the media type;
- the playing time and the overall bit rate;
- each audio and video track, with its codec and stream figures;
- displayed dimensions;
- capture time, location and device, where the recording declares them.

The projection is empty and declares the source to have no text dimensions,
so ingestion records them as not applicable. Text about a recording, such as a
transcript, is a separate document linked to it by an edge.

A file is admitted only when its first bytes are the container its extension
names. Structure comes from the bounded header readers in
``_media_containers``; audio stream figures come from tinytag. Neither decodes
the coded stream. A recognized container whose metadata is damaged is still
admitted, with the facts that could be read.
"""

import asyncio
import hashlib
import logging
from abc import abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from pydantic import ValidationError
from tinytag import TinyTag

from sage.models.schemas import MediaCaptureLocation, MediaProperties, MediaTrack
from sage.source_adapters import _media_containers as containers
from sage.source_adapters.base import ProjectionResult, SourceAdapter, SourceReadError

logger = logging.getLogger(__name__)

_HASH_CHUNK_BYTES = 1024 * 1024
_HEAD_BYTES = 64


@dataclass(frozen=True)
class _Format:
    family: str
    media_type: str


_AUDIO_FORMATS = {
    ".mp3": _Format("mpeg_audio", "audio/mpeg"),
    ".m4a": _Format("iso_bmff", "audio/mp4"),
    ".wav": _Format("wave", "audio/wav"),
    ".flac": _Format("flac", "audio/flac"),
    ".ogg": _Format("ogg", "audio/ogg"),
    ".oga": _Format("ogg", "audio/ogg"),
    ".opus": _Format("ogg", "audio/ogg"),
}
_VIDEO_FORMATS = {
    ".mp4": _Format("iso_bmff", "video/mp4"),
    ".m4v": _Format("iso_bmff", "video/mp4"),
    ".mov": _Format("iso_bmff", "video/quicktime"),
    ".webm": _Format("ebml", "video/webm"),
    ".mkv": _Format("ebml", "video/x-matroska"),
}
# Families that may follow an ID3v2 tag.
_ID3_PREFIXED = {"mpeg_audio", "flac"}

_OGG_CODECS = (
    (b"\x01vorbis", "vorbis"),
    (b"OpusHead", "opus"),
    (b"\x7fFLAC", "flac"),
    (b"Speex   ", "speex"),
    (b"\x80theora", "theora"),
)
_WAVE_CODECS = {1: "pcm", 3: "pcm_float"}
# ISO base media sample entries whose version-0/1 channel count is a placeholder.
_COMPRESSED_ENTRY_CODECS = frozenset({"mp4a", "alac"})
_WAVE_EXTENSIBLE = 0xFFFE
_MAX_RIFF_CHUNKS = 64


def _identify(handle: BinaryIO, source_path: Path, expected: _Format) -> int:
    """Refuse a file that is not ``expected``'s container; return its start offset."""
    head = handle.read(_HEAD_BYTES)
    offset = 0
    if expected.family in _ID3_PREFIXED:
        handle.seek(0)
        offset = containers.id3v2_length(handle.read(10))
        if offset:
            handle.seek(offset)
            head = handle.read(_HEAD_BYTES)
    family = containers.sniff(head)
    if family != expected.family:
        raise SourceReadError(
            f"Failed to read recording {source_path}: its bytes are not a "
            f"{source_path.suffix.lower()} container"
        )
    return offset


def _sha256(handle: BinaryIO) -> str:
    handle.seek(0)
    digest = hashlib.sha256()
    while chunk := handle.read(_HASH_CHUNK_BYTES):
        digest.update(chunk)
    return digest.hexdigest()


def _ogg_codec(handle: BinaryIO) -> str:
    handle.seek(0)
    page = handle.read(27 + 255)
    if len(page) < 27:
        return "unknown"
    segments = page[26]
    packet = page[27 + segments : 27 + segments + 8]
    for signature, codec in _OGG_CODECS:
        if packet.startswith(signature[: len(packet)]) and len(packet) >= len(signature):
            return codec
    return "unknown"


def _wave_codec(handle: BinaryIO) -> str:
    offset = 12
    handle.seek(0, 2)
    size = handle.tell()
    for _ in range(_MAX_RIFF_CHUNKS):
        if offset + 8 > size:
            break
        handle.seek(offset)
        header = handle.read(8)
        chunk_id, chunk_size = header[:4], int.from_bytes(header[4:8], "little")
        if chunk_id == b"fmt ":
            fmt = handle.read(min(chunk_size, 40))
            if len(fmt) < 2:
                break
            tag = int.from_bytes(fmt[:2], "little")
            if tag == _WAVE_EXTENSIBLE and len(fmt) >= 26:
                tag = int.from_bytes(fmt[24:26], "little")
            return _WAVE_CODECS.get(tag, f"wav_format_0x{tag:04x}")
        offset += 8 + chunk_size + (chunk_size & 1)
    return "unknown"


def _mpeg_codec(handle: BinaryIO, offset: int) -> tuple[str, tuple[int, int] | None]:
    """The codec and the (sample rate, channels) of the first frame header."""
    handle.seek(offset)
    head = handle.read(4)
    layer = containers.mpeg_audio_layer(head)
    return (f"mp{layer}" if layer else "unknown"), containers.mpeg_audio_figures(head)


def _positive(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None
    return number if number > 0 and number == number and number != float("inf") else None


def _positive_int(value: object) -> int | None:
    number = _positive(value)
    return round(number) if number is not None else None


# Upper bounds past which a header figure is taken as damage rather than a
# description: a hostile or corrupt header can declare any integer, and a
# record carrying one would not fit a reader's 64-bit integer.
_PLAUSIBLE_LIMITS = {
    "width": 1 << 16,
    "height": 1 << 16,
    "duration_seconds": 1e9,
    "bitrate_bps": 10**12,
    "sample_rate_hz": 10**8,
    "channels": 255,
    "bit_depth": 64,
    "frame_rate": 10**4,
}


def _screened(fields: dict) -> dict:
    """``fields`` with every figure past its plausible bound left unset."""
    return {
        name: None
        if name in _PLAUSIBLE_LIMITS and value is not None and value > _PLAUSIBLE_LIMITS[name]
        else value
        for name, value in fields.items()
    }


def _track(fields: dict) -> MediaTrack | None:
    """A track record; any invalid figure drops the figures, an invalid codec the track."""
    fields = _screened(fields)
    try:
        return MediaTrack(**fields)
    except ValidationError:
        pass
    try:
        return MediaTrack(kind=fields["kind"], codec=fields["codec"])
    except ValidationError:
        return None


def _location(text: str | None) -> MediaCaptureLocation | None:
    if not text:
        return None
    point = containers.parse_iso6709(text)
    if point is None:
        return None
    latitude, longitude, altitude = point
    try:
        return MediaCaptureLocation(latitude=latitude, longitude=longitude, altitude=altitude)
    except ValidationError:
        return None


def _container_tracks(facts: containers.ContainerFacts) -> list[MediaTrack]:
    tracks = []
    for found in facts.reported_tracks():
        fields: dict = {"kind": found.kind, "codec": found.codec}
        if found.kind == "audio":
            fields.update(
                sample_rate_hz=found.sample_rate_hz,
                channels=found.channels,
                bit_depth=found.bit_depth,
            )
        else:
            fields["frame_rate"] = found.frame_rate
        track = _track(fields)
        if track is not None:
            tracks.append(track)
    return tracks


_MAX_REPORTED_TRACKS = next(
    rule.max_length
    for rule in MediaProperties.model_fields["tracks"].metadata
    if getattr(rule, "max_length", None) is not None
)


def _properties(fields: dict) -> MediaProperties:
    """The record; a value it refuses is left unset rather than failing it."""
    # A container with more tracks than a record reports keeps the first.
    fields = _screened({**fields, "tracks": fields.get("tracks", [])[:_MAX_REPORTED_TRACKS]})
    # Displayed dimensions are reported as a pair or not at all.
    if fields.get("width") is None or fields.get("height") is None:
        fields["width"] = fields["height"] = None
    try:
        return MediaProperties(**fields)
    except ValidationError:
        pass
    media_type = fields["media_type"]
    kept = {"media_type": media_type}
    for name, value in fields.items():
        if name == "media_type" or value is None:
            continue
        try:
            MediaProperties(media_type=media_type, **{name: value})
        except ValidationError:
            continue
        kept[name] = value
    return MediaProperties(**kept)


#: Bytes the audio figure reader may read from one file. Its seeks are free,
#: so a well-formed file costs a few kilobytes of headers; the bound stops a
#: frame scan through damaged or padded MPEG audio, an Ogg packet walk, or a
#: header declaring the whole file. An Ogg stream's duration is read from its
#: last page instead. Module-level so a test can narrow it.
FIGURE_READ_BUDGET_BYTES = 2 * 1024 * 1024


class _BoundedReader:
    """A read-only view of a file that reports end of file past its budget."""

    def __init__(self, handle: BinaryIO, budget: int) -> None:
        self._handle = handle
        self._remaining = budget
        self.bytes_read = 0
        # Whether the budget cut a read short; figures read from a clipped
        # view describe only its prefix.
        self.clipped = False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0 or size > self._remaining:
            size = self._remaining
            self.clipped = True
        data = self._handle.read(size)
        self._remaining -= len(data)
        self.bytes_read += len(data)
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._handle.seek(offset, whence)

    def tell(self) -> int:
        return self._handle.tell()


def _describe_audio(source_path: Path, expected: _Format) -> tuple[str, MediaProperties]:
    with source_path.open("rb") as handle:
        offset = _identify(handle, source_path, expected)
        facts: containers.ContainerFacts | None = None
        audio: containers.TrackFacts | None = None
        frame: tuple[int, int] | None = None
        if expected.family == "iso_bmff":
            facts = containers.read_iso_bmff(handle, source_path.stat().st_size)
            audio = next((t for t in facts.reported_tracks() if t.kind == "audio"), None)
            codec = audio.codec if audio is not None else "unknown"
        elif expected.family == "wave":
            codec = _wave_codec(handle)
        elif expected.family == "ogg":
            codec = _ogg_codec(handle)
        elif expected.family == "flac":
            codec = "flac"
        else:
            codec, frame = _mpeg_codec(handle, offset)
        size = source_path.stat().st_size
        ogg_seconds = containers.ogg_duration(handle, size) if expected.family == "ogg" else None
        handle.seek(0)
        tag, clipped = None, False
        # ISO base media audio is described by its own reader alone: the
        # library reads QuickTime sound descriptions at fixed offsets that
        # only the plain ISO layout satisfies.
        if expected.family != "iso_bmff":
            try:
                reader = _BoundedReader(handle, FIGURE_READ_BUDGET_BYTES)
                tag = TinyTag.get(file_obj=reader, tags=False)
                clipped = reader.clipped
            except Exception as exc:  # noqa: BLE001 -- a reader failure costs only the figures
                logger.debug("Audio stream figures unavailable for %s: %s", source_path, exc)
        content_hash = _sha256(handle)
    fields: dict = {"media_type": expected.media_type}
    # An Ogg stream whose first codec is Theora is a video bitstream.
    track: dict = {"kind": "video" if codec == "theora" else "audio", "codec": codec}
    if tag is not None and track["kind"] == "audio":
        # MPEG audio is measured by scanning frames and Ogg by walking pages,
        # so a clipped read's duration and average rate describe only a
        # prefix. WAV and FLAC take both from headers read before any
        # clipping.
        measured = not (clipped and expected.family in ("mpeg_audio", "ogg"))
        if measured:
            fields["duration_seconds"] = _positive(tag.duration)
        bitrate = _positive(tag.bitrate) if measured else None
        fields["bitrate_bps"] = round(bitrate * 1000) if bitrate is not None else None
        track.update(
            sample_rate_hz=_positive_int(tag.samplerate),
            channels=_positive_int(tag.channels),
            bit_depth=_positive_int(tag.bitdepth),
        )
    if expected.family == "ogg" and track["kind"] == "audio":
        # The last page's granule position gives the whole stream's playing
        # time. Where the tail gives none, a whole (unclipped) library reading
        # stands. Either way the average rate is the file's size over it.
        seconds = _positive(ogg_seconds) or fields.get("duration_seconds")
        fields["duration_seconds"] = seconds
        fields["bitrate_bps"] = _positive_int(size * 8 / seconds) if seconds else None
    if frame is not None:
        # The first frame header the stream was identified by is the stream's
        # own declaration; the library's figures can come from a later false
        # header in damaged audio.
        track["sample_rate_hz"], track["channels"] = frame
    if facts is not None:
        if audio is not None:
            # A compressed entry's version-0/1 channel count, and an Apple
            # Lossless entry's rate, are placeholders: only a configuration or
            # a version-2 description declares them.
            compressed = audio.codec in _COMPRESSED_ENTRY_CODECS
            if audio.channels_configured or not compressed:
                track["channels"] = audio.channels
            if audio.sample_rate_configured or audio.codec != "alac":
                track["sample_rate_hz"] = audio.sample_rate_hz
            track["bit_depth"] = audio.bit_depth
        seconds = _positive(facts.duration_seconds)
        fields["duration_seconds"] = seconds
        fields["bitrate_bps"] = _positive_int(size * 8 / seconds) if seconds else None
        fields["capture_time"] = facts.capture_time
        fields["capture_location"] = _location(facts.location)
        fields["capture_device"] = facts.device
    built = _track(track)
    fields["tracks"] = [built] if built is not None else []
    return content_hash, _properties(fields)


def _describe_video(source_path: Path, expected: _Format) -> tuple[str, MediaProperties]:
    size = source_path.stat().st_size
    with source_path.open("rb") as handle:
        _identify(handle, source_path, expected)
        reader = containers.read_iso_bmff if expected.family == "iso_bmff" else containers.read_ebml
        facts = reader(handle, size)
        content_hash = _sha256(handle)
    duration = _positive(facts.duration_seconds)
    fields = {
        "media_type": expected.media_type,
        "width": facts.width,
        "height": facts.height,
        "duration_seconds": duration,
        "bitrate_bps": _positive_int(size * 8 / duration) if duration else None,
        "tracks": _container_tracks(facts),
        "capture_time": facts.capture_time,
        "capture_location": _location(facts.location),
        "capture_device": facts.device,
    }
    return content_hash, _properties(fields)


class _RecordingAdapter(SourceAdapter):
    """Shared projection: an empty, text-free projection carrying properties."""

    VERSION = "1.0.0"
    _FORMATS: dict[str, _Format] = {}

    @abstractmethod
    def _describe(self, source_path: Path, expected: _Format) -> tuple[str, MediaProperties]:
        """Identify the file as ``expected``'s container and describe it."""

    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        self.check_config(config)
        expected = self._FORMATS.get(source_path.suffix.lower())
        if expected is None:
            raise SourceReadError(
                f"Failed to read recording {source_path}: "
                f"{source_path.suffix.lower() or 'no extension'} is not an admitted format"
            )
        loop = asyncio.get_running_loop()
        try:
            content_hash, properties = await loop.run_in_executor(
                None, self._describe, source_path, expected
            )
        except OSError as exc:
            raise SourceReadError(f"Failed to read recording {source_path}: {exc}") from exc
        return ProjectionResult(
            text="",
            headings=[],
            content_hash=content_hash,
            adapter_version=self.VERSION,
            title=source_path.stem,
            metadata={
                "source_modified_at": datetime.fromtimestamp(
                    source_path.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
            },
            projection_complete=True,
            media_properties=properties,
            text_bearing=False,
        )


class AudioAdapter(_RecordingAdapter):
    """Audio recordings: intrinsic properties only, no text dimensions."""

    EXTENSIONS = list(_AUDIO_FORMATS)
    _FORMATS = _AUDIO_FORMATS

    def _describe(self, source_path: Path, expected: _Format) -> tuple[str, MediaProperties]:
        return _describe_audio(source_path, expected)


class VideoAdapter(_RecordingAdapter):
    """Video recordings: intrinsic properties only, no text dimensions."""

    EXTENSIONS = list(_VIDEO_FORMATS)
    _FORMATS = _VIDEO_FORMATS

    def _describe(self, source_path: Path, expected: _Format) -> tuple[str, MediaProperties]:
        return _describe_video(source_path, expected)
