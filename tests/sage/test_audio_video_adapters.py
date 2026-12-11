"""Audio and video source adapters (CAS-ADR-061): TEST-SAGE-AD-294 through AD-310.

Specifications are in ``tests/sage/adapter_tests.md`` section 15. Fixtures are
assembled byte by byte by ``tests/helpers/media_fixtures.py``; tinytag parses
the audio fixtures independently of the adapters' own container sniff.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage.models.enums import SourceType
from sage.models.schemas import MediaProperties, MediaTrack
from sage.source_adapters import _media_containers as containers
from sage.source_adapters import audio_video_adapter as av
from sage.source_adapters.audio_video_adapter import AudioAdapter, VideoAdapter
from sage.source_adapters.base import SourceReadError
from tests.helpers import media_fixtures as fx

_WHEN = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _m4a(codec: bytes = b"mp4a") -> bytes:
    rate = 48000 if codec == b"mp4a" else 44100
    track = fx.stereo_aac(
        codec=codec, timescale=rate, sample_rate=rate, sample_count=470, sample_delta=1024
    )
    return fx.Movie(brand=b"M4A ", timescale=rate, duration=470 * 1024, tracks=[track]).bytes()


def _alac(**overrides) -> fx.Track:
    values = dict(
        codec=b"alac", timescale=44100, sample_rate=44100, sample_count=470, sample_delta=4096
    )
    values.update(overrides)
    return fx.stereo_aac(**values)


def _movie(**overrides) -> fx.Movie:
    values = dict(tracks=[fx.hd_video(), fx.stereo_aac()], created=None)
    values.update(overrides)
    return fx.Movie(**values)


class _Counting(io.BytesIO):
    """A seekable reader that counts the bytes it hands out."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(size)
        self.bytes_read += len(chunk)
        return chunk


class _SparseReader:
    """A seekable reader over a logical file built from parts and zero runs."""

    def __init__(self, parts: list[bytes | int]) -> None:
        self._parts = parts
        self.size = sum(p if isinstance(p, int) else len(p) for p in parts)
        self._pos = 0
        self.bytes_read = 0

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self._pos, 2: self.size}[whence]
        self._pos = base + offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def read(self, size: int = -1) -> bytes:
        assert size is not None and size >= 0, "unbounded read"
        out = bytearray()
        start = 0
        for part in self._parts:
            length = part if isinstance(part, int) else len(part)
            lo, hi = max(self._pos, start), min(self._pos + size - len(out), start + length)
            if lo < hi:
                out += (
                    b"\x00" * (hi - lo) if isinstance(part, int) else part[lo - start : hi - start]
                )
            start += length
            if len(out) >= size:
                break
        self._pos += len(out)
        self.bytes_read += len(out)
        return bytes(out)


# ---------------------------------------------------------------------------
# AD-294: audio containers
# ---------------------------------------------------------------------------

_AUDIO_CASES = [
    # name, bytes, media type, duration, codec, rate, channels, bit depth
    ("a.mp3", fx.mp3(), "audio/mpeg", 77 * 1152 / 44100, "mp3", 44100, 2, None),
    ("a.m4a", _m4a(), "audio/mp4", 470 * 1024 / 48000, "mp4a", 48000, 2, None),
    ("a.wav", fx.wav(), "audio/wav", 1.5, "pcm", 8000, 1, 16),
    ("a.flac", fx.flac(), "audio/flac", 3.0, "flac", 48000, 2, 24),
    ("a.ogg", fx.ogg_vorbis(), "audio/ogg", 2.0, "vorbis", 44100, 2, None),
    ("a.opus", fx.ogg_opus(), "audio/ogg", 2.0, "opus", 48000, 2, None),
]


@pytest.mark.parametrize(
    "name,data,media_type,duration,codec,rate,channels,depth",
    _AUDIO_CASES,
    ids=[c[0] for c in _AUDIO_CASES],
)
async def test_ad_294_audio_containers_project_stream_figures(
    tmp_path, name, data, media_type, duration, codec, rate, channels, depth
):
    """AD-294: Each audio container reports its duration, codec and stream figures."""
    path = _write(tmp_path, name, data)
    result = await AudioAdapter().project(path)
    props = result.media_properties
    assert props.media_type == media_type
    assert props.duration_seconds == pytest.approx(duration, rel=0.02)
    assert len(props.tracks) == 1
    track = props.tracks[0]
    assert (track.kind, track.codec, track.sample_rate_hz, track.channels) == (
        "audio",
        codec,
        rate,
        channels,
    )
    assert track.bit_depth == depth
    assert (props.width, props.height, props.capture_time) == (None, None, None)
    assert (props.capture_location, props.capture_device) == (None, None)
    assert (result.text, result.headings, result.passages) == ("", [], None)
    assert result.projection_complete is True
    assert result.projection_limitations == ()
    assert result.text_bearing is False
    assert result.content_hash == hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# AD-295 to AD-298: ISO base media video
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "brand,suffix,media_type",
    [(b"isom", ".mp4", "video/mp4"), (b"qt  ", ".mov", "video/quicktime")],
)
async def test_ad_295_iso_video_dimensions_tracks_rates(tmp_path, brand, suffix, media_type):
    """AD-295: Timescales applied; both tracks reported in file order."""
    quicktime = brand == b"qt  "
    tracks = [fx.hd_video(data_handler=quicktime), fx.stereo_aac(data_handler=quicktime)]
    data = _movie(brand=brand, tracks=tracks).bytes()
    path = _write(tmp_path, "clip" + suffix, data)
    props = (await VideoAdapter().project(path)).media_properties
    assert props.media_type == media_type
    assert props.duration_seconds == 6006 / 600
    assert (props.width, props.height) == (1920, 1080)
    video, audio = props.tracks
    assert (video.kind, video.codec) == ("video", "avc1")
    assert round(video.frame_rate, 2) == 29.97
    assert (video.sample_rate_hz, video.channels) == (None, None)
    assert (audio.kind, audio.codec, audio.sample_rate_hz, audio.channels) == (
        "audio",
        "mp4a",
        48000,
        2,
    )
    assert props.bitrate_bps == round(len(data) * 8 / (6006 / 600))


@pytest.mark.parametrize(
    "rotation,expected",
    [(0, (1920, 1080)), (90, (1080, 1920)), (180, (1920, 1080)), (270, (1080, 1920))],
)
async def test_ad_296_displayed_dimensions_follow_matrix(tmp_path, rotation, expected):
    """AD-296: A quarter-turn matrix swaps the displayed sides."""
    data = _movie(tracks=[fx.hd_video(rotation=rotation)]).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "r.mp4", data))).media_properties
    assert (props.width, props.height) == expected


@pytest.mark.parametrize(
    "created,metadata,expected",
    [
        (_WHEN, None, _WHEN),
        (None, None, None),
        (
            _WHEN,
            {"com.apple.quicktime.creationdate": "2026-03-04T00:06:07-0500"},
            datetime(2026, 3, 4, 0, 6, 7, tzinfo=timezone(timedelta(hours=-5))),
        ),
        (_WHEN, {"com.apple.quicktime.creationdate": "2026-03-04T00:06:07"}, _WHEN),
        (datetime(1904, 1, 2, tzinfo=timezone.utc), None, None),
    ],
    ids=[
        "utc-header",
        "zero-header",
        "declared-offset",
        "no-offset-falls-back",
        "pre-1970-header",
    ],
)
async def test_ad_297_capture_time_needs_a_known_offset(tmp_path, created, metadata, expected):
    """AD-297: Header times are UTC; a declared offset wins; none means unset."""
    data = _movie(created=created, metadata=metadata).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "t.mp4", data))).media_properties
    assert props.capture_time == expected
    if expected is not None:
        assert props.capture_time.utcoffset() == expected.utcoffset()


async def test_ad_298_location_and_device(tmp_path):
    """AD-298: ISO 6709 from user data or mdta keys; device from make and model."""
    a = (
        await VideoAdapter().project(
            _write(tmp_path, "a.mp4", _movie(xyz="+40.4406-079.9959+250.000/").bytes())
        )
    ).media_properties
    assert (a.capture_location.latitude, a.capture_location.longitude) == (40.4406, -79.9959)
    assert a.capture_location.altitude == 250.0
    b = (
        await VideoAdapter().project(
            _write(
                tmp_path,
                "b.mp4",
                _movie(
                    metadata={
                        "com.apple.quicktime.location.ISO6709": "-33.8568+151.2153/",
                        "com.apple.quicktime.make": "Apple",
                        "com.apple.quicktime.model": "iPhone 15",
                    }
                ).bytes(),
            )
        )
    ).media_properties
    assert (b.capture_location.latitude, b.capture_location.longitude) == (-33.8568, 151.2153)
    assert b.capture_location.altitude is None
    assert b.capture_device == "Apple iPhone 15"
    for name, text in (("c.mp4", "+95.0000+010.0000/"), ("d.mp4", "garbage")):
        props = (
            await VideoAdapter().project(_write(tmp_path, name, _movie(xyz=text).bytes()))
        ).media_properties
        assert props.capture_location is None
        assert (props.width, props.height, len(props.tracks)) == (1920, 1080, 2)


# ---------------------------------------------------------------------------
# AD-299, AD-300: EBML
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "doc_type,suffix,media_type",
    [("webm", ".webm", "video/webm"), ("matroska", ".mkv", "video/x-matroska")],
)
async def test_ad_299_matroska_segment_info_and_tracks(tmp_path, doc_type, suffix, media_type):
    """AD-299: Duration in TimecodeScale units, DateUTC from 2001, both tracks."""
    path = _write(tmp_path, "m" + suffix, fx.standard_matroska(doc_type))
    props = (await VideoAdapter().project(path)).media_properties
    assert props.media_type == media_type
    assert props.duration_seconds == pytest.approx(12.345)
    assert (props.width, props.height) == (1280, 720)
    assert props.capture_time == _WHEN
    video, audio = props.tracks
    assert (video.kind, video.codec, round(video.frame_rate, 1)) == ("video", "V_VP9", 30.0)
    assert (audio.kind, audio.codec, audio.sample_rate_hz, audio.channels) == (
        "audio",
        "A_OPUS",
        48000,
        2,
    )


async def test_ad_299_duration_scales_by_timecode_scale(tmp_path):
    """AD-299: A non-default TimecodeScale changes the unit of Duration."""
    info = fx.ebml_info(timecode_scale=500_000, duration=24_690.0)
    data = fx.matroska("matroska", info + fx.ebml_tracks(fx.ebml_video_track(1, "V_VP9", 64, 48)))
    props = (await VideoAdapter().project(_write(tmp_path, "s.mkv", data))).media_properties
    assert props.duration_seconds == pytest.approx(12.345)


def test_ad_300_unknown_size_elements(tmp_path):
    """AD-300: Live-recorder WebM: header facts read, the stream never walked."""
    children = fx.ebml_info() + fx.ebml_tracks(fx.ebml_video_track(1, "V_VP8", 640, 480))
    data = fx.matroska(
        "webm", children, unknown_size=True, trailing=fx.cluster(1 << 20, unknown_size=True)
    )
    reader = _Counting(data)
    facts = containers.read_ebml(reader, len(data))
    assert (facts.width, facts.height) == (640, 480)
    assert facts.duration_seconds is None
    assert [t.codec for t in facts.tracks] == ["V_VP8"]
    assert reader.bytes_read < 4096


# ---------------------------------------------------------------------------
# AD-301, AD-302: refusal and truncation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adapter,name,data",
    [
        (VideoAdapter, "x.mp4", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64),
        (AudioAdapter, "x.mp3", b"just some text, not audio\n" * 4),
        (VideoAdapter, "x.mov", fx.standard_matroska()),
        (VideoAdapter, "x.webm", _movie().bytes()),
        (AudioAdapter, "x.wav", b"RIFF\x24\x00\x00\x00AVI LIST" + b"\x00" * 64),
        (AudioAdapter, "x.flac", b""),
    ],
    ids=["png-as-mp4", "text-as-mp3", "ebml-as-mov", "isobmff-as-webm", "avi-as-wav", "empty"],
)
async def test_ad_301_wrong_container_is_refused(tmp_path, adapter, name, data):
    """AD-301: Admission requires the container the extension names."""
    with pytest.raises(SourceReadError, match=name):
        await adapter().project(_write(tmp_path, name, data))


async def test_ad_302_truncated_recordings_keep_what_was_read(tmp_path):
    """AD-302: Damaged metadata in a recognized container is not a refusal."""
    movie = _movie()
    second = fx.trak(movie.tracks[1], 2, movie.timescale)
    truncated = _movie(cut_track=(1, len(second) // 2)).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "t.mp4", truncated))).media_properties
    assert props.duration_seconds == 6006 / 600
    assert [t.codec for t in props.tracks] == ["avc1"]

    full = fx.standard_matroska("matroska")
    cut = full.index(b"\x16\x54\xae\x6b") + 20
    props = (await VideoAdapter().project(_write(tmp_path, "t.mkv", full[:cut]))).media_properties
    assert props.duration_seconds == pytest.approx(12.345)
    assert props.capture_time == _WHEN

    short = fx.flac()[:20]
    props = (await AudioAdapter().project(_write(tmp_path, "t.flac", short))).media_properties
    assert props.media_type == "audio/flac"
    [track] = props.tracks
    assert (track.codec, track.sample_rate_hz, track.channels) == ("flac", None, None)
    assert props.duration_seconds is None


async def test_ad_302_short_header_box_is_damage_not_a_refusal(tmp_path):
    """AD-302: A header box too short for its fields leaves those fields unset."""
    ftyp = fx.box(b"ftyp", b"isom" + bytes(4) + b"isom")
    data = ftyp + fx.box(b"moov", fx.box(b"mvhd", bytes(10)))
    props = (await VideoAdapter().project(_write(tmp_path, "s.mp4", data))).media_properties
    assert props.media_type == "video/mp4"
    assert (props.duration_seconds, props.capture_time, props.tracks) == (None, None, [])


def _v1_movie_header(created: int) -> bytes:
    """A version-1 movie header: 64-bit times, timescale 600, duration 6006."""
    payload = struct.pack(">QQIQ", created, created, 600, 6006) + bytes(80)
    return fx.full_box(b"mvhd", payload, version=1)


@pytest.mark.parametrize("created", [2**62, 300_000_000_000], ids=["int-overflow", "date-overflow"])
async def test_ad_302_out_of_range_creation_time_is_unset(tmp_path, created):
    """AD-302: A creation time no calendar holds leaves capture time unset, and the rest."""
    ftyp = fx.box(b"ftyp", b"isom" + bytes(4) + b"isom")
    moov = _v1_movie_header(created) + fx.trak(fx.hd_video(), 1, 600)
    data = ftyp + fx.box(b"moov", moov)
    props = (await VideoAdapter().project(_write(tmp_path, "c.mp4", data))).media_properties
    assert (props.duration_seconds, props.capture_time) == (6006 / 600, None)
    # The walk went on past the movie header.
    assert [t.codec for t in props.tracks] == ["avc1"]


def test_ad_302_arithmetic_fault_in_a_reader_is_damage(monkeypatch):
    """AD-302: Neither container reader lets an arithmetic fault escape."""

    def fault(*_args, **_kwargs):
        raise OverflowError("out of range")

    monkeypatch.setitem(containers._LEAF_READERS, b"mvhd", fault)
    data = _movie().bytes()
    facts = containers.read_iso_bmff(_Counting(data), len(data))
    assert facts.duration_seconds is None

    monkeypatch.setattr(containers, "_read_info", fault)
    data = fx.standard_matroska("matroska")
    facts = containers.read_ebml(_Counting(data), len(data))
    assert facts.duration_seconds is None


async def test_ad_302_degenerate_duration_leaves_bit_rate_unset(tmp_path):
    """AD-302: A duration too small to divide by leaves the bit rate unset."""
    info = fx.ebml_info(timecode_scale=1, duration=1e-300)
    data = fx.matroska("matroska", info + fx.ebml_tracks(fx.ebml_video_track(1, "V_VP9", 64, 48)))
    props = (await VideoAdapter().project(_write(tmp_path, "d.mkv", data))).media_properties
    assert props.bitrate_bps is None
    assert (props.width, props.height) == (64, 48)


async def test_ad_302_more_tracks_than_reported_keeps_the_first(tmp_path):
    """AD-302: Past the reported-track limit the record keeps the first 64."""
    entries = [fx.ebml_audio_track(n, "A_OPUS", 48000.0, 2) for n in range(1, 71)]
    info = fx.ebml_info(duration=12345.0)
    data = fx.matroska("matroska", info + fx.ebml_tracks(*entries))
    props = (await VideoAdapter().project(_write(tmp_path, "many.mkv", data))).media_properties
    assert len(props.tracks) == 64
    assert props.duration_seconds == pytest.approx(12.345)
    # The first 64, in container order.
    entries = [fx.ebml_audio_track(n, f"A_X{n:02d}", 48000.0, 2) for n in range(1, 71)]
    data = fx.matroska("matroska", info + fx.ebml_tracks(*entries))
    props = (await VideoAdapter().project(_write(tmp_path, "order.mkv", data))).media_properties
    assert [t.codec for t in props.tracks] == [f"A_X{n:02d}" for n in range(1, 65)]

    data = _movie(tracks=[fx.stereo_aac() for _ in range(70)]).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "many.mp4", data))).media_properties
    assert len(props.tracks) == 64
    assert props.duration_seconds == 6006 / 600


async def test_ad_302_one_refused_value_keeps_the_others(tmp_path):
    """AD-302: An unrepresentable device leaves the location and the rest in place."""
    data = _movie(
        metadata={
            "com.apple.quicktime.location.ISO6709": "-33.8568+151.2153/",
            "com.apple.quicktime.make": "Apple",
            "com.apple.quicktime.model": "i\x00Phone",
        }
    ).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "n.mp4", data))).media_properties
    assert props.capture_device is None
    assert props.capture_location is not None
    assert (props.capture_location.latitude, props.capture_location.longitude) == (
        -33.8568,
        151.2153,
    )
    assert len(props.tracks) == 2


def test_ad_302_track_keeps_kind_and_codec_when_a_figure_is_refused():
    """AD-302: A refused figure drops the figures; a refused codec drops the track."""
    track = av._track({"kind": "audio", "codec": "mp4a", "channels": 0, "sample_rate_hz": 48000})
    assert (track.kind, track.codec, track.channels, track.sample_rate_hz) == (
        "audio",
        "mp4a",
        None,
        None,
    )
    assert av._track({"kind": "audio", "codec": "x" * 65}) is None


async def test_ad_302_unreadable_file_is_a_read_error(tmp_path):
    """AD-302: A file the process cannot open is refused as unreadable."""
    import os

    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX file permissions")
    path = _write(tmp_path, "locked.wav", fx.wav())
    path.chmod(0)
    try:
        with pytest.raises(SourceReadError, match="locked.wav"):
            await AudioAdapter().project(path)
    finally:
        path.chmod(0o600)


async def test_ad_299_display_size_outranks_coded_size(tmp_path):
    """AD-299: Matroska display dimensions, where declared, are the displayed size."""
    video = fx.ebml_video_track(1, "V_VP9", 720, 480, display=(853, 480))
    data = fx.matroska("matroska", fx.ebml_info(duration=1000.0) + fx.ebml_tracks(video))
    props = (await VideoAdapter().project(_write(tmp_path, "a.mkv", data))).media_properties
    assert (props.width, props.height) == (853, 480)
    # A display size in another unit (here an aspect ratio) keeps the coded size.
    video = fx.ebml_video_track(1, "V_VP9", 720, 480, display=(16, 9), display_unit=3)
    data = fx.matroska("matroska", fx.ebml_info(duration=1000.0) + fx.ebml_tracks(video))
    props = (await VideoAdapter().project(_write(tmp_path, "b.mkv", data))).media_properties
    assert (props.width, props.height) == (720, 480)


async def test_ad_294_id3_tagged_mp3_is_admitted(tmp_path):
    """AD-294: An ID3v2 tag before the first frame is skipped, not refused."""
    props = (
        await AudioAdapter().project(_write(tmp_path, "t.mp3", fx.mp3(id3_bytes=2048)))
    ).media_properties
    [track] = props.tracks
    assert (track.codec, track.sample_rate_hz, track.channels) == ("mp3", 44100, 2)


# ---------------------------------------------------------------------------
# AD-303: bounded reads
# ---------------------------------------------------------------------------


def test_ad_303_large_mdat_and_cluster_are_skipped():
    """AD-303: Properties come from headers; the stream is never read."""
    movie = _movie()
    head = fx.box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    mdat_size = 256 << 20
    reader = _SparseReader(
        [head, (mdat_size + 8).to_bytes(4, "big") + b"mdat", mdat_size, movie.moov()]
    )
    facts = containers.read_iso_bmff(reader, reader.size)
    assert (facts.width, facts.height, len(facts.tracks)) == (1920, 1080, 2)
    assert reader.bytes_read < 1 << 20

    children = fx.ebml_info(duration=1000.0) + fx.ebml_tracks(
        fx.ebml_video_track(1, "V_VP9", 320, 240)
    )
    cluster_size = 256 << 20
    header = fx.matroska("matroska", children)
    # The segment declares the cluster that follows it.
    segment_start = header.index(b"\x18\x53\x80\x67")
    segment = (
        header[: segment_start + 4]
        + fx.ebml_size(len(children) + 12 + cluster_size)
        + children
        + b"\x1f\x43\xb6\x75"
        + fx.ebml_size(cluster_size)
    )
    reader = _SparseReader([segment, cluster_size])
    facts = containers.read_ebml(reader, reader.size)
    assert (facts.width, facts.height) == (320, 240)
    assert reader.bytes_read < 1 << 20


def test_ad_303_depth_and_oversized_boxes_end_the_walk():
    """AD-303: Nesting past the cap and a box past the end stop the walk."""
    # The only movie header sits below the nesting cap, so reading it would
    # mean the cap was not applied.
    nested = fx.mvhd(600, 6006, None)
    for _ in range(100):
        nested = fx.box(b"moov", nested)
    data = fx.box(b"ftyp", b"isom\x00\x00\x02\x00") + nested
    facts = containers.read_iso_bmff(_Counting(data), len(data))
    assert facts.tracks == [] and facts.duration_seconds is None

    data = fx.box(b"ftyp", b"isom\x00\x00\x02\x00") + (1 << 30).to_bytes(4, "big") + b"moov"
    reader = _Counting(data)
    facts = containers.read_iso_bmff(reader, len(data))
    assert facts.tracks == [] and facts.duration_seconds is None


def test_ad_303_read_budget_caps_a_huge_table(monkeypatch):
    """AD-303: A huge sample table is read only to the budget."""
    entries = [(1, 1001)] * 600_000  # 4.8 MB of stts entries
    track = fx.hd_video(stts_entries=entries)
    data = _movie(tracks=[track]).bytes()
    monkeypatch.setattr(containers, "READ_BUDGET_BYTES", 1 << 20)
    reader = _Counting(data)
    facts = containers.read_iso_bmff(reader, len(data))
    assert reader.bytes_read <= 1 << 20
    # Facts read before the budget ran out survive it.
    assert (facts.width, facts.height) == (1920, 1080)
    assert facts.tracks[0].frame_rate is None


def test_ad_303_box_past_its_parent_ends_at_the_parent():
    """AD-303: A child box overrunning its parent never claims the parent's siblings."""
    full = fx.trak(fx.hd_video(), 1, 600)
    tkhd = full[8 : 8 + int.from_bytes(full[8:12], "big")]
    overrun = (1 << 20).to_bytes(4, "big") + b"trak"
    data = fx.box(b"ftyp", b"isom\x00\x00\x02\x00") + fx.box(b"moov", overrun) + tkhd
    facts = containers.read_iso_bmff(_Counting(data), len(data))
    [track] = facts.tracks
    assert (track.width, track.height) == (None, None)


def test_ad_303_node_limit_ends_the_walk(monkeypatch):
    """AD-303: The walk visits at most the node limit."""
    monkeypatch.setattr(containers, "MAX_NODES", 50)
    padding = fx.box(b"free") * 100
    data = fx.box(b"ftyp", b"isom\x00\x00\x02\x00") + padding + _movie().moov()
    facts = containers.read_iso_bmff(_Counting(data), len(data))
    assert (facts.duration_seconds, facts.tracks) == (None, [])


def test_ad_303_matroska_walk_stops_at_the_first_cluster():
    """AD-303: No element after the first cluster is visited."""
    children = fx.ebml_info(duration=1000.0) + fx.ebml_tracks(
        fx.ebml_video_track(1, "V_VP9", 320, 240)
    )
    clusters = (b"\x1f\x43\xb6\x75" + fx.ebml_size(1) + b"\x00") * 2000
    data = fx.matroska("matroska", children + clusters)
    reader = _Counting(data)
    facts = containers.read_ebml(reader, len(data))
    assert (facts.width, facts.height) == (320, 240)
    assert reader.bytes_read < 4096


async def test_ad_303_mp3_figures_are_read_within_a_bound(tmp_path, monkeypatch):
    """AD-303: The audio figure reader sees at most its read bound."""
    monkeypatch.setattr(av, "FIGURE_READ_BUDGET_BYTES", 64 << 10)
    seen = []
    original = av.TinyTag.get

    def spy(*args, **kwargs):
        seen.append(kwargs["file_obj"])
        return original(*args, **kwargs)

    monkeypatch.setattr(av.TinyTag, "get", spy)
    data = fx.mp3(frames=3) + b"\xff\x00" * (1 << 20)
    props = (await AudioAdapter().project(_write(tmp_path, "g.mp3", data))).media_properties
    assert props.media_type == "audio/mpeg"
    [reader] = seen
    assert 0 < reader.bytes_read <= 64 << 10
    # Figures read from the clipped prefix would describe only the prefix.
    assert (props.duration_seconds, props.bitrate_bps) == (None, None)


async def test_ad_303_ogg_duration_is_the_whole_stream_past_the_bound(tmp_path, monkeypatch):
    """AD-303: An Ogg stream larger than the read bound reports its full duration."""
    monkeypatch.setattr(av, "FIGURE_READ_BUDGET_BYTES", 1 << 10)
    ident = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, 2, 44100, 0, 128000, 0, 0xB8, 1)
    comment = b"\x03vorbis" + struct.pack("<I", 0) + struct.pack("<I", 0) + b"\x01"
    pages = fx.ogg_page(ident, sequence=0, granule=0, flags=0x02)
    pages += fx.ogg_page(comment, sequence=1, granule=0, flags=0)
    for n in range(2, 40):
        pages += fx.ogg_page(b"\x00" * 4000, sequence=n, granule=44100 * (n - 1), flags=0)
    pages += fx.ogg_page(b"\x00" * 32, sequence=40, granule=44100 * 600, flags=0x04)
    assert len(pages) > 64 << 10
    props = (await AudioAdapter().project(_write(tmp_path, "long.ogg", pages))).media_properties
    assert props.duration_seconds == pytest.approx(600.0)


async def test_ad_303_well_formed_mp3_keeps_its_figures_past_the_bound(tmp_path, monkeypatch):
    """AD-303: A well-formed MP3 larger than the bound keeps duration and bit rate."""
    monkeypatch.setattr(av, "FIGURE_READ_BUDGET_BYTES", 16 << 10)
    data = fx.mp3(frames=2000)
    assert len(data) > 16 << 10
    props = (await AudioAdapter().project(_write(tmp_path, "m.mp3", data))).media_properties
    assert props.duration_seconds == pytest.approx(2000 * 1152 / 44100, rel=0.01)
    assert props.bitrate_bps == 128000


@pytest.mark.parametrize("family", ["ogg", "wav", "flac"])
async def test_ad_303_every_audio_family_is_read_within_the_bound(tmp_path, monkeypatch, family):
    """AD-303: The figure library's reads are bounded for every audio family."""
    monkeypatch.setattr(av, "FIGURE_READ_BUDGET_BYTES", 8 << 10)
    seen = []
    original = av.TinyTag.get

    def spy(*args, **kwargs):
        seen.append(kwargs["file_obj"])
        return original(*args, **kwargs)

    monkeypatch.setattr(av.TinyTag, "get", spy)
    filler = b"\x00" * (256 << 10)
    if family == "ogg":
        pages = fx.ogg_page(b"\x01vorbis" + bytes(23), sequence=0, granule=0, flags=0x02)
        for n in range(1, 400):
            pages += fx.ogg_page(b"\x00" * 1000, sequence=n, granule=-1, flags=0)
        data, name = pages, "p.ogg"
    elif family == "wav":
        data, name = fx.wav() + filler, "p.wav"
    else:
        data, name = fx.flac() + filler, "p.flac"
    await AudioAdapter().project(_write(tmp_path, name, data))
    [reader] = seen
    assert reader.bytes_read <= 8 << 10


async def test_ad_303_ogg_duration_comes_from_the_first_streams_last_page(tmp_path):
    """AD-303: The last page of the first stream gives the duration; Opus subtracts pre-skip."""
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 2, 312, 48000, 0, 0)
    tags = b"OpusTags" + struct.pack("<I", 0) + struct.pack("<I", 0)
    data = fx.ogg(head, tags, last_granule=48000 * 3 + 312)
    # A later page of another stream declares a larger position.
    data += fx.ogg_page(b"\x00" * 8, sequence=0, granule=48000 * 99, flags=0x04, serial=9)
    props = (await AudioAdapter().project(_write(tmp_path, "s.opus", data))).media_properties
    assert props.duration_seconds == pytest.approx(3.0)
    assert props.bitrate_bps == round(len(data) * 8 / 3.0)


async def test_ad_303_ogg_speex_duration_uses_its_header_rate(tmp_path, monkeypatch):
    """AD-303: An Ogg Speex stream's duration divides by its header's rate."""
    from types import SimpleNamespace

    figures = SimpleNamespace(duration=7.0, bitrate=8, samplerate=16000, channels=1, bitdepth=None)
    monkeypatch.setattr(av.TinyTag, "get", lambda *a, **k: figures)
    props = (
        await AudioAdapter().project(_write(tmp_path, "s.ogg", fx.ogg_speex()))
    ).media_properties
    assert props.duration_seconds == pytest.approx(1.0)


async def test_ad_303_library_duration_stands_where_the_tail_gives_none(tmp_path, monkeypatch):
    """AD-303: An unread tail (trailing bytes, an unknown first stream) keeps the library's."""
    data = fx.ogg_vorbis(seconds=2.0) + b"\x00" * (200 << 10)
    props = (await AudioAdapter().project(_write(tmp_path, "t.ogg", data))).media_properties
    assert props.duration_seconds == pytest.approx(2.0)

    from types import SimpleNamespace

    figures = SimpleNamespace(duration=5.0, bitrate=96, samplerate=44100, channels=2, bitdepth=None)
    monkeypatch.setattr(av.TinyTag, "get", lambda *a, **k: figures)
    skeleton = fx.ogg(b"fishead\x00" + bytes(56), b"\x00" * 8, last_granule=0)
    props = (await AudioAdapter().project(_write(tmp_path, "k.ogg", skeleton))).media_properties
    assert props.duration_seconds == 5.0
    assert props.bitrate_bps == round(len(skeleton) * 8 / 5.0)


async def test_ad_303_header_duration_survives_a_clipped_read(tmp_path, monkeypatch):
    """AD-303: A WAV padded past the bound keeps the duration its chunks declare."""
    monkeypatch.setattr(av, "FIGURE_READ_BUDGET_BYTES", 8 << 10)
    data = fx.wav() + b"\x00" * (64 << 10)
    plain = (await AudioAdapter().project(_write(tmp_path, "a.wav", fx.wav()))).media_properties
    props = (await AudioAdapter().project(_write(tmp_path, "p.wav", data))).media_properties
    assert plain.duration_seconds is not None
    assert props.duration_seconds == plain.duration_seconds


def test_ad_303_ogg_tail_read_is_bounded():
    """AD-303: The Ogg duration reader reads its first page and a bounded tail only."""
    data = fx.ogg_vorbis(seconds=2.0)
    big = data[:-60] + b"\x00" * (1 << 20) + data[-60:]
    handle = _Counting(big)
    containers.ogg_duration(handle, len(big))
    assert containers.OGG_TAIL_BYTES == 128 * 1024
    assert handle.bytes_read <= 27 + 255 + 64 + 128 * 1024


@pytest.mark.parametrize(
    "case",
    [
        "short-flac-packet",
        "packet-ends-at-its-page",
        "unset-last-position",
        "foreign-version-page",
    ],
)
def test_ad_303_ogg_tail_rejects_unusable_pages(case):
    """AD-303: A short first packet, an unset position or a non-version-0 page is not used."""
    ident = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, 2, 44100, 0, 128000, 0, 0xB8, 1)
    if case == "short-flac-packet":
        data = fx.ogg(b"\x7fFLAC\x01\x00" + bytes(13), b"\x00" * 8, last_granule=48000)
        assert containers.ogg_duration(_Counting(data), len(data)) is None
        return
    if case == "packet-ends-at-its-page":
        # The following page's bytes are not read as the rest of the packet.
        data = fx.ogg(b"\x7fFLAC\x01\x00", b"\x00" * 8, last_granule=48000)
        assert containers.ogg_duration(_Counting(data), len(data)) is None
        return
    data = fx.ogg(ident, b"\x03vorbis" + bytes(9), last_granule=44100 * 2)
    if case == "unset-last-position":
        data += fx.ogg_page(b"\x00" * 8, sequence=3, granule=-1, flags=0)
    else:
        page = bytearray(fx.ogg_page(b"\x00" * 8, sequence=3, granule=44100 * 9, flags=0))
        page[4] = 1
        data += bytes(page)
    assert containers.ogg_duration(_Counting(data), len(data)) == pytest.approx(2.0)


async def test_ad_303_ogg_flac_duration_uses_its_streaminfo_rate(tmp_path):
    """AD-303: An Ogg FLAC stream's duration divides by the STREAMINFO sample rate."""
    props = (
        await AudioAdapter().project(_write(tmp_path, "f.oga", fx.ogg_flac()))
    ).media_properties
    # The fixture's STREAMINFO declares 48 kHz, and its last page position 48000.
    assert props.duration_seconds == pytest.approx(1.0)


_EXPECTED_LIMITS = {
    "width": 1 << 16,
    "height": 1 << 16,
    "duration_seconds": 1e9,
    "bitrate_bps": 10**12,
    "sample_rate_hz": 10**8,
    "channels": 255,
    "bit_depth": 64,
    "frame_rate": 10**4,
}


@pytest.mark.parametrize("name,limit", sorted(_EXPECTED_LIMITS.items()))
def test_ad_302_each_plausibility_limit_is_inclusive(name, limit):
    """AD-302: A figure at its limit is kept; one past it is left unset."""
    assert av._screened({name: limit})[name] == limit
    assert av._screened({name: limit + 1})[name] is None


async def test_ad_309_damaged_mp3_keeps_its_first_frame_figures(tmp_path, monkeypatch):
    """AD-309: The first frame header's rate and channels stand over a later false header."""
    from types import SimpleNamespace

    figures = SimpleNamespace(duration=1.0, bitrate=8, samplerate=32000, channels=1, bitdepth=None)
    monkeypatch.setattr(av.TinyTag, "get", lambda *a, **k: figures)
    data = fx.mp3(frames=4) + bytes(range(256)) * 64
    props = (await AudioAdapter().project(_write(tmp_path, "d.mp3", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (44100, 2)
    # A mono MPEG-2 frame header (channel mode 11, 24 kHz) is read as such.
    mono = bytes([0xFF, 0xF3, 0x44, 0xC0]) + bytes(200)
    props = (await AudioAdapter().project(_write(tmp_path, "m.mp3", mono * 4))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (24000, 1)


async def test_ad_309_mpeg_2_5_frame_rate(tmp_path):
    """AD-309: An MPEG-2.5 frame header's rate is a quarter of MPEG-1's."""
    frame = bytes([0xFF, 0xE3, 0x44, 0x00]) + bytes(200)
    props = (await AudioAdapter().project(_write(tmp_path, "q.mp3", frame * 4))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (12000, 2)


async def test_ad_309_version_two_description_channels_stand(tmp_path):
    """AD-309: A version-2 description's channel count, and an esds inside wave, stand."""
    track = fx.stereo_aac(sample_rate=48000, sound_version=2, esds_in_wave=True)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "w.m4a", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, 2)
    # A version-0 entry with its configuration inside ``wave`` takes that layout.
    track = fx.stereo_aac(configured_channels=1, esds_in_wave=True)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "m.m4a", data))).media_properties
    assert props.tracks[0].channels == 1
    # Without any decoder configuration, the version-2 figures stand.
    track = fx.stereo_aac(codec=b"sowt", sample_rate=48000, sound_version=2)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "p.m4a", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, 2)


async def test_ad_309_m4a_is_described_without_the_library(tmp_path, monkeypatch):
    """AD-309: ISO base media audio takes every figure from its own container reader."""

    asked = []
    monkeypatch.setattr(av.TinyTag, "get", lambda *a, **k: asked.append(k))
    props = (await AudioAdapter().project(_write(tmp_path, "a.m4a", _m4a()))).media_properties
    assert asked == []
    assert props.duration_seconds == pytest.approx(470 * 1024 / 48000)
    assert props.bitrate_bps == round(len(_m4a()) * 8 / (470 * 1024 / 48000))
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, 2)


async def test_ad_302_nested_wave_atoms_are_damage_not_a_fault(tmp_path):
    """AD-302: Deeply nested ``wave`` atoms are not followed; the file is still described."""
    track = fx.stereo_aac(configured_channels=1, esds_in_wave=True, wave_depth=1200)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "deep.m4a", data))).media_properties
    assert props.tracks[0].codec == "mp4a"
    assert props.duration_seconds == pytest.approx(470 * 1024 / 48000)
    props = (await VideoAdapter().project(_write(tmp_path, "deep.mov", data))).media_properties
    assert props.tracks[0].codec == "mp4a"
    # Only the one level QuickTime writes is searched: a configuration two
    # levels down is not read, and the placeholder count is not reported.
    track = fx.stereo_aac(configured_channels=1, esds_in_wave=True, wave_depth=2)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "two.m4a", data))).media_properties
    assert props.tracks[0].channels is None


async def test_ad_309_quicktime_version_one_entry_in_m4a(tmp_path):
    """AD-309: A version-1 description with its configuration in ``wave`` is read as such."""
    track = fx.stereo_aac(sound_version=1, esds_in_wave=True, configured_channels=1)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "v1.m4a", data))).media_properties
    seconds = 470 * 1024 / 48000
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, 1)
    assert props.bitrate_bps == round(len(data) * 8 / seconds)
    # Apple Lossless: its configuration inside ``wave`` declares 96 kHz mono, 16-bit.
    track = _alac(sound_version=1, alac_in_wave=True, configured_channels=1)
    track.configured_sample_rate = 96000
    data = fx.Movie(brand=b"M4A ", timescale=44100, duration=470 * 4096, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "v1a.m4a", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (96000, 1)
    assert props.tracks[0].bit_depth == 16


async def test_ad_309_version_two_figures_without_configuration(tmp_path):
    """AD-309: A version-2 entry's rate stands alone; a configuration's layout outranks it."""
    track = _alac(sample_rate=96000, sound_version=2, alac_cookie_length=0)
    data = fx.Movie(brand=b"M4A ", timescale=96000, duration=470 * 4096, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "v2a.m4a", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (96000, 2)
    track = fx.stereo_aac(sample_rate=48000, sound_version=2, configured_channels=1)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "v2c.m4a", data))).media_properties
    assert props.tracks[0].channels == 1


async def test_ad_303_clipped_ogg_without_a_tail_position_reports_no_duration(
    tmp_path, monkeypatch
):
    """AD-303: An Ogg past the bound whose tail gives no position reports no duration."""
    # The bound admits a few pages, so the clipped prefix has a playing time.
    monkeypatch.setattr(av, "FIGURE_READ_BUDGET_BYTES", 16 << 10)
    ident = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, 2, 44100, 0, 128000, 0, 0xB8, 1)
    pages = fx.ogg_page(ident, sequence=0, granule=0, flags=0x02)
    for n in range(1, 40):
        pages += fx.ogg_page(b"\x00" * 4000, sequence=n, granule=44100 * n, flags=0)
    data = pages + b"\x00" * (200 << 10)
    props = (await AudioAdapter().project(_write(tmp_path, "c.ogg", data))).media_properties
    assert (props.duration_seconds, props.bitrate_bps) == (None, None)


@pytest.mark.parametrize(
    "codec,width",
    [
        (b"in24", 24),
        (b"in32", 32),
        (b"fl32", 32),
        (b"fl64", 64),
        (b"twos", 16),
        (b"raw ", 16),
        (b"NONE", 16),
    ],
)
@pytest.mark.parametrize("name", ["w.m4a", "w.mov"])
async def test_ad_309_quicktime_pcm_width_comes_from_its_code(tmp_path, codec, width, name):
    """AD-309: A wide QuickTime PCM code fixes its width; others take the sample-size field."""
    track = fx.stereo_aac(codec=codec, sample_rate=48000, sound_version=1)
    data = _movie(tracks=[track]).bytes()
    adapter = AudioAdapter() if name.endswith(".m4a") else VideoAdapter()
    props = (await adapter.project(_write(tmp_path, name, data))).media_properties
    assert (props.tracks[0].bit_depth, props.tracks[0].channels) == (width, 2)


@pytest.mark.parametrize("config,channels", [(11, 7), (12, 8), (0, None), (6, 6)])
@pytest.mark.parametrize("name", ["c.m4a", "c.mp4"])
async def test_ad_309_aac_channel_configuration_rule_is_one_for_both_paths(
    tmp_path, config, channels, name
):
    """AD-309: Configurations 11 and 12 are 6.1 and 7.1; 0 (a PCE) leaves the count unset."""
    track = fx.stereo_aac(configured_channels=config)
    data = _movie(tracks=[track]).bytes()
    adapter = AudioAdapter() if name.endswith(".m4a") else VideoAdapter()
    props = (await adapter.project(_write(tmp_path, name, data))).media_properties
    assert props.tracks[0].channels == channels


async def test_ad_309_unconfigured_entry_placeholders_withheld_on_the_video_path(tmp_path):
    """AD-309: An unconfigured Apple Lossless entry in a MOV reports no rate or channels."""
    track = _alac(sample_rate=44100, alac_cookie_length=0)
    data = _movie(tracks=[fx.hd_video(), track]).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "u.mov", data))).media_properties
    audio = next(t for t in props.tracks if t.kind == "audio")
    assert (audio.codec, audio.sample_rate_hz, audio.channels) == ("alac", None, None)


def _dfla(rate: int, channels: int, bits: int) -> bytes:
    return fx.full_box(b"dfLa", fx.flac(rate=rate, channels=channels, bits=bits)[4:42])


def test_ad_309_dfla_whose_first_block_is_not_streaminfo_is_not_read():
    """AD-309: A dfLa whose first metadata block is not STREAMINFO declares nothing."""
    dfla = bytearray(_dfla(96000, 6, 24))
    dfla[12] = 0x04  # block type 4 (comment), not 0
    track = fx.stereo_aac(codec=b"fLaC", sample_rate=96000, extra_children=bytes(dfla))
    assert _entry_figures(track, b"fLaC", _entry(track)) == (None, None, None)


@pytest.mark.parametrize("rate", [44100, 88200, 96000, 192000])
async def test_ad_309_flac_in_mp4_figures_come_from_streaminfo(tmp_path, rate):
    """AD-309: A FLAC entry's rate field is a placeholder (and saturates); dfLa declares."""
    track = fx.stereo_aac(
        codec=b"fLaC", sample_rate=rate, extra_children=_dfla(rate, 6, 24), channels=2
    )
    data = fx.Movie(brand=b"M4A ", timescale=rate, duration=rate * 3, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "f.m4a", data))).media_properties
    t = props.tracks[0]
    assert (t.sample_rate_hz, t.channels, t.bit_depth) == (rate, 6, 24)
    # Without its configuration, a FLAC entry reports none of the three.
    track = fx.stereo_aac(codec=b"fLaC", sample_rate=rate)
    data = fx.Movie(brand=b"M4A ", timescale=rate, duration=rate * 3, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "n.m4a", data))).media_properties
    t = props.tracks[0]
    assert (t.sample_rate_hz, t.channels, t.bit_depth) == (None, None, None)


@pytest.mark.parametrize("codec", [b"ipcm", b"fpcm"])
@pytest.mark.parametrize("stsd_version", [0, 1])
async def test_ad_309_iso_pcm_rate_and_width_come_from_srat_and_pcmc(tmp_path, stsd_version, codec):
    """AD-309: ISO PCM declares a rate past 65,535 Hz in srat and its width in pcmC."""
    children = fx.full_box(b"pcmC", bytes([1, 24])) + fx.full_box(b"srat", struct.pack(">I", 96000))
    # The entry's own rate field holds 48000, as the system encoder writes it.
    track = fx.stereo_aac(
        codec=codec,
        entry_rate_field=48000 << 16,
        sample_rate=96000,
        extra_children=children,
        stsd_version=stsd_version,
        sound_version=1 if stsd_version == 1 else 0,
    )
    data = fx.Movie(brand=b"M4A ", timescale=96000, duration=96000, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "p.m4a", data))).media_properties
    t = props.tracks[0]
    assert (t.sample_rate_hz, t.channels, t.bit_depth) == (96000, 2, 24)


async def test_ad_309_iso_pcm_without_pcmc_reports_no_width(tmp_path):
    """AD-309: An ISO PCM entry without pcmC leaves its width unset."""
    track = fx.stereo_aac(codec=b"ipcm", sample_rate=48000)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=48000, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "p.m4a", data))).media_properties
    t = props.tracks[0]
    assert (t.sample_rate_hz, t.channels, t.bit_depth) == (48000, 2, None)


def _entry(track: fx.Track) -> bytes:
    """A sample entry's payload, as the ``stsd`` reader passes it on."""
    return fx._sample_entry(track)[8:]


def _entry_figures(track: fx.Track, codec: bytes, entry: bytes) -> tuple:
    found = containers.TrackFacts(kind="audio")
    containers._read_audio_entry(found, codec, entry, iso_version=track.stsd_version)
    return found.sample_rate_hz, found.channels, found.bit_depth


@pytest.mark.parametrize("codec", [b"apac", b"ac-3", b"ec-3", b"samr"])
async def test_ad_309_unlisted_codec_placeholder_count_is_withheld(tmp_path, codec):
    """AD-309: A version-0 entry's count stands only for codes that make it the stream's."""
    track = fx.stereo_aac(codec=codec, sample_rate=48000)
    data = _movie(tracks=[track]).bytes()
    for name, adapter in (("u.m4a", AudioAdapter()), ("u.mp4", VideoAdapter())):
        props = (await adapter.project(_write(tmp_path, name, data))).media_properties
        assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, None)


@pytest.mark.parametrize("codec", [b"ulaw", b"alaw", b"ima4", b".mp3", b"sowt", b"ipcm"])
def test_ad_309_listed_codec_entry_count_stands(codec):
    """AD-309: Codes whose entry count is the stream's report it from a version-0 entry."""
    track = fx.stereo_aac(codec=codec, sample_rate=8000, channels=1)
    assert _entry_figures(track, codec, _entry(track))[:2] == (8000, 1)


def test_ad_309_quicktime_version_one_count_stands_for_an_unlisted_code():
    """AD-309: A QuickTime version-1 description's count is the stream's for any code."""
    track = fx.stereo_aac(codec=b"opus", sample_rate=48000, channels=6, sound_version=1)
    assert _entry_figures(track, b"opus", _entry(track))[:2] == (48000, 6)


def _dops(channels: int, version: int = 0) -> bytes:
    # Version, output channel count, pre-skip, input rate, gain, mapping family.
    return fx.box(b"dOps", struct.pack(">BBHIhB", version, channels, 312, 8000, 0, 0))


async def test_ad_309_opus_in_mp4_figures_come_from_dops(tmp_path):
    """AD-309: Opus reports dOps's channel count and its fixed 48 kHz decoding rate."""
    track = fx.stereo_aac(codec=b"Opus", sample_rate=8000, extra_children=_dops(1))
    data = _movie(tracks=[track]).bytes()
    for name, adapter in (("o.m4a", AudioAdapter()), ("o.mp4", VideoAdapter())):
        props = (await adapter.project(_write(tmp_path, name, data))).media_properties
        assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, 1)
    # Without dOps, or with one of an unknown version, the count is withheld.
    for children in (b"", _dops(1, version=1)):
        track = fx.stereo_aac(codec=b"Opus", sample_rate=8000, extra_children=children)
        assert _entry_figures(track, b"Opus", _entry(track))[:2] == (48000, None)


def test_ad_309_rate_written_as_an_integer_is_not_a_rate():
    """AD-309: A rate field holding a 32-bit integer reads as a few hertz and is withheld."""
    track = fx.stereo_aac(codec=b"sowt", sample_rate=96000, entry_rate_field=96000)
    assert _entry_figures(track, b"sowt", _entry(track))[0] is None
    track = fx.stereo_aac(codec=b"sowt", sample_rate=8000, entry_rate_field=1000 << 16)
    assert _entry_figures(track, b"sowt", _entry(track))[0] == 1000


@pytest.mark.parametrize("length", [36, 44, 52, 56, 63])
def test_ad_309_cut_short_version_two_description_records_nothing(length):
    """AD-309: A version-2 description shorter than 64 bytes records no figures."""
    track = fx.stereo_aac(codec=b"lpcm", sample_rate=96000, channels=6, sound_version=2)
    entry = _entry(track)
    assert _entry_figures(track, b"lpcm", entry[:64])[:2] == (96000, 6)
    assert _entry_figures(track, b"lpcm", entry[:length]) == (None, None, None)


@pytest.mark.parametrize(
    "codec,bits,depth",
    [(b"lpcm", 24, 24), (b"lpcm", 32, 32), (b"in24", 16, 24), (b"mp4a", 24, None)],
)
def test_ad_309_version_two_bit_depth(codec, bits, depth):
    """AD-309: A version-2 bit depth is read for lpcm; a wide QuickTime code's is its own."""
    track = fx.stereo_aac(codec=codec, sample_rate=48000, sound_version=2, v2_bits=bits)
    assert _entry_figures(track, codec, _entry(track))[2] == depth


async def test_ad_309_saturated_rate_field_is_not_a_rate(tmp_path):
    """AD-309: A 16.16 rate field holding 65,535 reports no rate."""
    track = fx.stereo_aac(codec=b"sowt", sample_rate=88200)
    data = fx.Movie(brand=b"M4A ", timescale=88200, duration=88200, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "s.m4a", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].bit_depth) == (None, 16)


async def test_ad_309_unconfigured_alac_entry_reports_no_placeholders(tmp_path):
    """AD-309: An Apple Lossless entry without a configuration reports no rate or channels."""
    track = _alac(sample_rate=32000, alac_cookie_length=0)
    data = fx.Movie(brand=b"M4A ", timescale=32000, duration=470 * 4096, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "r.m4a", data))).media_properties
    assert (props.tracks[0].codec, props.tracks[0].sample_rate_hz) == ("alac", None)
    assert props.tracks[0].channels is None


async def test_ad_296_m4a_without_ftyp_keeps_its_duration(tmp_path):
    """AD-296: An M4A whose first box is moov is described with the container's duration."""
    data = _m4a()
    ftyp_size = int.from_bytes(data[:4], "big")
    assert data[4:8] == b"ftyp"
    props = (
        await AudioAdapter().project(_write(tmp_path, "n.m4a", data[ftyp_size:]))
    ).media_properties
    assert props.duration_seconds == pytest.approx(470 * 1024 / 48000, rel=0.01)


async def test_ad_309_version_two_sound_description_rate(tmp_path):
    """AD-309: A version-2 sound description's 64-bit rate outranks the library's misreading."""
    track = fx.stereo_aac(sample_rate=48000, sound_version=2)
    data = fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "v2.m4a", data))).media_properties
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (48000, 2)


@pytest.mark.parametrize(
    "overrides",
    [{"configured_sample_rate": 20_000_000}, {"alac_cookie_length": 20}],
    ids=["implausible-rate", "short-configuration"],
)
async def test_ad_309_unusable_alac_configuration_rate_is_ignored(tmp_path, overrides):
    """AD-309: An implausible or truncated configuration rate leaves the rate unset."""
    track = _alac(sample_rate=44100, configured_channels=1, **overrides)
    data = fx.Movie(brand=b"M4A ", timescale=44100, duration=470 * 4096, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "u.m4a", data))).media_properties
    expected_channels = 1 if "configured_sample_rate" in overrides else None
    assert (props.tracks[0].sample_rate_hz, props.tracks[0].channels) == (None, expected_channels)
    # The rest of the container is still read, including a later track.
    assert props.tracks[0].codec == "alac"
    data = _movie(tracks=[track, fx.hd_video()]).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "u.mov", data))).media_properties
    assert [t.codec for t in props.tracks] == ["alac", "avc1"]


async def test_ad_302_implausible_figures_are_left_unset(tmp_path):
    """AD-302: A header figure past any plausible bound is damage, not a description."""
    huge = (1 << 64) - 1
    body = fx.uint(0xD7, 1, 1) + fx.uint(0x83, 1, 1) + fx.string(0x86, "V_VP9")
    body += fx.element(0xE0, fx.uint(0xB0, huge, 8) + fx.uint(0xBA, 480, 2))
    audio = fx.uint(0xD7, 2, 1) + fx.uint(0x83, 2, 1) + fx.string(0x86, "A_OPUS")
    audio += fx.element(0xE1, fx.float8(0xB5, 48000.0) + fx.uint(0x9F, huge, 8))
    tracks = fx.ebml_tracks(fx.element(0xAE, body), fx.element(0xAE, audio))
    data = fx.matroska("matroska", fx.ebml_info(duration=1e-200) + tracks)
    props = (await VideoAdapter().project(_write(tmp_path, "h.mkv", data))).media_properties
    # The width is refused, so the displayed size is not reported as a lone height.
    assert (props.width, props.height, props.bitrate_bps) == (None, None, None)
    audio_track = next(t for t in props.tracks if t.kind == "audio")
    assert (audio_track.codec, audio_track.sample_rate_hz, audio_track.channels) == (
        "A_OPUS",
        48000,
        None,
    )


async def test_ad_309_alac_sample_rate_comes_from_its_configuration(tmp_path):
    """AD-309: The Apple Lossless configuration's sample rate outranks the entry's placeholder."""
    track = _alac(sample_rate=44100, configured_sample_rate=96000)
    data = fx.Movie(brand=b"M4A ", timescale=44100, duration=470 * 4096, tracks=[track]).bytes()
    props = (await AudioAdapter().project(_write(tmp_path, "hr.m4a", data))).media_properties
    assert props.tracks[0].sample_rate_hz == 96000
    data = _movie(tracks=[fx.hd_video(), track]).bytes()
    props = (await VideoAdapter().project(_write(tmp_path, "hr.mov", data))).media_properties
    assert next(t for t in props.tracks if t.kind == "audio").sample_rate_hz == 96000


def test_ad_309_configuration_search_order_in_a_sample_entry():
    """AD-309: A direct child outranks ``wave``; the first ``wave`` is searched; damage stops."""

    def entry(children: bytes) -> bytes:
        return fx.box(b"mp4a", b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 20 + children)

    def esds(channels: int) -> bytes:
        return fx._esds(fx.stereo_aac(configured_channels=channels))

    cases = [
        (esds(1) + fx.box(b"wave", esds(6)), 1),
        (fx.box(b"wave", esds(6)) + fx.box(b"wave", esds(1)), 6),
        (struct.pack(">I4s", 4, b"junk") + esds(1), None),
    ]
    for children, channels in cases:
        track = containers.TrackFacts(kind="audio")
        containers._read_audio_entry(track, b"mp4a", entry(children)[8:], iso_version=0)
        assert track.channels == channels


# ---------------------------------------------------------------------------
# AD-304: registry
# ---------------------------------------------------------------------------

_AUDIO_EXTENSIONS = [".mp3", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".opus"]
_VIDEO_EXTENSIONS = [".mp4", ".m4v", ".mov", ".webm", ".mkv"]


def test_ad_304_registry_and_extension_inference():
    """AD-304: Process-wide registration; extensions infer; never OS-openable."""
    from sage.source_adapters.registry import (
        build_source_adapter_registry,
        openable_source_extensions,
    )

    registry = build_source_adapter_registry()
    assert isinstance(registry[SourceType.AUDIO], AudioAdapter)
    assert isinstance(registry[SourceType.VIDEO], VideoAdapter)
    assert registry[SourceType.AUDIO].EXTENSIONS == _AUDIO_EXTENSIONS
    assert registry[SourceType.VIDEO].EXTENSIONS == _VIDEO_EXTENSIONS
    openable = openable_source_extensions()
    assert not openable & set(_AUDIO_EXTENSIONS + _VIDEO_EXTENSIONS)


@pytest.mark.parametrize(
    "extension,source_type",
    [(e, SourceType.AUDIO) for e in _AUDIO_EXTENSIONS]
    + [(e, SourceType.VIDEO) for e in _VIDEO_EXTENSIONS],
)
def test_ad_304_extension_infers_source_type(ingestion_service, extension, source_type):
    """AD-304: Ingestion infers each recording extension's source type."""
    from sage.source_adapters.registry import build_source_adapter_registry

    ingestion_service._adapters = build_source_adapter_registry()
    assert ingestion_service.infer_source_type("clip" + extension.upper()) == source_type


def test_ad_304_every_registered_extension_is_published():
    """AD-304: The published format list names every extension a registered adapter claims."""
    from sage.sage_api_tools import _REGISTERED_SOURCE_FORMATS
    from sage.source_adapters.registry import build_source_adapter_registry

    published = set(_REGISTERED_SOURCE_FORMATS.replace("(", " ").replace(")", " ").split())
    published = {token.rstrip(",") for token in published}
    for source_type, adapter in build_source_adapter_registry().items():
        assert f"{source_type.value}" in published, source_type
        for extension in adapter.EXTENSIONS:
            assert extension in published, (source_type, extension)


# ---------------------------------------------------------------------------
# AD-308, AD-309, AD-310
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "audio", "codec": "pcm", "extra": 1},
        {"kind": "subtitle", "codec": "x"},
        {"kind": "audio", "codec": "pcm", "sample_rate_hz": 0},
        {"kind": "audio", "codec": "pcm", "channels": 0},
        {"kind": "audio", "codec": "pcm", "bit_depth": 0},
        {"kind": "video", "codec": "avc1", "frame_rate": 0},
        {"kind": "video", "codec": "avc1", "frame_rate": math.nan},
        {"kind": "video", "codec": "avc1", "frame_rate": math.inf},
        {"kind": "audio", "codec": "p\x00cm"},
        {"kind": "audio", "codec": "c" * 65},
    ],
)
def test_ad_308_track_refuses_unrepresentable_values(fields):
    """AD-308: The track record refuses what it cannot store or mean."""
    with pytest.raises(ValidationError):
        MediaTrack(**fields)


def test_ad_308_record_bounds_and_round_trip():
    """AD-308: Track count and bit rate are bounded; a valid record round-trips."""
    track = {"kind": "audio", "codec": "pcm"}
    with pytest.raises(ValidationError):
        MediaProperties(media_type="audio/wav", tracks=[track] * 65)
    with pytest.raises(ValidationError):
        MediaProperties(media_type="audio/wav", bitrate_bps=-1)
    record = MediaProperties(
        media_type="video/mp4",
        width=1920,
        height=1080,
        duration_seconds=10.01,
        bitrate_bps=4_000_000,
        tracks=[
            {"kind": "video", "codec": "avc1", "frame_rate": 29.97},
            {"kind": "audio", "codec": "mp4a", "sample_rate_hz": 48000, "channels": 2},
        ],
    )
    dumped = record.model_dump(mode="json")
    assert MediaProperties.model_validate(json.loads(json.dumps(dumped))) == record


async def test_ad_309_theora_stream_is_a_video_track(tmp_path):
    """AD-309: An Ogg whose first stream is Theora reports a video track."""
    data = fx.ogg(b"\x80theora" + bytes(34), b"\x81theora" + bytes(8), last_granule=30)
    props = (await AudioAdapter().project(_write(tmp_path, "t.ogg", data))).media_properties
    [track] = props.tracks
    assert (track.kind, track.codec) == ("video", "theora")


async def test_ad_309_theora_stream_takes_no_audio_figures(tmp_path, monkeypatch):
    """AD-309: The audio figure library's playing time is not reported for a video stream."""
    from types import SimpleNamespace

    figures = SimpleNamespace(
        duration=5.0, bitrate=64, samplerate=None, channels=None, bitdepth=None
    )
    monkeypatch.setattr(av.TinyTag, "get", lambda *a, **k: figures)
    data = fx.ogg(b"\x80theora" + bytes(34), b"\x81theora" + bytes(8), last_granule=30)
    props = (await AudioAdapter().project(_write(tmp_path, "t.ogg", data))).media_properties
    assert (props.tracks[0].kind, props.duration_seconds, props.bitrate_bps) == (
        "video",
        None,
        None,
    )


@pytest.mark.parametrize(
    "name,data,codec",
    [
        ("pcm.wav", fx.wav(format_tag=1), "pcm"),
        ("float.wav", fx.wav(format_tag=3, bits=32), "pcm_float"),
        ("ext.wav", fx.wav(format_tag=0xFFFE, subformat=1), "pcm"),
        ("mp3.wav", fx.wav(format_tag=0x0055), "wav_format_0x0055"),
        ("v.ogg", fx.ogg_vorbis(), "vorbis"),
        ("o.ogg", fx.ogg_opus(), "opus"),
        ("f.oga", fx.ogg_flac(), "flac"),
        ("s.ogg", fx.ogg_speex(), "speex"),
        ("l.m4a", _m4a(b"alac"), "alac"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_ad_309_codec_from_container(tmp_path, name, data, codec):
    """AD-309: The codec label is what the bytes carry."""
    props = (await AudioAdapter().project(_write(tmp_path, name, data))).media_properties
    assert props.tracks[0].codec == codec


@pytest.mark.parametrize(
    "adapter,name,build",
    [
        (
            AudioAdapter,
            "mono.m4a",
            lambda: fx.Movie(
                brand=b"M4A ",
                timescale=48000,
                duration=470 * 1024,
                tracks=[fx.stereo_aac(configured_channels=1)],
            ).bytes(),
        ),
        (
            VideoAdapter,
            "mono.mp4",
            lambda: _movie(tracks=[fx.stereo_aac(configured_channels=1)]).bytes(),
        ),
        (
            AudioAdapter,
            "mono_alac.m4a",
            lambda: fx.Movie(
                brand=b"M4A ",
                timescale=44100,
                duration=470 * 4096,
                tracks=[_alac(configured_channels=1)],
            ).bytes(),
        ),
        (
            VideoAdapter,
            "mono_alac.mov",
            lambda: _movie(tracks=[fx.hd_video(), _alac(configured_channels=1)]).bytes(),
        ),
    ],
)
async def test_ad_309_aac_configuration_outranks_placeholder(tmp_path, adapter, name, build):
    """AD-309: The decoder configuration, not the placeholder count, gives channels."""
    props = (await adapter().project(_write(tmp_path, name, build()))).media_properties
    [audio] = [t for t in props.tracks if t.kind == "audio"]
    assert audio.channels == 1


def _pcm_m4a(channels: int) -> bytes:
    track = fx.stereo_aac(codec=b"sowt", channels=channels)
    return fx.Movie(brand=b"M4A ", timescale=48000, duration=470 * 1024, tracks=[track]).bytes()


async def test_ad_309_pcm_entry_figures_stand(tmp_path):
    """AD-309: An uncompressed entry's channel count and sample size are the stream's."""
    props = (await AudioAdapter().project(_write(tmp_path, "p.m4a", _pcm_m4a(1)))).media_properties
    track = props.tracks[0]
    assert (track.codec, track.sample_rate_hz, track.channels, track.bit_depth) == (
        "sowt",
        48000,
        1,
        16,
    )


async def test_ad_310_figure_reader_failure_leaves_figures_unset(tmp_path, monkeypatch, caplog):
    """AD-310: The container sniff admits; a library failure costs only its figures."""

    def explode(*_a, **_k):
        raise RuntimeError("tinytag broke")

    monkeypatch.setattr(av.TinyTag, "get", explode)
    path = _write(tmp_path, "a.mp3", fx.mp3())
    with caplog.at_level(logging.DEBUG, logger=av.__name__):
        props = (await AudioAdapter().project(path)).media_properties
    assert props.media_type == "audio/mpeg"
    [track] = props.tracks
    assert (track.codec, track.sample_rate_hz, track.channels, track.bit_depth) == (
        "mp3",
        44100,
        2,
        None,
    )
    assert (props.duration_seconds, props.bitrate_bps) == (None, None)
    assert any("a.mp3" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# AD-305 to AD-307: through ingestion
# ---------------------------------------------------------------------------


async def _ingest(service, tmp_vault_dir: Path, name: str, data: bytes, *, force: bool = False):
    from sage.models.schemas import IngestRequest

    path = tmp_vault_dir / name
    path.write_bytes(data)
    return await service.ingest(IngestRequest(source=str(path), force=force))


@pytest.fixture
def media_ingestion(ingestion_service, pg_pool):
    from sage.adapters.content_store_postgres import PostgresContentStore

    service = ingestion_service
    service._adapters[SourceType.AUDIO] = AudioAdapter()
    service._adapters[SourceType.VIDEO] = VideoAdapter()
    service._content_store = PostgresContentStore(pg_pool)
    return service


@pytest.mark.parametrize(
    "name,data",
    [("harbour_soundscape.wav", fx.wav()), ("harbour_walkthrough.mp4", _movie().bytes())],
    ids=["audio", "video"],
)
async def test_ad_305_text_dimensions_not_applicable(
    media_ingestion, graph_store, tmp_vault_dir, name, data
):
    """AD-305: No text dimensions; the title still finds it, without an advisory."""
    from sage.models.coverage import EMPTY_READABLE_PROJECTION

    result = await _ingest(media_ingestion, tmp_vault_dir, name, data)
    doc = await graph_store.get_document(result.document.id)
    coverage = doc.processing_coverage
    for dimension in ("projection", "keyword_indexing", "passage_embeddings"):
        recorded = getattr(coverage, dimension)
        assert recorded.scope == "not_applicable", dimension
        assert recorded.limitations == ["media_recording"], dimension
        assert recorded.counts == [], dimension
    assert coverage.abstraction_evidence.scope == "not_applicable"
    assert coverage.abstraction_evidence.limitations == [EMPTY_READABLE_PROJECTION]
    store = media_ingestion._content_store
    assert await store.get_all_chunks(result.document.id) == []
    # Nothing is left to index, so indexing is complete.
    assert doc.indexed_at is not None

    from sage.services.retrieval import coverage_limits_discovery

    assert coverage_limits_discovery(coverage, semantic=True) is False
    assert coverage_limits_discovery(coverage, semantic=False) is False


async def test_ad_305_title_edit_keeps_text_dimensions_not_applicable(
    media_ingestion, graph_store, tmp_vault_dir, lock_manager, minimal_config
):
    """AD-305: Re-deriving the retrieval text does not reopen a recording's dimensions."""
    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService
    from sage.services.retrieval import coverage_limits_discovery

    result = await _ingest(media_ingestion, tmp_vault_dir, "harbour.wav", fx.wav())
    metadata = MetadataService(
        graph_store, lock_manager, minimal_config, media_ingestion._content_store
    )
    await metadata._update_metadata(
        result.document.id, UpdateMetadataRequest(title="Harbour at dawn")
    )
    doc = await graph_store.get_document(result.document.id)
    assert doc.title == "Harbour at dawn"
    coverage = doc.processing_coverage
    for dimension in ("projection", "keyword_indexing", "passage_embeddings"):
        assert getattr(coverage, dimension).scope == "not_applicable", dimension
    assert coverage.abstraction_evidence.scope == "not_applicable"
    assert coverage_limits_discovery(coverage, semantic=False) is False


async def test_ad_305_title_edit_keeps_empty_document_abstraction_not_applicable(
    media_ingestion, graph_store, tmp_vault_dir, lock_manager, minimal_config
):
    """AD-305: The same holds for any not-applicable dimension, not only a recording's."""
    from sage.models.coverage import EMPTY_READABLE_PROJECTION
    from sage.models.schemas import UpdateMetadataRequest
    from sage.services.metadata import MetadataService

    result = await _ingest(media_ingestion, tmp_vault_dir, "blank.md", b"")
    before = (await graph_store.get_document(result.document.id)).processing_coverage
    assert before.abstraction_evidence.scope == "not_applicable"
    metadata = MetadataService(
        graph_store, lock_manager, minimal_config, media_ingestion._content_store
    )
    await metadata._update_metadata(result.document.id, UpdateMetadataRequest(title="Blank"))
    after = (await graph_store.get_document(result.document.id)).processing_coverage
    assert after.abstraction_evidence.scope == "not_applicable"
    assert after.abstraction_evidence.limitations == [EMPTY_READABLE_PROJECTION]


async def test_ad_306_retention_is_byte_identical(
    media_ingestion, graph_store, tmp_vault_dir, minimal_config
):
    """AD-306: Bytes, hashes and the full record survive ingest."""
    data = _movie(
        metadata={
            "com.apple.quicktime.location.ISO6709": "-33.8568+151.2153/",
            "com.apple.quicktime.make": "Apple",
            "com.apple.quicktime.model": "iPhone 15",
        }
    ).bytes()
    expected = (
        await VideoAdapter().project(_write(tmp_vault_dir.parent, "probe.mp4", data))
    ).media_properties
    assert expected.capture_location is not None and len(expected.tracks) == 2
    result = await _ingest(media_ingestion, tmp_vault_dir, "harbour.mp4", data)
    doc = await graph_store.get_document(result.document.id)
    retained = tmp_vault_dir / "sources" / doc.source_path
    assert retained.read_bytes() == data
    assert doc.source_content_hash == "sha256:" + hashlib.sha256(data).hexdigest()
    assert doc.stored_content_hash == doc.source_content_hash
    assert doc.media_properties == expected

    from sage.services.documents import DocumentsService

    read = await DocumentsService(graph_store, minimal_config).get_document_with_content(
        doc.id, include_content=False, write_to_path=None
    )
    assert (read.body_form, read.media_type) == ("media", "video/mp4")


async def test_ad_307_force_reingest_rewrites_record(media_ingestion, graph_store, tmp_vault_dir):
    """AD-307: The force branch restores a cleared record."""
    data = fx.wav()
    first = await _ingest(media_ingestion, tmp_vault_dir, "tone.wav", data)
    await graph_store.update_document(first.document.id, {"media_properties": None})
    assert (await graph_store.get_document(first.document.id)).media_properties is None
    second = await _ingest(media_ingestion, tmp_vault_dir, "tone.wav", data, force=True)
    assert second.document.id == first.document.id
    doc = await graph_store.get_document(first.document.id)
    assert doc.media_properties.duration_seconds == pytest.approx(1.5)
    assert doc.media_properties.tracks[0].codec == "pcm"
