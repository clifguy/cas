"""Header readers for media containers (CAS-ADR-061).

Two readers describe a recording from its container structure, never from its
coded stream:

- ``read_iso_bmff`` walks ISO base media boxes (MP4, MOV, M4A): the movie
  header, each track's header, media header, handler and first sample entry,
  the time-to-sample table, and the QuickTime user-data and ``mdta`` metadata
  atoms that carry capture location, time and device.
- ``read_ebml`` walks EBML elements (WebM, Matroska): the segment information
  and the track entries.

Both seek over boxes or elements they do not need, so media data is skipped,
not read. Every read is charged against ``READ_BUDGET_BYTES``, and nesting and
element counts are capped. A walk that reaches a limit, a truncated file or a
malformed structure stops there and keeps the facts already read. A reader
never raises for damaged input, but a fault of the disk is raised, since the
facts it hides are in the file.

``sniff`` names the container family a file's first bytes declare, so an
adapter admits only a file whose bytes are the container its extension names.
"""

import re
import struct
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import BinaryIO

from sage.source_adapters.base import is_disk_fault

# The most bytes one walk reads. Header structures of ordinary recordings are
# far smaller; the largest, a long variable-frame-rate time-to-sample table,
# stays within it.
READ_BUDGET_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 16
MAX_NODES = 4096
# The most bytes read from one leaf box or master element.
_MAX_LEAF_BYTES = 1024 * 1024
# The most bytes read from one metadata value.
_MAX_VALUE_BYTES = 4096

_EPOCH_1904 = datetime(1904, 1, 1, tzinfo=timezone.utc)
_EPOCH_2001 = datetime(2001, 1, 1, tzinfo=timezone.utc)
# Header times before this are encoder placeholders, not capture times.
_EARLIEST_CAPTURE = datetime(1970, 1, 2, tzinfo=timezone.utc)


@dataclass
class TrackFacts:
    """One track's declared facts; any may be unknown."""

    kind: str | None = None
    codec: str | None = None
    width: int | None = None
    height: int | None = None
    quarter_turn: bool = False
    sample_rate_hz: int | None = None
    channels: int | None = None
    bit_depth: int | None = None
    frame_rate: float | None = None
    # ISO base media bookkeeping for the frame rate.
    timescale: int | None = None
    media_duration: int | None = None
    sample_count: int | None = None


@dataclass
class ContainerFacts:
    """What a container header declares about its recording."""

    duration_seconds: float | None = None
    capture_time: datetime | None = None
    location: str | None = None
    make: str | None = None
    model: str | None = None
    tracks: list[TrackFacts] = field(default_factory=list)

    def reported_tracks(self) -> list[TrackFacts]:
        """Audio and video tracks with a known codec, in container order."""
        return [t for t in self.tracks if t.kind in ("audio", "video") and t.codec]

    @property
    def width(self) -> int | None:
        video = self._first_video()
        if video is None or not video.width or not video.height:
            return None
        return video.height if video.quarter_turn else video.width

    @property
    def height(self) -> int | None:
        video = self._first_video()
        if video is None or not video.width or not video.height:
            return None
        return video.width if video.quarter_turn else video.height

    @property
    def device(self) -> str | None:
        parts = [p.strip() for p in (self.make, self.model) if p and p.strip()]
        return " ".join(parts) or None

    def _first_video(self) -> TrackFacts | None:
        return next((t for t in self.reported_tracks() if t.kind == "video"), None)


class _Stop(Exception):
    """The walk reached a limit or the end of readable structure."""


class _Source:
    """Bounded random access over a seekable binary file."""

    def __init__(self, handle: BinaryIO, size: int) -> None:
        self._handle = handle
        self.size = size
        self.bytes_read = 0
        self.nodes = 0

    def read(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        if self.bytes_read + length > READ_BUDGET_BYTES:
            raise _Stop("read budget exhausted")
        self._handle.seek(offset)
        data = self._handle.read(length)
        self.bytes_read += len(data)
        return data

    def count_node(self) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise _Stop("node limit reached")


def sniff(head: bytes) -> str | None:
    """The container family ``head``, a file's first bytes, declares."""
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "ebml"
    if len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"):
        return "iso_bmff"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wave"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS":
        return "ogg"
    if mpeg_audio_layer(head) is not None:
        return "mpeg_audio"
    return None


_MPEG_RATES = (44100, 48000, 32000)


def mpeg_audio_figures(head: bytes) -> tuple[int, int] | None:
    """The sample rate and channel count an MPEG audio frame header declares."""
    if mpeg_audio_layer(head) is None:
        return None
    version = (head[1] >> 3) & 0b11  # 3: MPEG-1, 2: MPEG-2, 0: MPEG-2.5
    rate = _MPEG_RATES[(head[2] >> 2) & 0b11] >> {3: 0, 2: 1, 0: 2}[version]
    return rate, 1 if head[3] >> 6 == 0b11 else 2


#: Bytes read from the end of an Ogg file to find its last page. A page is at
#: most 65,307 bytes, so this holds at least one whole page.
OGG_TAIL_BYTES = 128 * 1024


def ogg_duration(handle: BinaryIO, size: int) -> float | None:
    """The playing time of an Ogg file's first logical stream, from its last page.

    Reads the first page, for the stream's serial number and identification
    header, and a bounded tail of the file, for the last granule position
    that stream declares. Vorbis, Opus, FLAC and Speex streams are understood.
    """
    handle.seek(0)
    first = handle.read(27 + 255 + 64)
    if len(first) < 27 or not first.startswith(b"OggS"):
        return None
    serial = first[14:18]
    # The first page's segment table bounds its packet.
    segments = first[26]
    body = 27 + segments
    packet = first[body : body + sum(first[27:body])]
    if packet.startswith(b"\x01vorbis") and len(packet) >= 16:
        rate, skip = int.from_bytes(packet[12:16], "little"), 0
    elif packet.startswith(b"OpusHead") and len(packet) >= 12:
        rate, skip = 48000, int.from_bytes(packet[10:12], "little")
    elif packet.startswith(b"Speex   ") and len(packet) >= 40:
        rate, skip = int.from_bytes(packet[36:40], "little"), 0
    elif packet.startswith(b"\x7fFLAC") and len(packet) >= 30:
        info = packet[17:]
        rate, skip = (info[10] << 12) | (info[11] << 4) | (info[12] >> 4), 0
    else:
        return None
    if rate <= 0:
        return None
    start = max(0, size - OGG_TAIL_BYTES)
    handle.seek(start)
    tail = handle.read(size - start)
    position = len(tail)
    while (position := tail.rfind(b"OggS", 0, position)) >= 0:
        header = tail[position : position + 27]
        if len(header) == 27 and header[4] == 0 and header[14:18] == serial:
            granule = int.from_bytes(header[6:14], "little", signed=True)
            if granule >= 0:
                samples = granule - skip
                return samples / rate if samples > 0 else None
    return None


def mpeg_audio_layer(head: bytes) -> int | None:
    """The layer (1 to 3) of an MPEG audio frame header at ``head``, else None."""
    if len(head) < 4 or head[0] != 0xFF or head[1] & 0xE0 != 0xE0:
        return None
    version = (head[1] >> 3) & 0b11
    layer = (head[1] >> 1) & 0b11
    bitrate = head[2] >> 4
    rate = (head[2] >> 2) & 0b11
    if version == 0b01 or layer == 0 or bitrate == 0b1111 or rate == 0b11:
        return None
    return 4 - layer


def id3v2_length(head: bytes) -> int:
    """Bytes taken by an ID3v2 tag at the start of ``head``, else 0."""
    if len(head) < 10 or head[:3] != b"ID3" or any(b & 0x80 for b in head[6:10]):
        return 0
    size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
    footer = 10 if head[5] & 0x10 else 0
    return 10 + size + footer


# ---------------------------------------------------------------------------
# ISO base media
# ---------------------------------------------------------------------------

_ISO_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"edts", b"dinf"}
_QT_TEXT_ATOMS = {b"\xa9xyz": "location", b"\xa9mak": "make", b"\xa9mod": "model"}
_MDTA_KEYS = {
    "com.apple.quicktime.location.ISO6709": "location",
    "com.apple.quicktime.creationdate": "creationdate",
    "com.apple.quicktime.make": "make",
    "com.apple.quicktime.model": "model",
}


def read_iso_bmff(handle: BinaryIO, size: int) -> ContainerFacts:
    """Describe an ISO base media file from its boxes. Never raises for damage."""
    facts = ContainerFacts()
    state = _IsoState(facts)
    source = _Source(handle, size)
    try:
        _walk_boxes(source, 0, size, 0, state)
    except (_Stop, struct.error, ValueError, IndexError, OSError, ArithmeticError) as exc:
        if is_disk_fault(exc):
            raise
    state.finish()
    return facts


class _IsoState:
    def __init__(self, facts: ContainerFacts) -> None:
        self.facts = facts
        self.track: TrackFacts | None = None
        self.header_created: datetime | None = None
        self.declared_created: datetime | None = None

    def finish(self) -> None:
        for track in self.facts.tracks:
            if (
                track.kind == "video"
                and track.sample_count
                and track.timescale
                and track.media_duration
            ):
                track.frame_rate = track.sample_count * track.timescale / track.media_duration
        self.facts.capture_time = self.declared_created or self.header_created


def _walk_boxes(source: _Source, start: int, end: int, depth: int, state: _IsoState) -> None:
    if depth > MAX_DEPTH:
        raise _Stop("nesting limit reached")
    offset = start
    while offset + 8 <= end:
        source.count_node()
        header = source.read(offset, 16)
        if len(header) < 8:
            raise _Stop("truncated box header")
        box_size, kind = struct.unpack(">I4s", header[:8])
        header_size = 8
        if box_size == 1:
            if len(header) < 16:
                raise _Stop("truncated large box header")
            box_size = struct.unpack(">Q", header[8:16])[0]
            header_size = 16
        elif box_size == 0:
            box_size = end - offset
        if box_size < header_size:
            raise _Stop("malformed box size")
        # A box running past its parent, or the file, is read to that end and
        # is the last box at this level.
        box_end = min(offset + box_size, end)
        _visit_box(source, kind, offset + header_size, box_end, depth, state)
        offset = box_end


def _visit_box(
    source: _Source, kind: bytes, start: int, end: int, depth: int, state: _IsoState
) -> None:
    if kind == b"trak":
        state.track = TrackFacts()
        state.facts.tracks.append(state.track)
        _walk_boxes(source, start, end, depth + 1, state)
        state.track = None
    elif kind in _ISO_CONTAINERS:
        _walk_boxes(source, start, end, depth + 1, state)
    elif kind == b"meta":
        _read_meta(source, start, end, depth, state)
    elif kind == b"stts" and state.track is not None:
        _read_stts(source, start, end, state.track)
    elif kind in _QT_TEXT_ATOMS:
        _read_text_atom(source, kind, start, end, state)
    elif kind in (b"mvhd", b"tkhd", b"mdhd", b"hdlr", b"stsd"):
        data = source.read(start, min(end - start, _MAX_LEAF_BYTES))
        _LEAF_READERS[kind](data, state)


def _full_box_version(data: bytes) -> int:
    return data[0]


def _read_mvhd(data: bytes, state: _IsoState) -> None:
    if _full_box_version(data) == 1:
        created, _, timescale, duration = struct.unpack(">QQIQ", data[4:32])
        unknown = duration == 0xFFFFFFFFFFFFFFFF
    else:
        created, _, timescale, duration = struct.unpack(">IIII", data[4:20])
        unknown = duration == 0xFFFFFFFF
    if timescale and not unknown:
        state.facts.duration_seconds = duration / timescale
    moment = _after_epoch(_EPOCH_1904, seconds=created) if created else None
    if moment is not None and moment >= _EARLIEST_CAPTURE:
        state.header_created = moment


def _after_epoch(epoch: datetime, **offset: int) -> datetime | None:
    """``epoch`` plus ``offset``, or None when no calendar date holds it."""
    try:
        return epoch + timedelta(**offset)
    except OverflowError:
        return None


def _read_tkhd(data: bytes, state: _IsoState) -> None:
    if state.track is None:
        return
    base = 52 if _full_box_version(data) == 1 else 40
    a, b, _u, c, d = struct.unpack(">5i", data[base : base + 20])
    width, height = struct.unpack(">II", data[base + 36 : base + 44])
    state.track.width = width >> 16 or None
    state.track.height = height >> 16 or None
    state.track.quarter_turn = abs(b) > abs(a) and abs(c) > abs(d)


def _read_mdhd(data: bytes, state: _IsoState) -> None:
    if state.track is None:
        return
    if _full_box_version(data) == 1:
        timescale, duration = struct.unpack(">IQ", data[20:32])
    else:
        timescale, duration = struct.unpack(">II", data[12:20])
    state.track.timescale = timescale or None
    state.track.media_duration = duration or None


def _read_hdlr(data: bytes, state: _IsoState) -> None:
    if state.track is None:
        return
    # QuickTime also places a data handler (``alis``, ``url ``) in ``minf``;
    # only a media handler names the track's kind.
    kind = {b"vide": "video", b"soun": "audio"}.get(data[8:12])
    if kind is not None:
        state.track.kind = kind


def _read_stsd(data: bytes, state: _IsoState) -> None:
    track = state.track
    if track is None:
        return
    count = struct.unpack(">I", data[4:8])[0]
    if not count:
        return
    entry_size, entry_type = struct.unpack(">I4s", data[8:16])
    entry = data[16 : 8 + entry_size]
    track.codec = _fourcc(entry_type)
    if track.kind == "video" and len(entry) >= 28:
        width, height = struct.unpack(">HH", entry[24:28])
        track.width = track.width or width or None
        track.height = track.height or height or None
    elif track.kind == "audio" and len(entry) >= 28:
        _read_audio_entry(track, entry_type, entry, iso_version=data[0])


# QuickTime PCM codes whose sample-size field is the stream's width (8 or 16).
_PCM_SIZED = frozenset({b"sowt", b"twos", b"raw ", b"NONE"})
# QuickTime PCM codes whose width the code fixes; their sample-size field
# reads 16 whatever the width.
_PCM_WIDTHS = {b"in24": 24, b"in32": 32, b"fl32": 32, b"fl64": 64}
# ISO base media PCM, whose rate above 65,535 Hz is in an ``srat`` box and
# whose width is in a ``pcmC`` box.
_ISO_PCM = frozenset({b"ipcm", b"fpcm"})
# Codes whose version-0 entry channel count is the stream's own. Any other
# code's is a placeholder (ISO base media writes 2 whatever the layout), so
# its count comes from a configuration box or is left unset.
_ENTRY_COUNT_CODES = (
    _PCM_SIZED | _PCM_WIDTHS.keys() | _ISO_PCM | {b"ulaw", b"alaw", b"ima4", b".mp3"}
)
# Codes whose version-0/1 channel count is a placeholder even in a QuickTime
# version-1 description: the decoder configuration declares the layout.
_CONFIGURED = frozenset({b"mp4a", b"alac", b"fLaC"})
# Codes whose entry rate is a placeholder; the configuration declares it.
_RATE_FROM_CONFIGURATION = frozenset({b"alac", b"fLaC"})
# An entry rate below this is not an audio rate: a code that writes its rate
# as a 32-bit integer reads as a few hertz in the 16.16 field.
_MIN_ENTRY_RATE = 1000
# Opus is always decoded at 48 kHz, whatever input rate the entry records.
_OPUS_RATE = 48000


def _read_audio_entry(track: TrackFacts, entry_type: bytes, entry: bytes, iso_version: int) -> None:
    """Record only the figures an audio sample entry declares authoritatively.

    A sample entry carries a channel count, a sample size and a 16.16 rate
    whatever its codec, and for many codecs they are placeholders. A
    version-2 description states its figures; a QuickTime version-1
    description's count is the stream's. In a version-0 entry the count is
    recorded only for the codes that make it the stream's, the sample size
    only for PCM, and the rate unless the codec makes it a placeholder or it
    is no audio rate. A codec's configuration box (AAC, Apple Lossless,
    FLAC, ISO PCM, Opus) overrides the entry; any figure not declared is left
    unset.
    """
    # A QuickTime sound description's version is the entry's own; an ISO
    # ``stsd`` of version 1 holds ISO version-1 entries, laid out as version 0.
    version = struct.unpack(">H", entry[8:10])[0] if iso_version == 0 else 0
    if version == 2 and len(entry) < 64:
        # A cut-short version-2 description: its fixed fields are constants,
        # not figures, so nothing is recorded.
        return
    if version == 2:
        rate = struct.unpack(">d", entry[32:40])[0]
        track.sample_rate_hz = round(rate) if 0 < rate < 1e7 else None
        track.channels = struct.unpack(">I", entry[40:44])[0] or None
        if entry_type == b"lpcm":
            track.bit_depth = struct.unpack(">I", entry[48:52])[0] or None
        children = 64
    else:
        channels, size = struct.unpack(">HH", entry[16:20])
        rate = struct.unpack(">I", entry[24:28])[0] >> 16
        # The 16.16 field saturates; 65,535 means "more than this field holds".
        track.sample_rate_hz = rate if _MIN_ENTRY_RATE <= rate < 0xFFFF else None
        # A QuickTime version-1 description's count is the stream's; a
        # version-0 entry's only for the codes that make it so.
        trusted = entry_type in _ENTRY_COUNT_CODES or version == 1
        track.channels = (channels or None) if trusted else None
        if entry_type in _PCM_SIZED:
            track.bit_depth = size or None
        if entry_type in _CONFIGURED:
            track.channels = None
        if entry_type in _RATE_FROM_CONFIGURATION:
            track.sample_rate_hz = None
        children = 44 if version == 1 else 28
    if entry_type in _PCM_WIDTHS:
        track.bit_depth = _PCM_WIDTHS[entry_type]
    elif entry_type in _ISO_PCM:
        srat = _child_box(entry, children, b"srat")
        if srat is not None and len(srat) >= 8:
            track.sample_rate_hz = struct.unpack(">I", srat[4:8])[0] or None
        pcmc = _child_box(entry, children, b"pcmC")
        if pcmc is not None and len(pcmc) >= 6:
            track.bit_depth = pcmc[5] or None
    elif entry_type == b"mp4a":
        track.channels = _aac_channels(entry, children) or track.channels
    elif entry_type == b"alac":
        channels, rate, depth = _alac_config(entry, children)
        track.channels = channels or track.channels
        track.sample_rate_hz = rate or track.sample_rate_hz
        track.bit_depth = depth
    elif entry_type == b"fLaC":
        channels, rate, depth = _flac_config(entry, children)
        track.channels = channels or track.channels
        track.sample_rate_hz = rate or track.sample_rate_hz
        track.bit_depth = depth
    elif entry_type == b"Opus":
        dops = _child_box(entry, children, b"dOps")
        # Version (1), then the output channel count (1).
        if dops is not None and len(dops) >= 2 and dops[0] == 0:
            track.channels = dops[1] or track.channels
        track.sample_rate_hz = _OPUS_RATE


def _flac_config(entry: bytes, offset: int) -> tuple[int | None, int | None, int | None]:
    """The channel count, sample rate and bit depth a ``dfLa`` STREAMINFO declares."""
    payload = _child_box(entry, offset, b"dfLa")
    # Version and flags (4), then a metadata block header (4) whose type is
    # STREAMINFO (0), then STREAMINFO.
    if payload is None or len(payload) < 22 or payload[4] & 0x7F != 0:
        return None, None, None
    info = payload[8:]
    rate = (info[10] << 12) | (info[11] << 4) | (info[12] >> 4)
    channels = ((info[12] >> 1) & 0x07) + 1
    depth = (((info[12] & 0x01) << 4) | (info[13] >> 4)) + 1
    return channels, rate or None, depth


# AAC channel configurations 1 to 7, 11 and 12; 7 and 12 are 7.1 layouts of
# eight channels, 11 is 6.1. Configuration 0 defers to a program config
# element, which is not read, so the count is left unset.
_AAC_CHANNELS = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 8, 11: 7, 12: 8}


def _descriptor(data: bytes, offset: int) -> tuple[int, int, int]:
    """An MPEG-4 descriptor's tag, payload offset and payload length."""
    tag = data[offset]
    length = 0
    offset += 1
    for _ in range(4):
        byte = data[offset]
        offset += 1
        length = (length << 7) | (byte & 0x7F)
        if not byte & 0x80:
            break
    return tag, offset, length


def _child_box(entry: bytes, offset: int, wanted: bytes, *, in_wave: bool = True) -> bytes | None:
    """The payload of the first ``wanted`` box among a sample entry's children.

    QuickTime nests a decoder configuration in a ``wave`` atom; that one level
    is searched too, and no deeper.
    """
    wave = None
    while offset + 8 <= len(entry):
        size, kind = struct.unpack(">I4s", entry[offset : offset + 8])
        if size < 8:
            break
        if kind == wanted:
            return entry[offset + 8 : offset + size]
        if kind == b"wave" and wave is None:
            wave = entry[offset + 8 : offset + size]
        offset += size
    if in_wave and wave is not None:
        return _child_box(wave, 0, wanted, in_wave=False)
    return None


def _alac_config(entry: bytes, offset: int) -> tuple[int | None, int | None, int | None]:
    """The channel count, sample rate and bit depth an Apple Lossless configuration declares."""
    cookie = _child_box(entry, offset, b"alac")
    # Version and flags (4), frame length (4), five one-byte fields, the
    # channel count, maximum run (2), maximum frame bytes (4), average bit
    # rate (4), then the sample rate (4).
    if cookie is None or len(cookie) < 28:
        return None, None, None
    rate = struct.unpack(">I", cookie[24:28])[0]
    return cookie[13] or None, rate if 0 < rate < 10_000_000 else None, cookie[9] or None


def _aac_channels(entry: bytes, offset: int) -> int | None:
    """The channel count an ``esds`` box's AAC configuration declares."""
    payload = _child_box(entry, offset, b"esds")
    if payload is None:
        return None
    esds = payload[4:]  # after the box's version and flags
    try:
        tag, body, _ = _descriptor(esds, 0)
        if tag != 0x03:
            return None
        flags = esds[body + 2]
        body += 3
        if flags & 0x80:
            body += 2
        if flags & 0x40:
            body += 1 + esds[body]
        if flags & 0x20:
            body += 2
        tag, body, _ = _descriptor(esds, body)
        if tag != 0x04:
            return None
        tag, body, _ = _descriptor(esds, body + 13)
        if tag != 0x05:
            return None
        bits = int.from_bytes(esds[body : body + 4].ljust(4, b"\x00"), "big")
        position = 5
        if bits >> 27 == 31:
            position += 6
        frequency = (bits >> (32 - position - 4)) & 0xF
        position += 4
        if frequency == 15:
            position += 24
            bits = int.from_bytes(esds[body : body + 8].ljust(8, b"\x00"), "big")
            return _AAC_CHANNELS.get((bits >> (64 - position - 4)) & 0xF)
        return _AAC_CHANNELS.get((bits >> (32 - position - 4)) & 0xF)
    except IndexError:
        return None


def _fourcc(raw: bytes) -> str | None:
    text = raw.decode("latin-1")
    if all(" " <= ch <= "~" for ch in text) and text.strip():
        return text.rstrip()
    return None


_LEAF_READERS = {
    b"mvhd": _read_mvhd,
    b"tkhd": _read_tkhd,
    b"mdhd": _read_mdhd,
    b"hdlr": _read_hdlr,
    b"stsd": _read_stsd,
}


def _read_stts(source: _Source, start: int, end: int, track: TrackFacts) -> None:
    head = source.read(start, 8)
    count = struct.unpack(">I", head[4:8])[0]
    count = min(count, (end - start - 8) // 8)
    total = 0
    offset = start + 8
    remaining = count
    while remaining:
        batch = min(remaining, 8192)
        data = source.read(offset, batch * 8)
        if len(data) < batch * 8:
            return
        total += sum(struct.unpack(f">{batch * 2}I", data)[0::2])
        offset += batch * 8
        remaining -= batch
    track.sample_count = total or None


def _read_text_atom(source: _Source, kind: bytes, start: int, end: int, state: _IsoState) -> None:
    data = source.read(start, min(end - start, _MAX_VALUE_BYTES))
    length = struct.unpack(">H", data[:2])[0]
    text = data[4 : 4 + length].decode("utf-8", errors="replace").rstrip("\x00")
    name = _QT_TEXT_ATOMS[kind]
    if getattr(state.facts, name) is None:
        setattr(state.facts, name, text)


def _read_meta(source: _Source, start: int, end: int, depth: int, state: _IsoState) -> None:
    """A metadata atom: only QuickTime ``mdta`` keys are read."""
    head = source.read(start, 4)
    if head == b"\x00\x00\x00\x00":
        # ISO's meta is a full box; QuickTime's is a plain atom.
        start += 4
    children = _child_boxes(source, start, end, depth + 1)
    if b"hdlr" not in children or b"keys" not in children or b"ilst" not in children:
        return
    hdlr_start, hdlr_end = children[b"hdlr"]
    if source.read(hdlr_start + 8, 4) != b"mdta":
        return
    keys_start, keys_end = children[b"keys"]
    keys = source.read(keys_start, min(keys_end - keys_start, _MAX_LEAF_BYTES))
    wanted: dict[int, str] = {}
    offset, index = 8, 1
    for _ in range(struct.unpack(">I", keys[4:8])[0]):
        key_size = struct.unpack(">I", keys[offset : offset + 4])[0]
        if key_size < 8:
            break
        key = keys[offset + 8 : offset + key_size].decode("utf-8", errors="replace")
        if key in _MDTA_KEYS:
            wanted[index] = _MDTA_KEYS[key]
        offset += key_size
        index += 1
    ilst_start, ilst_end = children[b"ilst"]
    for item, (item_start, item_end) in _child_box_list(source, ilst_start, ilst_end, depth + 2):
        name = wanted.get(struct.unpack(">I", item)[0])
        if name is None:
            continue
        data = source.read(item_start, min(item_end - item_start, _MAX_VALUE_BYTES))
        # A ``data`` atom: size, type, then a type indicator and a locale.
        if len(data) < 16 or data[4:8] != b"data" or data[8:12] != b"\x00\x00\x00\x01":
            continue
        size = struct.unpack(">I", data[:4])[0]
        value = data[16:size].decode("utf-8", errors="replace")
        if name == "creationdate":
            state.declared_created = _declared_time(value)
        else:
            setattr(state.facts, name, value)


def _child_box_list(
    source: _Source, start: int, end: int, depth: int
) -> list[tuple[bytes, tuple[int, int]]]:
    if depth > MAX_DEPTH:
        raise _Stop("nesting limit reached")
    boxes = []
    offset = start
    while offset + 8 <= end:
        source.count_node()
        box_size, kind = struct.unpack(">I4s", source.read(offset, 8))
        if box_size < 8:
            break
        box_end = min(offset + box_size, end)
        boxes.append((kind, (offset + 8, box_end)))
        offset = box_end
    return boxes


def _child_boxes(source: _Source, start: int, end: int, depth: int) -> dict[bytes, tuple[int, int]]:
    found: dict[bytes, tuple[int, int]] = {}
    for kind, span in _child_box_list(source, start, end, depth):
        found.setdefault(kind, span)
    return found


def _declared_time(value: str) -> datetime | None:
    """A declared capture time, only when it carries its UTC offset."""
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


_ISO6709 = re.compile(
    r"^(?P<lat>[+-]\d{2}(?:\.\d+)?)(?P<lon>[+-]\d{3}(?:\.\d+)?)(?P<alt>[+-]\d+(?:\.\d+)?)?"
    r"(?:CRS[A-Za-z0-9_:]*)?/?$"
)


def parse_iso6709(text: str) -> tuple[float, float, float | None] | None:
    """Latitude, longitude and altitude from an ISO 6709 decimal-degree point."""
    match = _ISO6709.match(text.strip())
    if match is None:
        return None
    altitude = match["alt"]
    return float(match["lat"]), float(match["lon"]), float(altitude) if altitude else None


# ---------------------------------------------------------------------------
# EBML
# ---------------------------------------------------------------------------

_EBML_HEADER = 0x1A45DFA3
_SEGMENT = 0x18538067
_INFO = 0x1549A966
_TRACKS = 0x1654AE6B
_TRACK_ENTRY = 0xAE
_CLUSTER = 0x1F43B675
_UNKNOWN = -1


def _vint(data: bytes, offset: int, *, keep_marker: bool) -> tuple[int, int]:
    """A variable-length integer at ``offset``: its value and byte length."""
    first = data[offset]
    if first == 0:
        raise ValueError("invalid EBML variable-length integer")
    length = 9 - first.bit_length()
    raw = int.from_bytes(data[offset : offset + length], "big")
    if len(data) < offset + length:
        raise ValueError("truncated EBML variable-length integer")
    if keep_marker:
        return raw, length
    value = raw & ((1 << (7 * length)) - 1)
    if value == (1 << (7 * length)) - 1:
        return _UNKNOWN, length
    return value, length


def _element_header(data: bytes, offset: int) -> tuple[int, int, int]:
    """An element's id, data size (``_UNKNOWN`` if unknown) and header length."""
    element_id, id_length = _vint(data, offset, keep_marker=True)
    size, size_length = _vint(data, offset + id_length, keep_marker=False)
    return element_id, size, id_length + size_length


def _children(data: bytes) -> list[tuple[int, bytes]]:
    """The child elements of an in-memory master element; stops at damage."""
    children = []
    offset = 0
    try:
        while offset < len(data):
            element_id, size, header = _element_header(data, offset)
            if size == _UNKNOWN:
                break
            start = offset + header
            children.append((element_id, data[start : start + size]))
            offset = start + size
    except ValueError, IndexError:
        pass
    return children


def _uint(data: bytes) -> int:
    return int.from_bytes(data, "big") if 0 < len(data) <= 8 else 0


def _float(data: bytes) -> float | None:
    if len(data) == 4:
        return struct.unpack(">f", data)[0]
    if len(data) == 8:
        return struct.unpack(">d", data)[0]
    return None


def read_ebml(handle: BinaryIO, size: int) -> ContainerFacts:
    """Describe a WebM or Matroska file from its elements. Never raises for damage."""
    facts = ContainerFacts()
    source = _Source(handle, size)
    try:
        _walk_ebml(source, facts)
    except (_Stop, struct.error, ValueError, IndexError, OSError, ArithmeticError) as exc:
        if is_disk_fault(exc):
            raise
    return facts


def _walk_ebml(source: _Source, facts: ContainerFacts) -> None:
    offset = 0
    while offset < source.size:
        source.count_node()
        element_id, element_size, header = _element_header(source.read(offset, 12), offset=0)
        start = offset + header
        if element_id == _SEGMENT:
            end = (
                source.size if element_size == _UNKNOWN else min(start + element_size, source.size)
            )
            _walk_segment(source, start, end, facts)
            return
        if element_size == _UNKNOWN:
            return
        offset = start + element_size


def _walk_segment(source: _Source, start: int, end: int, facts: ContainerFacts) -> None:
    offset = start
    timecode_scale = 1_000_000
    duration: float | None = None
    while offset < end:
        source.count_node()
        element_id, element_size, header = _element_header(source.read(offset, 12), offset=0)
        body = offset + header
        if element_id == _CLUSTER or element_size == _UNKNOWN:
            # Media data: the header elements precede it.
            break
        if element_id in (_INFO, _TRACKS):
            data = source.read(body, min(element_size, end - body, _MAX_LEAF_BYTES))
            if element_id == _INFO:
                timecode_scale, duration = _read_info(data, facts, timecode_scale, duration)
            else:
                _read_tracks(data, facts)
        offset = body + element_size
    if duration is not None and duration >= 0 and timecode_scale:
        facts.duration_seconds = duration * timecode_scale / 1_000_000_000


def _read_info(
    data: bytes, facts: ContainerFacts, timecode_scale: int, duration: float | None
) -> tuple[int, float | None]:
    for element_id, value in _children(data):
        if element_id == 0x2AD7B1:
            timecode_scale = _uint(value) or timecode_scale
        elif element_id == 0x4489:
            duration = _float(value)
        elif element_id == 0x4461 and len(value) == 8:
            nanoseconds = int.from_bytes(value, "big", signed=True)
            moment = _after_epoch(_EPOCH_2001, microseconds=nanoseconds // 1000)
            if moment is not None and moment >= _EARLIEST_CAPTURE:
                facts.capture_time = moment
    return timecode_scale, duration


def _read_tracks(data: bytes, facts: ContainerFacts) -> None:
    for element_id, entry in _children(data):
        if element_id != _TRACK_ENTRY:
            continue
        track = TrackFacts()
        for child_id, value in _children(entry):
            if child_id == 0x83:
                track.kind = {1: "video", 2: "audio"}.get(_uint(value))
            elif child_id == 0x86:
                codec = value.decode("ascii", errors="replace").rstrip("\x00")
                track.codec = codec or None
            elif child_id == 0x23E383:
                frame_ns = _uint(value)
                track.frame_rate = 1_000_000_000 / frame_ns if frame_ns else None
            elif child_id == 0xE0:
                display: dict[int, int] = {}
                for video_id, video_value in _children(value):
                    if video_id == 0xB0:
                        track.width = _uint(video_value) or None
                    elif video_id == 0xBA:
                        track.height = _uint(video_value) or None
                    elif video_id in (0x54B0, 0x54BA, 0x54B2):
                        display[video_id] = _uint(video_value)
                # Display dimensions in pixels (DisplayUnit 0, the default)
                # are the presentation size; PixelWidth/Height are coded.
                if display.get(0x54B2, 0) == 0 and display.get(0x54B0) and display.get(0x54BA):
                    track.width, track.height = display[0x54B0], display[0x54BA]
            elif child_id == 0xE1:
                for audio_id, audio_value in _children(value):
                    if audio_id == 0xB5:
                        rate = _float(audio_value)
                        track.sample_rate_hz = round(rate) if rate and 0 < rate < 1e7 else None
                    elif audio_id == 0x9F:
                        track.channels = _uint(audio_value) or None
                    elif audio_id == 0x6264:
                        track.bit_depth = _uint(audio_value) or None
        facts.tracks.append(track)
