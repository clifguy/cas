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
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from sage.api.errors import BinaryContentRefusedError, ContentTooLargeError
from sage.models.coverage import CoverageDimension, ProcessingCoverage, ProcessingIdentity
from sage.models.enums import (
    BINARY_CONTAINER_SOURCE_TYPES,
    MEDIA_SOURCE_TYPES,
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


async def test_media_properties_round_trip_storage_and_reach_summaries(graph_store, tmp_vault_dir):
    props = MediaProperties(media_type="image/png", width=2, height=3)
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
    assert b"".join(delivery.chunks) == b"ID3fake"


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
