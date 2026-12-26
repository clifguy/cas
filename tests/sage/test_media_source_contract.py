"""Media source types in the SAGE contract (CAS-ADR-061, CAS-ADR-039).

Images, audio and video are source types of their own. A media body is its
content, so a read declares it as ``media`` with its media type and delivers
it, where a binary container is refused. Intrinsic properties are a
system-populated record that reads expose and metadata writes refuse. A
coverage dimension with nothing to process is ``not_applicable``, which the
search coverage advisory treats as a declared absence, not as limited coverage.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage.api.errors import BinaryContentRefusedError, ContentTooLargeError
from sage.models.coverage import CoverageDimension, ProcessingCoverage, ProcessingIdentity
from sage.models.enums import (
    BINARY_CONTAINER_SOURCE_TYPES,
    MEDIA_SOURCE_TYPES,
    EdgeType,
    SourceType,
)
from sage.models.schemas import (
    BulkMetadataItem,
    Document,
    DocumentSummary,
    MediaProperties,
    UpdateMetadataRequest,
)
from sage.services.documents import DocumentsService
from sage.services.retrieval import coverage_limits_discovery
from tests.sage.conftest import stored_test_edge

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MEDIA = {"image", "audio", "video"}

# A tiny but real PNG signature followed by arbitrary bytes; the read path
# never parses media, so only byte fidelity matters.
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(256))


def _id(name: str) -> str:
    return f"{hashlib.sha256(name.encode()).hexdigest()[:8]}_{name}"


def _seed_bytes(tmp_vault_dir: Path, relative: str, data: bytes) -> Path:
    full = tmp_vault_dir / "sources" / relative
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(data)
    return full


async def _persist(
    graph_store,
    *,
    name: str,
    source_type: SourceType,
    source_path: str,
    media_properties: MediaProperties | None = None,
) -> Document:
    now = datetime.now(timezone.utc)
    doc = Document(
        id=_id(name),
        title=name,
        source_type=source_type,
        source_path=source_path,
        lifecycle_status="active",
        source_content_hash=f"sha256:{hashlib.sha256(name.encode()).hexdigest()}",
        adapter_version="1.0",
        created_by="test",
        created_at=now,
        last_modified_by="test",
        updated_at=now,
        media_properties=media_properties,
    )
    await graph_store.insert_document(doc)
    return doc


# ---------------------------------------------------------------------------
# Vocabulary and partitions
# ---------------------------------------------------------------------------


def test_media_categories_are_source_types_on_every_published_vocabulary():
    """The enum, the Core spec and the vault-config key set all carry the three.

    The existing parity test holds the three copies equal; this pins that the
    media categories are actually in them, so the parity test cannot pass by
    all three copies omitting them together.
    """
    import yaml

    members = {member.value for member in SourceType}
    spec = yaml.safe_load((_REPO_ROOT / "docs/fs/sage/sage_core_api.openapi.yaml").read_text())
    vault_config = json.loads((_REPO_ROOT / "docs/fs/sage/vault_config.schema.json").read_text())

    assert _MEDIA <= members
    assert _MEDIA <= set(spec["components"]["schemas"]["SourceType"]["enum"])
    assert _MEDIA <= set(vault_config["properties"]["adapter_defaults"]["propertyNames"]["enum"])


def test_media_partition_is_the_three_categories_and_disjoint_from_containers():
    assert {member.value for member in MEDIA_SOURCE_TYPES} == _MEDIA
    assert not (MEDIA_SOURCE_TYPES & BINARY_CONTAINER_SOURCE_TYPES)


# ---------------------------------------------------------------------------
# The media-properties record
# ---------------------------------------------------------------------------


def test_media_properties_requires_media_type_and_refuses_undeclared_keys():
    props = MediaProperties(
        media_type="image/png",
        width=640,
        height=480,
        capture_time="2026-12-01T10:00:00Z",
        capture_location={"latitude": 47.6, "longitude": -122.3},
        capture_device="Example Camera",
    )
    assert props.capture_location is not None and props.capture_location.altitude is None

    with pytest.raises(ValidationError):
        MediaProperties(width=640)  # media_type missing
    with pytest.raises(ValidationError):
        MediaProperties(media_type="image/png", caption="authored text")
    with pytest.raises(ValidationError):
        MediaProperties(media_type="audio/mpeg", duration_seconds=-1)


@pytest.mark.parametrize(
    "media_type", ["image/svg+xml", "application/vnd.ms-excel", "audio/x-m4a", "VIDEO/MP4"]
)
def test_media_type_accepts_bare_type_and_subtype(media_type):
    assert MediaProperties(media_type=media_type).media_type == media_type


@pytest.mark.parametrize(
    "media_type",
    [
        "",
        "png",
        "image/",
        "/png",
        "image/png; charset=binary",
        "image/png\r\nX-Injected: 1",
        "image /png",
        "image/png/extra",
    ],
)
def test_media_type_refuses_anything_but_a_bare_type_and_subtype(media_type):
    """The value becomes a response Content-Type, so only the bare form is held."""
    with pytest.raises(ValidationError):
        MediaProperties(media_type=media_type)


@pytest.mark.parametrize(
    "props",
    [
        {"duration_seconds": float("inf")},
        {"duration_seconds": float("nan")},
        {"capture_location": {"latitude": 0, "longitude": 0, "altitude": float("nan")}},
        {"capture_location": {"latitude": 0, "longitude": 0, "altitude": float("-inf")}},
    ],
)
def test_media_properties_refuse_numbers_the_stored_record_cannot_hold(props):
    """The record is stored as jsonb, which has no NaN or infinity."""
    with pytest.raises(ValidationError):
        MediaProperties(media_type="video/mp4", **props)


@pytest.mark.parametrize("device", ["Example Camera\x00\x00", "Example \ud800 Camera"])
def test_capture_device_refuses_text_the_stored_record_cannot_hold(device):
    """jsonb holds no NUL character and no unpaired surrogate."""
    with pytest.raises(ValidationError):
        MediaProperties(media_type="image/jpeg", capture_device=device)
    assert MediaProperties(media_type="image/jpeg", capture_device="Caméra\t1").capture_device


def test_capture_time_carries_its_offset_or_is_unset():
    """The published form is an RFC 3339 date-time, which requires an offset."""
    aware = MediaProperties(media_type="image/jpeg", capture_time="2026-12-01T10:00:00+09:00")
    assert aware.capture_time.utcoffset() is not None
    with pytest.raises(ValidationError):
        MediaProperties(media_type="image/jpeg", capture_time="2026-12-01T10:00:00")


@pytest.mark.parametrize(
    "props",
    [
        {"width": -1},
        {"height": -1},
        {"capture_location": {"latitude": 90.5, "longitude": 0}},
        {"capture_location": {"latitude": -90.5, "longitude": 0}},
        {"capture_location": {"latitude": 0, "longitude": 180.5}},
        {"capture_location": {"latitude": 0, "longitude": -180.5}},
    ],
)
def test_media_properties_refuse_out_of_range_dimensions_and_coordinates(props):
    with pytest.raises(ValidationError):
        MediaProperties(media_type="image/png", **props)


def test_body_form_vocabulary_matches_between_model_and_spec():
    """The read model and the published enum both carry ``media``, and agree."""
    import typing

    import yaml

    from sage.models.schemas import DocumentWithContent

    spec = yaml.safe_load((_REPO_ROOT / "docs/fs/sage/sage_core_api.openapi.yaml").read_text())
    published = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "body_form" and isinstance(value, dict) and "enum" in value:
                    published.append({v for v in value["enum"] if v is not None})
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(spec["components"]["schemas"])
    (literal,) = [
        arg
        for arg in typing.get_args(DocumentWithContent.model_fields["body_form"].annotation)
        if arg is not type(None)
    ]
    modelled = set(typing.get_args(literal))

    assert published, "the spec publishes no body_form enum"
    assert "media" in modelled
    assert all(values == modelled for values in published)


# Every member set, so a writer that drops a nested or non-JSON-native value
# (the capture time and location) cannot round-trip unnoticed.
_FULL_PROPS = MediaProperties(
    media_type="video/mp4",
    width=1920,
    height=1080,
    duration_seconds=12.5,
    capture_time="2026-12-01T10:00:00Z",
    capture_location={"latitude": 47.6, "longitude": -122.3, "altitude": 52.0},
    capture_device="Example Camera",
)


async def test_media_properties_round_trip_storage_and_reach_summaries(graph_store, tmp_vault_dir):
    props = _FULL_PROPS
    image = await _persist(
        graph_store,
        name="mp_image",
        source_type=SourceType.IMAGE,
        source_path="mp_image.png",
        media_properties=props,
    )
    text = await _persist(
        graph_store, name="mp_text", source_type=SourceType.MARKDOWN, source_path="mp_text.md"
    )

    stored = await graph_store.get_document(image.id)
    assert stored.media_properties == props
    assert DocumentSummary.from_document(stored).media_properties == props

    stored_text = await graph_store.get_document(text.id)
    assert stored_text.media_properties is None
    assert DocumentSummary.from_document(stored_text).media_properties is None


async def test_bootstrap_adds_the_column_to_a_vault_provisioned_without_it(
    graph_store, pg_pool, pg_schema
):
    """An existing vault gains a nullable, default-free column on its next open.

    Every test schema is created with the column, so this drops it to stand in
    for a vault provisioned before the record existed, then reruns bootstrap.
    """
    from sage.storage.postgres.schema import bootstrap_schema

    column_query = (
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = 'documents' "
        "AND column_name = 'media_properties'"
    )
    async with pg_pool.connection() as conn:
        # A freshly provisioned vault declares the same column the upgrade adds.
        fresh = await (await conn.execute(column_query, (pg_schema,))).fetchall()
        assert fresh == [("jsonb", "YES", None)]
        await conn.execute("ALTER TABLE documents DROP COLUMN media_properties")
        try:
            assert await (await conn.execute(column_query, (pg_schema,))).fetchall() == []
            await bootstrap_schema(conn, schema=pg_schema, create_extensions=False)
            # Read before the restore below, which would otherwise supply the
            # column a broken bootstrap left out.
            rows = await (await conn.execute(column_query, (pg_schema,))).fetchall()
        finally:
            # Keep the shared session schema whole for later tests.
            await conn.execute(
                "ALTER TABLE documents ADD COLUMN IF NOT EXISTS media_properties jsonb"
            )
            await conn.commit()
    assert rows == [("jsonb", "YES", None)]

    doc = await _persist(
        graph_store,
        name="mp_upgraded",
        source_type=SourceType.IMAGE,
        source_path="mp_upgraded.png",
        media_properties=_FULL_PROPS,
    )
    assert (await graph_store.get_document(doc.id)).media_properties == _FULL_PROPS


async def test_media_properties_written_by_a_document_update_round_trip(graph_store):
    """The internal update path stores the record the same way insert does."""
    doc = await _persist(
        graph_store, name="mp_update", source_type=SourceType.VIDEO, source_path="mp_update.mp4"
    )
    assert doc.media_properties is None

    await graph_store.update_document(
        doc.id, {"media_properties": _FULL_PROPS}, advance_version=False
    )
    assert (await graph_store.get_document(doc.id)).media_properties == _FULL_PROPS

    await graph_store.update_document(doc.id, {"media_properties": None}, advance_version=False)
    assert (await graph_store.get_document(doc.id)).media_properties is None


async def test_stored_record_omits_unset_properties(graph_store, pg_pool):
    """The column holds only the properties a recording declares, never nulls."""
    doc = await _persist(
        graph_store, name="mp_sparse", source_type=SourceType.AUDIO, source_path="mp_sparse.mp3"
    )
    await graph_store.update_document(
        doc.id,
        {"media_properties": {"media_type": "audio/mpeg", "duration_seconds": 3.0}},
        advance_version=False,
    )
    async with pg_pool.connection() as conn:
        (stored,) = await (
            await conn.execute("SELECT media_properties FROM documents WHERE id = %s", (doc.id,))
        ).fetchone()
    assert stored == {"media_type": "audio/mpeg", "duration_seconds": 3.0}
    # A record stored without the per-track keys reads back with their defaults.
    read = (await graph_store.get_document(doc.id)).media_properties
    assert (read.tracks, read.bitrate_bps, read.duration_seconds) == ([], None, 3.0)


async def test_a_record_given_as_a_mapping_is_validated_before_it_is_stored(graph_store):
    doc = await _persist(
        graph_store, name="mp_invalid", source_type=SourceType.IMAGE, source_path="mp_invalid.png"
    )
    with pytest.raises(ValidationError):
        await graph_store.update_document(
            doc.id, {"media_properties": {"media_type": "not a media type"}}, advance_version=False
        )
    assert (await graph_store.get_document(doc.id)).media_properties is None


async def test_media_properties_reach_traversal_results_through_the_query(graph_store):
    """A traversal row read from storage carries the target's record."""
    text = await _persist(
        graph_store, name="mp_walk_text", source_type=SourceType.MARKDOWN, source_path="w.md"
    )
    image = await _persist(
        graph_store,
        name="mp_walk_image",
        source_type=SourceType.IMAGE,
        source_path="w.png",
        media_properties=_FULL_PROPS,
    )
    await graph_store.insert_edge(
        stored_test_edge(
            id=str(uuid.uuid4()),
            source_id=text.id,
            target_id=image.id,
            edge_type=EdgeType.REFERENCES,
            created_at=datetime.now(timezone.utc),
        )
    )

    rows = await graph_store.traverse(
        start_id=text.id, edge_type="references", direction="outbound", depth=1
    )
    by_doc = {row["doc_id"]: DocumentSummary.from_traversal_row(row) for row in rows}
    assert by_doc[image.id].media_properties == _FULL_PROPS

    back = await graph_store.traverse(
        start_id=image.id, edge_type="references", direction="inbound", depth=1
    )
    assert [DocumentSummary.from_traversal_row(row).media_properties for row in back] == [None]


@pytest.mark.parametrize("model", [UpdateMetadataRequest, BulkMetadataItem])
def test_metadata_writes_do_not_declare_media_properties(model):
    """System-populated: no ordinary metadata write accepts the record."""
    assert "media_properties" not in model.model_fields
    payload = {"media_properties": {"media_type": "image/png"}}
    if model is BulkMetadataItem:
        payload["document_id"] = _id("anything")
    with pytest.raises(ValidationError) as exc_info:
        model.model_validate(payload)
    assert any(error["type"] == "extra_forbidden" for error in exc_info.value.errors())


# ---------------------------------------------------------------------------
# Media body-form on reads
# ---------------------------------------------------------------------------


async def test_media_read_delivers_bytes_and_declares_media_with_its_type(
    tmp_vault_dir, graph_store, minimal_config
):
    service = DocumentsService(graph_store, minimal_config)
    _seed_bytes(tmp_vault_dir, "shot.png", _PNG_BYTES)
    doc = await _persist(
        graph_store,
        name="media_shot",
        source_type=SourceType.IMAGE,
        source_path="shot.png",
        # Deliberately not what the extension implies: the declared type wins.
        media_properties=MediaProperties(media_type="image/webp"),
    )

    response = await service.get_document_with_content(
        doc.id, include_content=True, write_to_path=None
    )

    assert response.body_form == "media"
    assert response.media_type == "image/webp"
    assert base64.b64decode(response.content) == _PNG_BYTES
    assert response.read_meta.body_present is True
    assert response.read_meta.body_length == len(_PNG_BYTES)


async def test_media_read_without_content_still_declares_form_and_type(
    tmp_vault_dir, graph_store, minimal_config
):
    service = DocumentsService(graph_store, minimal_config)
    doc = await _persist(
        graph_store,
        name="media_meta_only",
        source_type=SourceType.AUDIO,
        source_path="clip.mp3",
        media_properties=MediaProperties(media_type="audio/mpeg", duration_seconds=1.5),
    )

    response = await service.get_document_with_content(
        doc.id, include_content=False, write_to_path=None
    )

    assert response.body_form == "media"
    assert response.media_type == "audio/mpeg"
    assert response.content is None


async def test_media_type_falls_back_to_the_stored_filename(
    tmp_vault_dir, graph_store, minimal_config
):
    """Before an adapter has populated the record, the filename still answers."""
    service = DocumentsService(graph_store, minimal_config)
    _seed_bytes(tmp_vault_dir, "frame.png", _PNG_BYTES)
    doc = await _persist(
        graph_store, name="media_fallback", source_type=SourceType.IMAGE, source_path="frame.png"
    )

    response = await service.get_document_with_content(
        doc.id, include_content=True, write_to_path=None
    )

    assert response.body_form == "media"
    assert response.media_type == "image/png"


async def test_media_type_falls_back_to_octet_stream_when_nothing_declares_one(
    tmp_vault_dir, graph_store, minimal_config
):
    service = DocumentsService(graph_store, minimal_config)
    _seed_bytes(tmp_vault_dir, "recording.unknownext", b"opaque")
    doc = await _persist(
        graph_store,
        name="media_opaque",
        source_type=SourceType.AUDIO,
        source_path="recording.unknownext",
    )

    response = await service.get_document_with_content(
        doc.id, include_content=False, write_to_path=None
    )

    assert response.body_form == "media"
    assert response.media_type == "application/octet-stream"


@pytest.mark.parametrize(
    ("source_type", "path", "expected_form"),
    [
        (SourceType.MARKDOWN, "plain.md", "text"),
        (SourceType.STRUCTURED_DATA, "data.json", "text"),
    ],
)
async def test_non_media_reads_keep_their_form_and_carry_no_media_type(
    tmp_vault_dir, graph_store, minimal_config, source_type, path, expected_form
):
    service = DocumentsService(graph_store, minimal_config)
    _seed_bytes(tmp_vault_dir, path, b"{}\n")
    doc = await _persist(
        graph_store, name=f"control_{source_type.value}", source_type=source_type, source_path=path
    )

    response = await service.get_document_with_content(
        doc.id, include_content=True, write_to_path=None
    )

    assert response.body_form == expected_form
    assert response.media_type is None


async def test_container_refusal_stays_limited_to_containers(
    tmp_vault_dir, graph_store, minimal_config
):
    """Control for the media arm: a container is still refused inline."""
    service = DocumentsService(graph_store, minimal_config)
    doc = await _persist(
        graph_store, name="container_docx", source_type=SourceType.DOCX, source_path="c.docx"
    )
    with pytest.raises(BinaryContentRefusedError):
        await service.get_document_with_content(doc.id, include_content=True, write_to_path=None)
    response = await service.get_document_with_content(
        doc.id, include_content=False, write_to_path=None
    )
    assert response.body_form == "binary"
    assert response.media_type is None


async def test_media_inline_delivery_keeps_the_inline_bound(
    tmp_vault_dir, graph_store, minimal_config, monkeypatch
):
    monkeypatch.setenv("SAGE_MAX_INLINE_CONTENT_BYTES", "16")
    service = DocumentsService(graph_store, minimal_config)
    _seed_bytes(tmp_vault_dir, "big.png", _PNG_BYTES)
    doc = await _persist(
        graph_store, name="media_big", source_type=SourceType.IMAGE, source_path="big.png"
    )
    with pytest.raises(ContentTooLargeError):
        await service.get_document_with_content(doc.id, include_content=True, write_to_path=None)


async def test_content_route_serves_media_under_its_declared_type(
    tmp_vault_dir, graph_store, minimal_config
):
    service = DocumentsService(graph_store, minimal_config)
    _seed_bytes(tmp_vault_dir, "track.bin", b"ID3fake")
    doc = await _persist(
        graph_store,
        name="media_route",
        source_type=SourceType.AUDIO,
        source_path="track.bin",
        media_properties=MediaProperties(media_type="audio/mpeg"),
    )

    delivery = await service.get_document_content(doc.id)

    assert delivery.media_type == "audio/mpeg"
    with delivery.source as source:
        assert b"".join(source) == b"ID3fake"


# ---------------------------------------------------------------------------
# Coverage advisory: not_applicable is a declared absence
# ---------------------------------------------------------------------------

_IDENTITY = ProcessingIdentity(
    source_hash="sha256:" + "0" * 64,
    adapter="test:1",
    policy="test",
    configuration={},
    tokenization="test",
)


def _dimension(scope: str) -> CoverageDimension:
    if scope == "complete":
        return CoverageDimension(
            scope="complete",
            identity=_IDENTITY,
            counts=[{"unit": "passages", "observed": 1, "represented": 1, "total": 1}],
            unknown_remainder=False,
        )
    if scope == "limited":
        return CoverageDimension(
            scope="limited",
            identity=_IDENTITY,
            counts=[{"unit": "passages", "observed": 2, "represented": 1, "total": 2}],
        )
    return CoverageDimension(scope=scope)


def _coverage(keyword: str, embeddings: str) -> ProcessingCoverage:
    return ProcessingCoverage(
        keyword_indexing=_dimension(keyword), passage_embeddings=_dimension(embeddings)
    )


@pytest.mark.parametrize("semantic", [True, False])
@pytest.mark.parametrize(
    ("keyword", "embeddings"),
    [
        ("not_applicable", "not_applicable"),
        ("complete", "not_applicable"),
        ("not_applicable", "complete"),
        ("complete", "complete"),
    ],
)
def test_declared_absence_does_not_limit_discovery(semantic, keyword, embeddings):
    assert coverage_limits_discovery(_coverage(keyword, embeddings), semantic=semantic) is False


@pytest.mark.parametrize("semantic", [True, False])
@pytest.mark.parametrize("scope", ["limited", "unknown", "pending"])
def test_limited_unknown_and_pending_keyword_coverage_still_limit(semantic, scope):
    assert coverage_limits_discovery(_coverage(scope, "complete"), semantic=semantic) is True


@pytest.mark.parametrize("scope", ["limited", "unknown", "pending"])
def test_embedding_coverage_limits_semantic_discovery_only(scope):
    coverage = _coverage("not_applicable", scope)
    assert coverage_limits_discovery(coverage, semantic=True) is True
    assert coverage_limits_discovery(coverage, semantic=False) is False
