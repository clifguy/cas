"""An ingest reports what each step against the vault-source store cost it."""

import base64
import hashlib
import json
import logging

import httpx
import pytest

from sage.instrumentation.performance import scope
from sage.models.schemas import IngestRequest
from sage.vault_source_document_store import quick_xor_hash
from tests.helpers.vault_source_selection import select_vault_source_binding
from tests.sage.test_vault_source_document_store import _client

STORE_STEPS = {
    "store.stat",
    "store.upload",
    "store.collision_hash",
    "store.exists",
    "store.read_back",
}
HASH_COUNTS = {
    "store.upload_hash.match",
    "store.upload_hash.mismatch",
    "store.upload_hash.absent",
}


def _records(caplog, operation):
    rows = [json.loads(r.message) for r in caplog.records if r.name == "sage.ingestion.performance"]
    return [row for row in rows if row["operation"] == operation]


async def _ingest(service, path, text):
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return await service.ingest(IngestRequest(source=str(path)))


async def test_fresh_ingest_times_each_store_step_once(
    ingestion_service, tmp_vault_dir, monkeypatch, caplog
):
    fake = select_vault_source_binding(monkeypatch, "document_store")
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    await _ingest(ingestion_service, tmp_vault_dir / "in" / "fresh.md", "# Fresh\n\nBody.")

    [row] = _records(caplog, "ingest")
    stages = row["stages"]
    counts = {name: stages[name]["count"] for name in STORE_STEPS & stages.keys()}
    assert counts == {"store.stat": 1, "store.upload": 1, "store.exists": 1, "store.read_back": 1}
    assert stages["retain.lookup"]["count"] == 1
    assert "other" not in stages
    order = ["retain.lookup", "store.stat", "store.upload", "store.exists", "store.read_back"]
    for before, after in zip(order, order[1:], strict=False):
        assert stages[before]["last_end_ns"] <= stages[after]["first_start_ns"]
    assert (fake.source_uploads, fake.source_reads, fake.source_hashes) == (1, 1, 0)


@pytest.mark.parametrize("claimed", [False, True])
async def test_only_an_unclaimed_file_under_the_name_is_hashed(
    ingestion_service, tmp_vault_dir, monkeypatch, caplog, claimed
):
    """A name held by the record of a document of different bytes is passed over unread."""
    fake = select_vault_source_binding(monkeypatch, "document_store")
    if claimed:
        await _ingest(ingestion_service, tmp_vault_dir / "one" / "same.md", "# One\n\nFirst.")
    else:
        fake.sources["imports/same.md"] = b"# One\n\nFirst."
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    caplog.clear()
    result = await _ingest(ingestion_service, tmp_vault_dir / "two" / "same.md", "# Two\n\nX.")

    assert result.document.source_path != "imports/same.md"
    [row] = _records(caplog, "ingest")
    hashed = row["stages"].get("store.collision_hash", {"count": 0})["count"]
    assert hashed == fake.source_hashes == (0 if claimed else 1)
    assert row["stages"]["store.stat"]["count"] == (1 if claimed else 2)
    assert row["stages"]["store.upload"]["count"] == 1


async def test_filesystem_ingest_reports_no_store_steps(
    ingestion_service, tmp_vault_dir, monkeypatch, caplog
):
    select_vault_source_binding(monkeypatch, "filesystem")
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    await _ingest(ingestion_service, tmp_vault_dir / "in" / "local.md", "# Local\n\nBody.")

    [row] = _records(caplog, "ingest")
    assert row["stages"]["retain.lookup"]["count"] == 1
    assert not STORE_STEPS & row["stages"].keys()


def _published_algorithm(data: bytes) -> str:
    """The store's documented definition, one byte at a time."""
    bits = [0] * 160
    for index, byte in enumerate(data):
        for bit in range(8):
            bits[(index * 11 + bit) % 160] ^= byte >> bit & 1
    digest = bytearray(sum(bits[at + bit] << bit for bit in range(8)) for at in range(0, 160, 8))
    for at, byte in enumerate(len(data).to_bytes(8, "little")):
        digest[12 + at] ^= byte
    return base64.b64encode(digest).decode()


@pytest.mark.parametrize(
    ("data", "digest"),
    [
        (b"", "AAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        (b"\x4a", "SgAAAAAAAAAAAAAAAQAAAAAAAAA="),
        (b"\xb5\xb4", "taAFAAAAAAAAAAAAAgAAAAAAAAA="),
    ],
)
def test_quick_xor_hash_known_values(tmp_path, data, digest):
    path = tmp_path / "f"
    path.write_bytes(data)
    assert quick_xor_hash(path) == digest == _published_algorithm(data)


@pytest.mark.parametrize("size", [15, 19, 20, 159, 160, 161, 5000, 65_536, 655_521])
def test_quick_xor_hash_matches_the_published_algorithm(tmp_path, size):
    data = hashlib.shake_256(str(size).encode()).digest(size)
    path = tmp_path / "f"
    path.write_bytes(data)
    assert quick_xor_hash(path) == _published_algorithm(data)


_BODY = b"# Uploaded\n"
_RIGHT = {"file": {"hashes": {"quickXorHash": _published_algorithm(_BODY)}}}


@pytest.mark.parametrize(
    ("name", "reply", "outcome"),
    [
        ("a.md", _RIGHT, "match"),
        ("a.MARKDOWN", _RIGHT, "match"),
        ("a.md", {"file": {"hashes": {"quickXorHash": _published_algorithm(b"x")}}}, "mismatch"),
        ("a.md", {"file": {"hashes": {}}}, "absent"),
        ("a.md", {"file": {}}, "absent"),
        ("a.md", {"file": {"hashes": {"quickXorHash": 7}}}, "absent"),
        ("a.md", [], "absent"),
        ("a.md", None, "absent"),
        ("a.docx", _RIGHT, None),
    ],
)
def test_upload_hash_is_counted_and_changes_nothing(tmp_path, caplog, name, reply, outcome):
    if isinstance(reply, dict):
        reply = {"eTag": '"v"', **reply}

    def handler(request):
        request.read()
        if reply is None:
            return httpx.Response(201, content=b"not json")
        return httpx.Response(201, json=reply)

    source = tmp_path / name
    source.write_bytes(_BODY)
    created = []
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    with scope("v", "", "ingest"):
        stored = _client(handler).upload_source(
            "v", f"imports/{name}", source, new=True, created=created.append
        )

    assert stored is True
    assert created == (['"v"'] if isinstance(reply, dict) else [])
    [row] = _records(caplog, "ingest")
    seen = {key: value for key, value in row["counts"].items() if key in HASH_COUNTS}
    assert seen == ({f"store.upload_hash.{outcome}": 1} if outcome else {})


def test_upload_hash_is_not_computed_without_a_trace(tmp_path, monkeypatch):
    def refuse(path):
        raise AssertionError("hashed with timing off")

    monkeypatch.setattr("sage.vault_source_document_store.quick_xor_hash", refuse)
    source = tmp_path / "a.md"
    source.write_bytes(_BODY)
    client = _client(lambda request: httpx.Response(201, json=_RIGHT))
    assert client.upload_source("v", "imports/a.md", source, new=True) is True


def test_upload_survives_a_source_that_cannot_be_read_again(tmp_path, monkeypatch, caplog):
    def vanish(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr("sage.vault_source_document_store.quick_xor_hash", vanish)
    source = tmp_path / "a.md"
    source.write_bytes(_BODY)
    client = _client(lambda request: httpx.Response(201, json=_RIGHT))
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    with scope("v", "", "ingest"):
        assert client.upload_source("v", "imports/a.md", source, new=True) is True
    [row] = _records(caplog, "ingest")
    assert not HASH_COUNTS & row["counts"].keys()
