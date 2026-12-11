"""Byte-level builders for audio and video container fixtures.

Each builder assembles a minimal but well-formed file from the container's
published layout: ISO base media boxes (ISO/IEC 14496-12, with the QuickTime
metadata atoms), EBML elements (RFC 8794 and the Matroska element table),
RIFF/WAVE chunks, FLAC metadata blocks, Ogg pages (RFC 3533) and MPEG audio
frame headers. Payloads that a header reader never decodes, such as sample
data, are zero-filled.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# ISO base media file format
# ---------------------------------------------------------------------------

_EPOCH_1904 = datetime(1904, 1, 1, tzinfo=timezone.utc)


def box(kind: bytes, payload: bytes = b"") -> bytes:
    assert len(kind) == 4
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def full_box(kind: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return box(kind, struct.pack(">I", (version << 24) | flags) + payload)


def seconds_since_1904(moment: datetime | None) -> int:
    if moment is None:
        return 0
    return int((moment - _EPOCH_1904).total_seconds())


_IDENTITY = (0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
_ROTATIONS = {
    0: _IDENTITY,
    90: (0, 0x00010000, 0, -0x00010000, 0, 0, 0, 0, 0x40000000),
    180: (-0x00010000, 0, 0, 0, -0x00010000, 0, 0, 0, 0x40000000),
    270: (0, -0x00010000, 0, 0x00010000, 0, 0, 0, 0, 0x40000000),
}


def _matrix(rotation: int) -> bytes:
    return struct.pack(">9i", *_ROTATIONS[rotation])


@dataclass
class Track:
    kind: str  # "video" or "audio"
    codec: bytes  # sample entry code, e.g. b"avc1", b"mp4a"
    timescale: int
    sample_count: int
    sample_delta: int
    width: int = 0
    height: int = 0
    sample_rate: int = 0
    channels: int = 0
    rotation: int = 0
    stts_entries: list[tuple[int, int]] | None = None
    # The channel layout a decoder configuration (AAC ``esds`` or ALAC
    # cookie) declares, when it differs from the sample entry's placeholder.
    configured_channels: int | None = None
    # Likewise for the sample rate an Apple Lossless configuration declares.
    configured_sample_rate: int | None = None
    # QuickTime writes a data handler (``alis``) in the media information.
    data_handler: bool = False
    # 1 writes a QuickTime version-1 sound description (four packet fields
    # follow the version-0 fields); 2 a version-2 one (64-bit rate).
    sound_version: int = 0
    # Nests the ALAC configuration inside a QuickTime ``wave`` atom.
    alac_in_wave: bool = False
    # Wraps the decoder configuration in this many further ``wave`` atoms.
    wave_depth: int = 1
    # Further child boxes appended to the sample entry (e.g. ``dfLa``, ``srat``).
    extra_children: bytes = b""
    # The ``stsd`` box version; 1 holds ISO version-1 sample entries.
    stsd_version: int = 0
    # Writes this raw 32-bit value in the entry's rate field instead of the
    # 16.16 rate (encoders write 48000 or 44100 there for higher rates).
    entry_rate_field: int | None = None
    # A version-2 description's bits per channel.
    v2_bits: int = 16
    # Truncates the ALAC configuration's payload to this many bytes.
    alac_cookie_length: int | None = None
    # Nests the AAC ``esds`` inside a QuickTime ``wave`` atom.
    esds_in_wave: bool = False

    @property
    def duration(self) -> int:
        if self.stts_entries is not None:
            return sum(count * delta for count, delta in self.stts_entries)
        return self.sample_count * self.sample_delta


def _configured_channels(track: Track) -> int:
    if track.configured_channels is not None:
        return track.configured_channels
    return track.channels


def _sample_entry(track: Track) -> bytes:
    head = b"\x00" * 6 + struct.pack(">H", 1)
    if track.kind == "video":
        body = (
            b"\x00" * 16
            + struct.pack(">HH", track.width, track.height)
            + struct.pack(">II", 0x00480000, 0x00480000)
            + b"\x00" * 4
            + struct.pack(">H", 1)
            + b"\x00" * 32
            + struct.pack(">Hh", 0x0018, -1)
        )
    else:
        body = (
            b"\x00" * 8
            + struct.pack(">HH", track.channels, 16)
            + b"\x00" * 4
            # The 16.16 field cannot hold a rate past 65,535; this writes it
            # saturated unless the track names the field's value.
            + struct.pack(
                ">I",
                track.entry_rate_field
                if track.entry_rate_field is not None
                else min(track.sample_rate, 0xFFFF) << 16,
            )
        )
        if track.sound_version == 1 and track.stsd_version == 1:
            # An ISO version-1 entry: version field 1, no QuickTime extension.
            body = struct.pack(">H", 1) + body[2:]
        elif track.sound_version == 1:
            body = struct.pack(">H", 1) + body[2:] + struct.pack(">IIII", 1024, 0, 0, 2)
        if track.sound_version == 2:
            body = (
                struct.pack(">H", 2)
                + b"\x00" * 6
                + struct.pack(">HHhHII", 3, 16, -2, 0, 0x00010000, 72)
                + struct.pack(">dI", float(track.sample_rate), track.channels)
                + struct.pack(">IIIII", 0x7F000000, track.v2_bits, 0, 0, 1024)
            )
        if track.codec == b"mp4a":
            config = _esds(track)
            if track.esds_in_wave:
                for _ in range(track.wave_depth):
                    config = box(b"wave", config)
            body += config
        elif track.codec == b"alac":
            cookie = full_box(
                b"alac",
                struct.pack(
                    ">IBBBBBBHIII",
                    4096,
                    0,
                    16,
                    40,
                    10,
                    14,
                    _configured_channels(track),
                    255,
                    0,
                    0,
                    track.configured_sample_rate or track.sample_rate,
                )[: track.alac_cookie_length],
            )
            body += box(b"wave", cookie) if track.alac_in_wave else cookie
        body += track.extra_children
    return box(track.codec, head + body)


def _descriptor(tag: int, payload: bytes) -> bytes:
    return bytes([tag, len(payload)]) + payload


def _esds(track: Track) -> bytes:
    """An MPEG-4 elementary stream descriptor for AAC LC."""
    frequency_index = {96000: 0, 88200: 1, 64000: 2, 48000: 3, 44100: 4, 32000: 5}.get(
        track.sample_rate, 3
    )
    channels = _configured_channels(track)
    config = ((2 << 11) | (frequency_index << 7) | (channels << 3)).to_bytes(2, "big")
    decoder = _descriptor(
        0x04,
        bytes([0x40, 0x15])
        + b"\x00\x00\x00"
        + struct.pack(">II", 128000, 128000)
        + _descriptor(0x05, config),
    )
    es = _descriptor(0x03, struct.pack(">HB", 1, 0) + decoder + _descriptor(0x06, b"\x02"))
    return full_box(b"esds", es)


def trak(track: Track, track_id: int, movie_timescale: int, *, cut: int | None = None) -> bytes:
    movie_duration = track.duration * movie_timescale // track.timescale
    width = track.width << 16 if track.kind == "video" else 0
    height = track.height << 16 if track.kind == "video" else 0
    tkhd = full_box(
        b"tkhd",
        struct.pack(">IIIII", 0, 0, track_id, 0, movie_duration)
        + b"\x00" * 8
        + struct.pack(">hhhH", 0, 0, 0x0100 if track.kind == "audio" else 0, 0)
        + _matrix(track.rotation)
        + struct.pack(">II", width, height),
        flags=3,
    )
    mdhd = full_box(
        b"mdhd", struct.pack(">IIII", 0, 0, track.timescale, track.duration) + b"\x55\xc4\x00\x00"
    )
    handler = b"vide" if track.kind == "video" else b"soun"
    hdlr = full_box(b"hdlr", b"\x00" * 4 + handler + b"\x00" * 12 + b"\x00")
    stsd = full_box(
        b"stsd", struct.pack(">I", 1) + _sample_entry(track), version=track.stsd_version
    )
    entries = track.stts_entries or [(track.sample_count, track.sample_delta)]
    stts = full_box(
        b"stts",
        struct.pack(">I", len(entries)) + b"".join(struct.pack(">II", c, d) for c, d in entries),
    )
    stbl = box(b"stbl", stsd + stts)
    data_handler = b""
    if track.data_handler:
        data_handler = full_box(b"hdlr", b"dhlr" + b"alis" + b"\x00" * 12 + b"\x00")
    minf = box(b"minf", data_handler + stbl)
    mdia = box(b"mdia", mdhd + hdlr + minf)
    whole = box(b"trak", tkhd + mdia)
    return whole if cut is None else whole[:cut]


def mvhd(timescale: int, duration: int, created: datetime | None) -> bytes:
    stamp = seconds_since_1904(created)
    return full_box(
        b"mvhd",
        struct.pack(">IIII", stamp, stamp, timescale, duration)
        + struct.pack(">IH", 0x00010000, 0x0100)
        + b"\x00" * 10
        + _matrix(0)
        + b"\x00" * 24
        + struct.pack(">I", 3),
    )


def xyz_atom(text: str) -> bytes:
    raw = text.encode("utf-8")
    return box(b"\xa9xyz", struct.pack(">HH", len(raw), 0x15C7) + raw)


def mdta_meta(items: dict[str, str]) -> bytes:
    """A QuickTime ``meta`` atom carrying ``mdta`` keys and their UTF-8 values."""
    hdlr = full_box(b"hdlr", b"\x00" * 4 + b"mdta" + b"\x00" * 12 + b"\x00")
    entries = b"".join(
        struct.pack(">I", 8 + len(key.encode())) + b"mdta" + key.encode() for key in items
    )
    keys = full_box(b"keys", struct.pack(">I", len(items)) + entries)
    ilst = box(
        b"ilst",
        b"".join(
            box(
                struct.pack(">I", index),
                box(b"data", struct.pack(">II", 1, 0) + value.encode("utf-8")),
            )
            for index, value in enumerate(items.values(), start=1)
        ),
    )
    # QuickTime's meta atom is a plain atom, not a full box.
    return box(b"meta", hdlr + keys + ilst)


@dataclass
class Movie:
    brand: bytes = b"isom"
    timescale: int = 600
    duration: int = 6006  # 10.01 s at 600
    created: datetime | None = None
    tracks: list[Track] = field(default_factory=list)
    xyz: str | None = None
    metadata: dict[str, str] | None = None
    mdat_bytes: int = 64
    mdat_first: bool = False
    extra_moov: bytes = b""
    cut_track: tuple[int, int] | None = None  # (track index, byte length kept)

    def moov(self) -> bytes:
        parts = [mvhd(self.timescale, self.duration, self.created)]
        for index, track in enumerate(self.tracks):
            cut = None
            if self.cut_track is not None and self.cut_track[0] == index:
                cut = self.cut_track[1]
            parts.append(trak(track, index + 1, self.timescale, cut=cut))
            if cut is not None:
                return box(b"moov", b"".join(parts))[: 8 + sum(len(p) for p in parts)]
        udta = b""
        if self.xyz is not None:
            udta = box(b"udta", xyz_atom(self.xyz))
        meta = mdta_meta(self.metadata) if self.metadata else b""
        return box(b"moov", b"".join(parts) + udta + meta + self.extra_moov)

    def bytes(self) -> bytes:
        ftyp = box(b"ftyp", self.brand + struct.pack(">I", 0x200) + self.brand + b"mp41")
        mdat = box(b"mdat", b"\x00" * self.mdat_bytes)
        moov = self.moov()
        if self.cut_track is not None:
            # A truncated file ends inside moov.
            return ftyp + mdat + moov
        return ftyp + (mdat + moov if self.mdat_first else moov + mdat)


def hd_video(**overrides) -> Track:
    values = dict(
        kind="video",
        codec=b"avc1",
        timescale=30000,
        sample_count=300,
        sample_delta=1001,
        width=1920,
        height=1080,
    )
    values.update(overrides)
    return Track(**values)


def stereo_aac(**overrides) -> Track:
    values = dict(
        kind="audio",
        codec=b"mp4a",
        timescale=48000,
        sample_count=470,
        sample_delta=1024,
        sample_rate=48000,
        channels=2,
    )
    values.update(overrides)
    return Track(**values)


# ---------------------------------------------------------------------------
# EBML (WebM and Matroska)
# ---------------------------------------------------------------------------

EBML_UNKNOWN_SIZE = b"\x01\xff\xff\xff\xff\xff\xff\xff"
_EPOCH_2001 = datetime(2001, 1, 1, tzinfo=timezone.utc)


def ebml_size(length: int) -> bytes:
    return b"\x01" + length.to_bytes(7, "big")


def element(element_id: int, payload: bytes) -> bytes:
    raw_id = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    return raw_id + ebml_size(len(payload)) + payload


def uint(element_id: int, value: int, width: int = 4) -> bytes:
    return element(element_id, value.to_bytes(width, "big"))


def sint(element_id: int, value: int) -> bytes:
    return element(element_id, value.to_bytes(8, "big", signed=True))


def float8(element_id: int, value: float) -> bytes:
    return element(element_id, struct.pack(">d", value))


def string(element_id: int, value: str) -> bytes:
    return element(element_id, value.encode("ascii"))


def ebml_header(doc_type: str) -> bytes:
    return element(0x1A45DFA3, string(0x4282, doc_type) + uint(0x4287, 4, 1) + uint(0x4285, 2, 1))


def ebml_info(
    *, timecode_scale: int = 1_000_000, duration: float | None = None, date: datetime | None = None
) -> bytes:
    body = uint(0x2AD7B1, timecode_scale)
    if duration is not None:
        body += float8(0x4489, duration)
    if date is not None:
        body += sint(0x4461, int((date - _EPOCH_2001).total_seconds() * 1_000_000_000))
    return element(0x1549A966, body)


def ebml_video_track(
    number: int,
    codec: str,
    width: int,
    height: int,
    default_duration: int | None = None,
    display: tuple[int, int] | None = None,
    display_unit: int | None = None,
) -> bytes:
    body = uint(0xD7, number, 1) + uint(0x83, 1, 1) + string(0x86, codec)
    if default_duration is not None:
        body += uint(0x23E383, default_duration)
    video = uint(0xB0, width, 2) + uint(0xBA, height, 2)
    if display is not None:
        video += uint(0x54B0, display[0], 2) + uint(0x54BA, display[1], 2)
    if display_unit is not None:
        video += uint(0x54B2, display_unit, 1)
    body += element(0xE0, video)
    return element(0xAE, body)


def ebml_audio_track(number: int, codec: str, rate: float, channels: int) -> bytes:
    body = uint(0xD7, number, 1) + uint(0x83, 2, 1) + string(0x86, codec)
    body += element(0xE1, float8(0xB5, rate) + uint(0x9F, channels, 1))
    return element(0xAE, body)


def ebml_tracks(*entries: bytes) -> bytes:
    return element(0x1654AE6B, b"".join(entries))


def matroska(
    doc_type: str,
    children: bytes,
    *,
    unknown_size: bool = False,
    trailing: bytes = b"",
) -> bytes:
    size = EBML_UNKNOWN_SIZE if unknown_size else ebml_size(len(children) + len(trailing))
    return ebml_header(doc_type) + b"\x18\x53\x80\x67" + size + children + trailing


def cluster(payload_bytes: int, *, unknown_size: bool = False) -> bytes:
    size = EBML_UNKNOWN_SIZE if unknown_size else ebml_size(payload_bytes)
    return b"\x1f\x43\xb6\x75" + size + b"\x00" * payload_bytes


def standard_matroska(doc_type: str = "webm") -> bytes:
    children = ebml_info(
        duration=12345.0, date=datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    ) + ebml_tracks(
        ebml_video_track(1, "V_VP9", 1280, 720, default_duration=33_333_333),
        ebml_audio_track(2, "A_OPUS", 48000.0, 2),
    )
    return matroska(doc_type, children, trailing=cluster(32))


# ---------------------------------------------------------------------------
# RIFF/WAVE, FLAC, MPEG audio, Ogg
# ---------------------------------------------------------------------------


def wav(
    *,
    rate: int = 8000,
    channels: int = 1,
    bits: int = 16,
    seconds: float = 1.5,
    format_tag: int = 1,
    subformat: int | None = None,
) -> bytes:
    block_align = channels * bits // 8
    fmt = struct.pack("<HHIIHH", format_tag, channels, rate, rate * block_align, block_align, bits)
    if format_tag == 0xFFFE:
        guid_tail = b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
        fmt += struct.pack("<HHI", 22, bits, 0) + struct.pack("<H", subformat or 1) + guid_tail
    data = b"\x00" * int(rate * seconds) * block_align
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def flac(
    *, rate: int = 48000, channels: int = 2, bits: int = 24, seconds: float = 3.0, cut: int = 0
) -> bytes:
    samples = int(rate * seconds)
    packed = (rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36) | samples
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    block = bytes([0x80]) + len(info).to_bytes(3, "big") + info
    whole = b"fLaC" + block + b"\xff\xf8" + b"\x00" * 64
    return whole[: len(whole) - cut] if cut else whole


def mp3(*, frames: int = 77, layer_bits: int = 0b01, id3_bytes: int = 0) -> bytes:
    """MPEG-1 frames at 128 kb/s, 44.1 kHz, stereo (``layer_bits`` 01 is Layer III).

    ``id3_bytes`` prefixes an ID3v2 tag with that many bytes of tag body.
    """
    header = bytes([0xFF, 0xE0 | (0b11 << 3) | (layer_bits << 1) | 1, 0x90, 0x00])
    frame = header + b"\x00" * (417 - len(header))
    tag = b""
    if id3_bytes:
        size = bytes((id3_bytes >> shift) & 0x7F for shift in (21, 14, 7, 0))
        tag = b"ID3\x04\x00\x00" + size + b"\x00" * id3_bytes
    return tag + frame * frames


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def ogg_page(packet: bytes, *, sequence: int, granule: int, flags: int, serial: int = 7) -> bytes:
    segments = []
    remaining = len(packet)
    while remaining >= 255:
        segments.append(255)
        remaining -= 255
    segments.append(remaining)
    header = (
        b"OggS"
        + bytes([0, flags])
        + struct.pack("<qIII", granule, serial, sequence, 0)
        + bytes([len(segments)])
        + bytes(segments)
    )
    crc = _ogg_crc(header + packet)
    return header[:22] + struct.pack("<I", crc) + header[26:] + packet


def ogg(first_packet: bytes, second_packet: bytes, *, last_granule: int) -> bytes:
    return (
        ogg_page(first_packet, sequence=0, granule=0, flags=0x02)
        + ogg_page(second_packet, sequence=1, granule=0, flags=0)
        + ogg_page(b"\x00" * 32, sequence=2, granule=last_granule, flags=0x04)
    )


def ogg_vorbis(*, rate: int = 44100, channels: int = 2, seconds: float = 2.0) -> bytes:
    ident = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, channels, rate, 0, 128000, 0, 0xB8, 1)
    comment = b"\x03vorbis" + struct.pack("<I", 0) + struct.pack("<I", 0) + b"\x01"
    return ogg(ident, comment, last_granule=int(rate * seconds))


def ogg_opus(*, channels: int = 2, seconds: float = 2.0, pre_skip: int = 312) -> bytes:
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, channels, pre_skip, 48000, 0, 0)
    tags = b"OpusTags" + struct.pack("<I", 0) + struct.pack("<I", 0)
    return ogg(head, tags, last_granule=int(48000 * seconds) + pre_skip)


def ogg_flac() -> bytes:
    info = flac()[4:]  # STREAMINFO block header and body
    first = b"\x7fFLAC" + bytes([1, 0]) + struct.pack(">H", 0) + b"fLaC" + info[:38]
    return ogg(first, b"\x84\x00\x00\x00", last_granule=48000)


def ogg_speex() -> bytes:
    first = (
        b"Speex   "
        + b"1.2"
        + b"\x00" * 17
        + struct.pack("<IIIIIIIIIIII", 1, 80, 16000, 1, 4, 1, -1 & 0xFFFFFFFF, 320, 0, 0, 0, 0)
    )
    return ogg(first, b"\x00" * 8, last_granule=16000)
