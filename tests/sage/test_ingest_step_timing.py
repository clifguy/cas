"""An ingest reports what each step against the vault-source store cost it."""

import base64
import contextlib
import hashlib
import io
import json
import logging

import httpx
import pytest

from sage.api.errors import VaultSourceStoreUnavailableError
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.source_adapters.structured_data_adapter import StructuredDataAdapter
from sage.vault_source_document_store import source_digests
from tests.helpers.store_refusal import store_refusal
from tests.helpers.vault_source_selection import select_vault_source_binding
from tests.sage.test_vault_source_document_store import _client

STORE_STEPS = {
    "store.stat",
    "store.upload",
    "store.collision_hash",
    "store.confirm",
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
    assert counts == {"store.stat": 1, "store.upload": 1}
    assert stages["retain.lookup"]["count"] == 1
    assert "other" not in stages
    order = ["retain.lookup", "store.stat", "store.upload", "projection.execute"]
    for before, after in zip(order, order[1:], strict=False):
        assert stages[before]["last_end_ns"] <= stages[after]["first_start_ns"]
    assert row["counts"]["store.upload_hash.match"] == 1
    assert (fake.source_uploads, fake.source_reads, fake.source_hashes) == (1, 0, 0)


@pytest.mark.parametrize(
    ("reports", "damaged", "refused", "outcome"),
    [
        (True, True, False, "mismatch"),
        (False, False, False, "absent"),
        (False, True, False, "absent"),
        (False, False, True, "absent"),
    ],
)
async def test_what_the_upload_reply_said_is_counted_even_when_the_ingest_fails(
    ingestion_service, tmp_vault_dir, monkeypatch, caplog, reports, damaged, refused, outcome
):
    fake = select_vault_source_binding(monkeypatch, "document_store")
    fake.reports_upload_hash = reports
    if damaged:
        fake.alter_upload = lambda data: data[:-1]
    if refused:
        fake.refuse_hash = store_refusal(503, retryable=True, operation="hash source")
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    source = tmp_vault_dir / "in" / "a.md"
    source.parent.mkdir(exist_ok=True)
    source.write_text("# A\n\nBody.\n")
    fails = pytest.raises(VaultSourceStoreUnavailableError)
    with fails if damaged or refused else contextlib.nullcontext():
        await ingestion_service.ingest(IngestRequest(source=str(source)))

    [row] = _records(caplog, "ingest")
    assert {k: v for k, v in row["counts"].items() if k in HASH_COUNTS} == {
        f"store.upload_hash.{outcome}": 1
    }
    assert ("store.confirm" in row["stages"]) is (not reports)
    assert "store.collision_hash" not in row["stages"]


async def test_a_format_the_store_may_rewrite_is_timed_through_its_read_back(
    ingestion_service, tmp_vault_dir, monkeypatch, caplog
):
    fake = select_vault_source_binding(monkeypatch, "document_store")
    ingestion_service._adapters[SourceType.STRUCTURED_DATA] = StructuredDataAdapter()
    caplog.set_level(logging.INFO, logger="sage.ingestion.performance")
    source = tmp_vault_dir / "in" / "data.csv"
    source.parent.mkdir(exist_ok=True)
    source.write_text("a,b\n1,2\n")
    await ingestion_service.ingest(IngestRequest(source=str(source)))

    [row] = _records(caplog, "ingest")
    counts = {name: row["stages"][name]["count"] for name in STORE_STEPS & row["stages"].keys()}
    assert counts == {"store.stat": 1, "store.upload": 1, "store.exists": 1, "store.read_back": 1}
    assert not HASH_COUNTS & row["counts"].keys()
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
def test_quick_xor_known_values(data, digest):
    assert source_digests(io.BytesIO(data)).quick_xor == digest == _published_algorithm(data)


@pytest.mark.parametrize("size", [15, 19, 20, 159, 160, 161, 5000, 65_440, 65_441, 200_000])
def test_one_pass_yields_both_published_digests(size):
    data = hashlib.shake_256(str(size).encode()).digest(size)
    digests = source_digests(io.BytesIO(data))
    assert digests.quick_xor == _published_algorithm(data)
    assert digests.sha256 == "sha256:" + hashlib.sha256(data).hexdigest()


_BODY = b"# Uploaded\n"
_HASH = _published_algorithm(_BODY)


@pytest.mark.parametrize(
    ("reply", "seen"),
    [
        ({"file": {"hashes": {"quickXorHash": _HASH}}}, _HASH),
        ({"file": {"hashes": {}}}, None),
        ({"file": {}}, None),
        ({"file": {"hashes": {"quickXorHash": 7}}}, None),
        ([], None),
        (None, None),
    ],
)
def test_an_upload_reports_the_hash_its_reply_carries(tmp_path, reply, seen):
    if isinstance(reply, dict):
        reply = {"eTag": '"v"', **reply}

    def handler(request):
        request.read()
        if reply is None:
            return httpx.Response(201, content=b"not json")
        return httpx.Response(201, json=reply)

    source = tmp_path / "a.md"
    source.write_bytes(_BODY)
    calls = []
    assert _client(handler).upload_source(
        "v",
        "imports/a.md",
        source,
        new=True,
        created=lambda version: calls.append(("created", version)),
        reported=lambda value: calls.append(("reported", value)),
    )
    # The creation is recorded first, so a copy found wrong can still be removed.
    made = [("created", '"v"')] if isinstance(reply, dict) else []
    assert calls == [*made, ("reported", seen)]
