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
from PIL import Image

import sage.mcp_server as mcp_server
from sage.mcp_server import _vaults
from sage.models.schemas import IngestRequest, canonicalize_sha256
from sage.services import transfer
from sage.source_adapters.audio_video_adapter import AudioAdapter
from sage.source_adapters.base import SourceReadError, check_zip_package
from sage.source_adapters.docx_adapter import DocxAdapter
from sage.source_adapters.image_adapter import ImageAdapter
from sage.source_adapters.pptx_adapter import PptxAdapter
from sage.source_adapters.structure import FactLimits, check_projection_work, source_facts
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


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("relative", [True, False])
async def test_a_disk_fault_looking_for_the_source_is_not_a_missing_file(
    vault_id, client, tmp_path, monkeypatch, dry_run, relative
):
    """Rival: an existence check that answers "no" to every error."""
    root = Path(_vaults[vault_id].config.vault.storage_root).expanduser()
    path = (root if relative else tmp_path) / "a.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# a")
    _break_stat(monkeypatch, "a.md")
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents",
        json={"source": "a.md" if relative else str(path), "dry_run": dry_run},
    )
    assert response.status_code == 500
    assert "source_file_not_found" not in response.text


async def test_a_disk_fault_looking_for_the_retained_copy_is_not_a_missing_file(
    vault_id, tmp_path, monkeypatch
):
    """Rival: taking the copy for absent, and answering that it is not there."""
    ingestion = _vaults[vault_id].ingestion_service
    (tmp_path / "a.md").write_text("# a")
    document = (await ingestion.ingest(IngestRequest(source=str(tmp_path / "a.md")))).document
    _break_stat(monkeypatch, Path(document.source_path).name)
    with pytest.raises(OSError, match="Input/output error"):
        await ingestion.recompute_pipeline(document.id)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("relative", [True, False])
@pytest.mark.parametrize(
    "name",
    ["absent.md", "a.md/b.md", "loop.md", "n" * 300 + ".md", "a\x00.md"],
    ids=["absent", "under-a-file", "loop", "long", "null"],
)
async def test_a_path_that_names_no_file_is_a_missing_file(
    vault_id, client, tmp_path, name, dry_run, relative
):
    if relative:
        tmp_path = Path(_vaults[vault_id].config.vault.storage_root).expanduser()
        tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "a.md").write_text("# a")
    (tmp_path / "loop.md").symlink_to(tmp_path / "loop.md")
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents",
        json={"source": name if relative else str(tmp_path / name), "dry_run": dry_run},
    )
    assert (response.status_code, response.json()["code"]) == (404, "source_file_not_found")


_PACKAGES = ["a.docx", "a.dotx", "a.pptx", "a.potx", "a.xlsx"]


@pytest.mark.parametrize("name", _PACKAGES)
@pytest.mark.parametrize("nth", range(1, 10))
async def test_a_disk_fault_reading_a_package_directory_is_not_an_unreadable_file(
    vault_id, client, tmp_path, monkeypatch, name, nth
):
    """From whichever read on the disk fails, no answer blames the file.

    The standard library answers a failed read here as "not a zip file".
    """
    _structured(tmp_path / name)
    opened = []

    class Broken(io.FileIO):
        def read(self, size=-1):
            raise OSError(errno.EIO, "Input/output error")

    def opening(file, mode="r", *args, **kwargs):
        if mode != "rb":
            return io.open(file, mode, *args, **kwargs)
        opened.append(file)
        return Broken(file) if len(opened) >= nth else io.open(file, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile, "io", _Io(opening))
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents", json={"source": str(tmp_path / name)}
    )
    assert "source_unreadable" not in response.text
    assert response.status_code == (500 if len(opened) >= nth else 201)
    assert opened or not name.endswith("xlsx")


@pytest.mark.parametrize("name", _PACKAGES)
async def test_a_file_that_is_no_package_is_unreadable(vault_id, client, tmp_path, name):
    (tmp_path / name).write_bytes(b"PK\x03\x04 not a package" * 10)
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents", json={"source": str(tmp_path / name)}
    )
    assert (response.status_code, response.json()["code"]) == (400, "source_unreadable")


@pytest.mark.parametrize("name", ["a.docx", "a.pptx"])
async def test_a_package_of_another_kind_is_refused_by_its_path(vault_id, client, tmp_path, name):
    """The library's message names what it was given to open."""
    _structured(tmp_path / name)
    with zipfile.ZipFile(tmp_path / name) as package:
        parts = {part: package.read(part) for part in package.namelist()}
    types = "[Content_Types].xml"
    parts[types] = parts[types].replace(b".main+xml", b".other+xml")
    with zipfile.ZipFile(tmp_path / name, "w") as package:
        for part, content in parts.items():
            package.writestr(part, content)
    response = await client.post(
        f"/sage_vaults/{vault_id}/documents", json={"source": str(tmp_path / name)}
    )
    assert (response.status_code, response.json()["code"]) == (400, "source_unreadable")
    assert "object at 0x" not in response.text
    assert response.text.count(name) >= 2


@pytest.mark.parametrize("fault", [True, False], ids=["disk", "library"])
def test_a_package_read_blames_the_disk_only_for_an_error_with_a_number(
    tmp_path, monkeypatch, fault
):
    """The standard library raises an ``OSError`` of its own for a short read."""
    _structured(tmp_path / "a.xlsx")

    class Broken(io.FileIO):
        def read(self, size=-1):
            raise (
                OSError(errno.EIO, "Input/output error") if fault else OSError("Unknown I/O error")
            )

    monkeypatch.setattr(zipfile, "io", _Io(lambda file, *args, **kwargs: Broken(file)))
    if fault:
        with pytest.raises(ValueError, match="Input/output error"):
            check_zip_package(tmp_path / "a.xlsx")
    else:
        check_zip_package(tmp_path / "a.xlsx")
    with pytest.raises(ValueError) as failed:
        check_projection_work(tmp_path / "a.xlsx", FactLimits())
    assert isinstance(failed.value, SourceReadError) is not fault


@pytest.mark.parametrize(
    ("name", "read"),
    [
        ("a.docx", "a.docx"),
        ("a.pptx", "a.pptx"),
        ("a.dotx", "shadow.docx"),
        ("a.potx", "shadow.pptx"),
    ],
)
async def test_a_disk_fault_reading_a_whole_package_is_not_an_unreadable_file(
    tmp_path, monkeypatch, name, read
):
    """The source, or the copy of a template made to open it."""
    _structured(tmp_path / name)
    real = Path.read_bytes

    def broken(path):
        if path.name == read:
            raise OSError(errno.EIO, "Input/output error")
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", broken)
    adapter = DocxAdapter() if name.startswith("a.do") else PptxAdapter()
    with pytest.raises((OSError, ValueError), match="Input/output error") as failed:
        await adapter.project(tmp_path / name)
    assert not isinstance(failed.value, SourceReadError)


@pytest.mark.parametrize("number", [errno.EACCES, errno.EPERM, errno.ENOENT, errno.EISDIR])
async def test_a_file_that_cannot_be_opened_is_an_unreadable_file(tmp_path, monkeypatch, number):
    """Such as one removed after the ingest found it."""

    def broken(*args, **kwargs):
        raise OSError(number, os.strerror(number))

    monkeypatch.setattr("sage.source_adapters.image_adapter.Path.read_bytes", broken)
    with pytest.raises(SourceReadError):
        await ImageAdapter().project(tmp_path / "a.png")


@pytest.mark.parametrize("name", ["a.json", "a.csv", "a.xlsx"])
def test_a_disk_fault_checking_the_source_is_not_an_unreadable_file(tmp_path, monkeypatch, name):
    """The check made before a structured source is parsed. Rival: calling the file bad."""
    _structured(tmp_path / name)
    monkeypatch.setattr("sage.source_adapters.structure.Path.open", _broken_disk)
    monkeypatch.setattr(zipfile, "ZipFile", _broken_disk)
    with pytest.raises(Exception) as failed:
        check_projection_work(tmp_path / name, FactLimits())
    assert not isinstance(failed.value, SourceReadError)


@pytest.mark.parametrize("name", ["a.json", "a.csv", "a.xlsx"])
def test_a_disk_fault_inspecting_the_source_is_not_an_unreadable_file(tmp_path, monkeypatch, name):
    _structured(tmp_path / name)
    monkeypatch.setattr("sage.source_adapters.structure.Path.open", _broken_disk)
    monkeypatch.setattr(zipfile, "ZipFile", _broken_disk)
    with pytest.raises(Exception) as failed:
        list(source_facts(tmp_path / name, None, FactLimits()))
    assert not isinstance(failed.value, SourceReadError)


@pytest.mark.parametrize("fault", [True, False], ids=["disk", "file"])
@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("a.png", "sage.source_adapters.image_adapter.Path.read_bytes"),
        ("a.png", "sage.source_adapters.image_adapter.Image.open"),
        ("a.png", "PIL.PngImagePlugin.PngImageFile.load"),
        ("a.wav", "sage.source_adapters.audio_video_adapter.containers.sniff"),
    ],
    ids=["read", "open", "decode", "recording"],
)
async def test_a_disk_fault_reading_media_is_not_an_unreadable_file(
    tmp_path, monkeypatch, name, target, fault
):
    """Pillow reports damage as an ``OSError`` too, so the pair differs only in its number."""
    path = tmp_path / name
    if name == "a.png":
        Image.new("RGB", (8, 8)).save(path)
        adapter = ImageAdapter()
    else:
        path.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        adapter = AudioAdapter()

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "Input/output error") if fault else OSError("damaged")

    monkeypatch.setattr(target, broken)
    with pytest.raises(Exception) as failed:
        await adapter.project(path)
    assert isinstance(failed.value, SourceReadError) is not fault


def _break_stat(monkeypatch, name: str) -> None:
    real = os.stat

    def broken(target, *args, **kwargs):
        if not isinstance(target, int) and os.path.basename(os.fspath(target)) == name:
            raise OSError(errno.EIO, "Input/output error")
        return real(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", broken)


class _Io:
    """The ``io`` module with another ``open``."""

    def __init__(self, opened):
        self.open = opened

    def __getattr__(self, name):
        return getattr(io, name)


def _broken_disk(*args, **kwargs):
    raise OSError(errno.EIO, "Input/output error")


def _structured(path: Path) -> None:
    import docx
    import openpyxl
    import pptx

    if path.suffix == ".xlsx":
        openpyxl.Workbook().save(path)
    elif path.suffix in {".docx", ".dotx"}:
        docx.Document().save(path)
    elif path.suffix in {".pptx", ".potx"}:
        pptx.Presentation().save(path)
    else:
        path.write_text('{"a": 1}' if path.suffix == ".json" else "a,b\n1,2\n")
    if path.suffix in {".dotx", ".potx"}:
        kind = "document" if path.suffix == ".dotx" else "presentation"
        with zipfile.ZipFile(path) as package:
            parts = {name: package.read(name) for name in package.namelist()}
        types = "[Content_Types].xml"
        parts[types] = parts[types].replace(f"{kind}.main+xml".encode(), b"template.main+xml")
        with zipfile.ZipFile(path, "w") as package:
            for name, content in parts.items():
                package.writestr(name, content)


@pytest.mark.parametrize(
    ("error", "unreadable"),
    [
        (OSError(errno.EIO, "Input/output error"), False),
        (OSError("no workbook part"), True),
        (OSError(errno.EINVAL, "Invalid argument"), True),
    ],
    ids=["disk", "package", "position"],
)
def test_a_disk_fault_opening_a_workbook_is_not_a_read_error(
    tmp_path, monkeypatch, error, unreadable
):
    import openpyxl

    from sage.source_adapters.xlsx_cells import cells

    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(openpyxl, "load_workbook", broken)
    with pytest.raises(Exception) as refused:
        next(cells(tmp_path / "a.xlsx"))
    assert isinstance(refused.value, SourceReadError) is unreadable


async def test_null_characters_leave_the_retained_file_alone(vault_id, tmp_path):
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


@pytest.mark.parametrize("bad", ["bogus", 5])
async def test_an_unknown_format_fails_only_its_own_entry(vault_id, tmp_path, bad):
    (tmp_path / "a.md").write_text("# a")
    (tmp_path / "b.md").write_text("# b")
    summary = await _tool(
        "bulk_ingest_document",
        vault_id=vault_id,
        files=[
            {"file_path": str(tmp_path / "a.md")},
            {"file_path": str(tmp_path / "b.md"), "source_type": bad},
        ],
    )
    assert [(e["file_index"], e["code"]) for e in summary["errors"]] == [(1, "invalid_parameter")]
    assert summary["errors"][0]["detail"]["parameter"] == "source_type"
    assert summary["documents_created"]["new"] == 1


async def test_an_upload_dry_run_answers_for_every_other_entry(vault_id, monkeypatch):
    monkeypatch.setattr("sage.mcp_init.caller_local_filesystem_reachable", lambda: False)
    monkeypatch.setattr(
        transfer, "_transfer_coordinates", lambda: ("https://sage.test", 900, 1_000_000)
    )
    answer = await _tool(
        "bulk_ingest_document",
        vault_id=vault_id,
        dry_run=True,
        files=[
            {"file_path": "/caller/a.md"},
            {"file_path": "/caller/b.md", "source_type": "bogus"},
        ],
    )
    first, second = answer["uploads"]
    assert first["dry_run_validated"] and not first.get("dry_run_error")
    assert second["dry_run_error"]["code"] == "invalid_parameter"


SPECIFICATION = Path(__file__).parents[2] / "docs" / "fs" / "sage" / "sage_core_api.openapi.yaml"


def _operations(name):
    """The operation as the YAML and the served document each give it."""
    import yaml

    from sage.app import create_app

    for document in (yaml.safe_load(SPECIFICATION.read_text()), create_app().openapi()):
        [operation] = [
            operation
            for path in document["paths"].values()
            for operation in path.values()
            if isinstance(operation, dict) and operation.get("operationId") == name
        ]
        yield operation


def test_update_metadata_declares_no_conflict_status():
    for operation in _operations("update_metadata"):
        assert "409" not in operation["responses"]


def test_ingest_422_makes_no_claim_about_unreadable_sources():
    for operation in _operations("ingest_document"):
        assert "could not produce" not in operation["responses"]["422"]["description"]
        assert "source_unreadable" in operation["responses"]["400"]["description"]


@pytest.mark.parametrize("name", ["recompute_abstract", "recompute_pipeline"])
async def test_recompute_descriptions_say_startup_resumes(name):
    [tool] = [t for t in await mcp_server.mcp.list_tools() if t.name == name]
    texts = [tool.description] + [operation["description"] for operation in _operations(name)]
    for text in texts:
        text = " ".join(text.split())
        assert "Server start-up resumes a document" in text
        assert not [
            stale for stale in ("never reaches", "re-issue", "After a crash") if stale in text
        ]
