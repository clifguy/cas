"""Every source that cannot be ingested is refused with a code the caller can act on."""

import errno
import hashlib
import io
import json
import os
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import sage.mcp_server as mcp_server
from sage.mcp_server import _vaults
from sage.models.schemas import canonicalize_sha256
from tests.sage.test_batch_ingest_endpoint import batch_app  # noqa: F401


@pytest.fixture
def vault_id(batch_app):  # noqa: F811
    return batch_app[1]


@pytest.fixture
async def client(batch_app):  # noqa: F811
    transport = ASGITransport(app=batch_app[0], raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _tool(name, **arguments):
    return json.loads((await mcp_server.mcp.call_tool(name, arguments))[0].text)


def _docx(document_xml: str | None = None) -> bytes:
    import docx

    made = io.BytesIO()
    docx.Document().save(made)
    if document_xml is None:
        return made.getvalue()
    source, changed = zipfile.ZipFile(made), io.BytesIO()
    with zipfile.ZipFile(changed, "w") as package:
        for name in source.namelist():
            body = document_xml if name == "word/document.xml" else source.read(name)
            package.writestr(name, body)
    return changed.getvalue()


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("relative", [True, False])
async def test_a_directory_is_not_a_readable_file(vault_id, client, tmp_path, dry_run, relative):
    if relative:
        root = Path(_vaults[vault_id].config.vault.storage_root).expanduser()
        (root / "folder.md").mkdir(parents=True)
        source = "folder.md"
    else:
        (tmp_path / "folder.md").mkdir()
        source = str(tmp_path / "folder.md")
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents", json={"source": source, "dry_run": dry_run}
    )
    assert (response.status_code, response.json()["code"]) == (404, "source_file_not_found")
    assert source in response.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_file_the_server_may_not_read(vault_id, client, tmp_path, dry_run):
    source = tmp_path / "private.md"
    source.write_text("# Private")
    source.chmod(0)
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents", json={"source": str(source), "dry_run": dry_run}
    )
    assert (response.status_code, response.json()["code"]) == (404, "source_file_not_found")


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("date.yaml", b"when: 2026-02-31\n"),
        ("number.yaml", b"n: " + b"9" * 5000),
        ("number.toml", b"n = " + b"9" * 5000),
        ("tag.yaml", b"a: !!bool foo\n"),
        ("stamp.yaml", b"a: !!timestamp foo\n"),
        ("base60.yaml", b"n: 1" + b":0" * 180 + b".0\n"),
        ("stamp-map.yaml", b"a: !!timestamp {=: 1}\n"),
        ("renamed.xlsx", _docx()),
        (
            "no-body.docx",
            _docx(
                "<w:document xmlns:w="
                '"http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'
            ),
        ),
        (
            "wrong-root.docx",
            _docx('<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'),
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_a_malformed_source_is_unreadable(vault_id, client, tmp_path, name, content):
    (tmp_path / name).write_bytes(content)
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents", json={"source": str(tmp_path / name)}
    )
    assert (response.status_code, response.json()["code"]) == (400, "source_unreadable")


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("nul.md", b"# A\n\nlark\x00spur\n"),
        ("nul.csv", b"a,b\n1,lark\x00spur\n"),
        ("nul.tsv", b"a\tb\n1\tlark\x00spur\n"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
async def test_a_null_character_does_not_stop_indexing(vault_id, tmp_path, name, content):
    from sage.models.schemas import IngestRequest

    (tmp_path / name).write_bytes(content)
    services = _vaults[vault_id]
    result = await services.ingestion_service.ingest(IngestRequest(source=str(tmp_path / name)))
    doc = await services.graph_store.get_document(result.document.id)
    assert (doc.pipeline_status, doc.pipeline_error) == ("abstraction_complete", None)
    text = " ".join(c.content for c in await services.content_store.get_all_chunks(doc.id))
    assert "larkspur" in text


async def test_a_directory_fails_only_its_batch_entry(vault_id, tmp_path):
    (tmp_path / "a.md").write_text("# a")
    (tmp_path / "folder.md").mkdir()
    summary = await _tool(
        "bulk_ingest_document",
        vault_id=vault_id,
        files=[{"file_path": str(tmp_path / "a.md")}, {"file_path": str(tmp_path / "folder.md")}],
    )
    assert [(e["file_index"], e.get("code")) for e in summary["errors"]] == [
        (1, "source_file_not_found")
    ]
    assert summary["documents_created"]["new"] == 1


@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_disk_fault_reading_the_source_is_not_a_missing_file(
    vault_id, client, tmp_path, monkeypatch, dry_run
):
    def broken(path):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr("sage.vault_source_binding.hash_file", broken)
    (tmp_path / "a.md").write_text("# a")
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents",
        json={"source": str(tmp_path / "a.md"), "dry_run": dry_run},
    )
    assert response.status_code == 500
    assert "source_file_not_found" not in response.text


@pytest.mark.parametrize(
    ("error", "unreadable"),
    [(OSError(errno.EIO, "Input/output error"), False), (OSError("no workbook part"), True)],
    ids=["disk", "package"],
)
def test_a_disk_fault_opening_a_workbook_is_not_a_read_error(
    tmp_path, monkeypatch, error, unreadable
):
    import openpyxl

    from sage.source_adapters.base import SourceReadError
    from sage.source_adapters.xlsx_cells import cells

    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(openpyxl, "load_workbook", broken)
    with pytest.raises(Exception) as refused:
        next(cells(tmp_path / "a.xlsx"))
    assert isinstance(refused.value, SourceReadError) is unreadable


async def test_null_characters_leave_the_retained_file_alone(vault_id, tmp_path):
    from sage.models.schemas import IngestRequest

    content = b"# A\n\nlark\x00spur\n"
    (tmp_path / "nul.md").write_bytes(content)
    services = _vaults[vault_id]
    result = await services.ingestion_service.ingest(IngestRequest(source=str(tmp_path / "nul.md")))
    doc = await services.graph_store.get_document(result.document.id)
    assert doc.pipeline_status == "abstraction_complete"
    root = Path(services.config.vault.storage_root).expanduser()
    assert (root / doc.source_path).read_bytes() == content
    delivered = hashlib.sha256(content).hexdigest()
    assert doc.source_content_hash == f"sha256:{delivered}"
    assert canonicalize_sha256(doc.stored_content_hash) == f"sha256:{delivered}"


@pytest.mark.parametrize("name", ["date.yaml", "folder.md"])
async def test_a_refused_source_creates_no_document(vault_id, client, tmp_path, name):
    if name == "folder.md":
        (tmp_path / name).mkdir()
    else:
        (tmp_path / name).write_bytes(b"when: 2026-02-31\n")
    await client.post(f"/sage_vaults/{vault_id}/documents", json={"source": str(tmp_path / name)})
    assert await _vaults[vault_id].graph_store.list_all_documents() == []
