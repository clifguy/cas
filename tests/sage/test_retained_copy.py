"""Office retention through a rewriting store and a local store."""

import io
import json
import zipfile

import pytest

from sage.mcp_server import ingest_document
from sage.models.enums import PipelineStatus
from sage.services import ingestion
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.test_maintenance_service import _maintenance_for
from tests.sage.test_mcp_profile_invariance import _parse, _write_office_file
from tests.sage.test_mcp_profile_invariance import mpi_vault as mpi_vault

remote = pytest.mark.parametrize("vault_source_backend", ["document_store"], indirect=True)
xml = "customXml/"
author = b'<book xmlns="urn:author">A</book>'
namespaces = [
    "http://schemas.microsoft.com/office/2006/metadata/contentType",
    "http://schemas.microsoft.com/office/2006/metadata/properties",
    "http://schemas.microsoft.com/sharepoint/v3/contenttype/forms",
]


def package(parts):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in parts:
            archive.writestr(name, data)
    return output.getvalue()


def alter(data, name="customXml/itemProps987.xml", value=b"<changed/>"):
    with zipfile.ZipFile(io.BytesIO(data)) as original:
        return package(
            [(n, original.read(n)) for n in original.namelist() if n != name] + [(name, value)]
        )


@pytest.mark.parametrize(
    "name,value,match",
    [
        ("[trash]/file.dat", b"x", True),
        (xml + "itemProps8.xml", b"x", True),
        (xml + "_rels/item8.xml.rels", b"x", True),
        *((xml + "item4.xml", f'<root xmlns="{ns}"/>', True) for ns in namespaces),
        (xml + "item7.xml", author, False),
        (xml + "item4.xml", b"<broken", False),
        (xml + "data.xml", b"x", False),
        ("docProps/custom.xml", b"x", False),
        ("word/document.xml", b"x", False),
    ],
)
def test_fingerprint_ignores_only_what_the_store_maintains(tmp_path, name, value, match):
    from sage.services.retained_copy import package_fingerprint

    p = tmp_path / "a.zip"
    p.write_bytes(package([(xml + "item1.xml", author)]))
    before = package_fingerprint(p)
    assert before
    p.write_bytes(package([(xml + "item2.xml", author), (name, value)]))
    after = package_fingerprint(p)
    assert after and (before == after) == match


def test_fingerprint_refuses_what_it_cannot_read(tmp_path, monkeypatch):
    from sage.services.retained_copy import package_fingerprint
    from sage.source_adapters import base

    p = tmp_path / "a.zip"
    p.write_bytes(b"invalid")
    assert package_fingerprint(p) is None
    with pytest.warns(UserWarning):
        p.write_bytes(package([("a", "x"), ("a", "y")]))
    assert package_fingerprint(p) is None
    p.write_bytes(package([("a", "x")]))
    monkeypatch.setattr(base, "_MAX_PACKAGE_MEMBERS", 0)
    assert package_fingerprint(p) is None


async def stored(vault, root, kind="docx"):
    services, config, handle = vault
    if kind == "docx":
        path = _write_office_file(root, "sample.docx", "Office")
    elif kind == "xlsx":
        import openpyxl

        path = root / "book.xlsx"
        book = openpyxl.Workbook()
        book.active["A1"] = "Original cells"
        book.active["A2"] = "Second row of authored content"
        book.save(path)
        # The spreadsheet reader validates every XML part. Use a well-formed stamp.
        if handle.fake_client is not None:
            handle.fake_client._store_form = lambda name, data: alter(
                data, "customXml/itemProps8.xml", b"<stamp/>"
            )
    else:
        from pptx import Presentation

        path = root / "show.pptx"
        show = Presentation()
        slide = show.slides.add_slide(show.slide_layouts[1])
        slide.shapes.title.text = "Original slide"
        slide.placeholders[1].text = "Read these words in the body of the slide."
        show.save(path)
    result = _parse(await ingest_document("test_vault", str(path), kind))
    assert "error" not in result, result
    doc = await await_pipeline_idle(
        services.graph_store, result["id"], service=services.ingestion_service
    )
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    maint = _maintenance_for(services.graph_store, config, content_store=services.content_store)
    raw = handle.retained_bytes(config.vault.storage_root, doc.source_path)

    def write(data):
        handle.write_retained_bytes(config.vault.storage_root, doc.source_path, data)

    return services, maint, doc, path, raw, write


@remote
@pytest.mark.parametrize("kind", ["docx", "xlsx", "pptx"])
async def test_a_rewritten_file_is_healthy_and_counted(mpi_vault, tmp_path, kind):
    services, m, doc, path, raw, write = await stored(mpi_vault, tmp_path, kind)
    assert raw != path.read_bytes()
    write(alter(raw))
    audit = await m.verify_vault_source_files(True)
    assert (
        not audit.entries and audit.summary["healthy"] == audit.summary["rewritten_by_store"] == 1
    )
    assert (await m.verify_vault_source_files()).summary["rewritten_by_store"] == 0
    assert await services.graph_store.retained_package(doc.id)


async def settle(s, doc):
    result = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    assert result.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert (
        result.processing_coverage.inspection.identity.configuration["inspected_source_hash"]
        == doc.stored_content_hash
    )
    return result


@remote
async def test_a_rewritten_file_can_be_recomputed(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    write(alter(raw))
    await s.ingestion_service.recompute_pipeline(doc.id)
    await settle(s, doc)


@remote
async def test_a_rewritten_file_can_be_recovered(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path, "xlsx")
    write(alter(raw))
    evidence = await s.ingestion_service._inspect_retained_source(doc)
    assert (
        json.loads(evidence.identity.configuration_json)["inspected_source_hash"]
        == doc.stored_content_hash
    )


@remote
async def test_a_rewritten_file_can_be_migrated(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    await s.graph_store.update_document(doc.id, {"adapter_version": "0.1.0"})
    write(alter(raw))
    _, errors = await s.ingestion_service.store_text_before_first_heading()
    assert not errors
    assert (await s.graph_store.get_document(doc.id)).adapter_version == doc.adapter_version


@remote
@pytest.mark.parametrize("kind", ["docx", "pptx"])
async def test_startup_recovery_finishes_a_rewritten_file(mpi_vault, tmp_path, kind):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path, kind)
    write(alter(raw))
    await s.content_store.remove_document(doc.id)
    await s.graph_store.update_document(
        doc.id,
        {
            "pipeline_status": PipelineStatus.PROJECTION_COMPLETE.value,
            "indexed_at": None,
            "semantic_abstract": None,
        },
    )
    assert await s.ingestion_service.recover_incomplete_documents() == 1
    await settle(s, doc)


@remote
async def test_a_forced_ingest_that_reuses_a_rewritten_copy_leaves_it_recomputable(
    mpi_vault, tmp_path
):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    write(alter(raw))
    result = _parse(await ingest_document("test_vault", str(path), "docx", force=True))
    assert result.get("id") == doc.id, result
    await settle(s, doc)
    await s.ingestion_service.recompute_pipeline(doc.id)
    await settle(s, doc)


@remote
@pytest.mark.parametrize("same", [True, False])
async def test_the_original_can_be_restored_over_an_accepted_copy(
    mpi_vault, tmp_path, monkeypatch, same
):
    from sage.services.retained_copy import package_fingerprint

    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    old = await s.graph_store.retained_package(doc.id)
    modified = alter(raw, "customXml/data.xml") if same else alter(raw)
    write(modified)
    if same:
        changed = tmp_path / "changed.zip"
        changed.write_bytes(modified)
        await s.graph_store.record_retained_package(
            doc.id, {**old, "fingerprint": package_fingerprint(changed)}
        )
        monkeypatch.setattr(mpi_vault[2].fake_client, "_store_form", lambda *args: raw)
    assert not (await m.verify_vault_source_files(True)).entries
    report = await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
    assert report.status == "restored"
    fresh = await s.graph_store.retained_package(doc.id)
    assert fresh["fingerprint"] == old["fingerprint"]
    assert fresh["stored_hash"] == report.stored_content_hash
    write(alter(raw, "customXml/data.xml"))
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1


@remote
async def test_a_change_to_an_authors_part_is_still_reported_and_refused(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path, "xlsx")
    write(alter(raw, "customXml/data.xml"))
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1
    with pytest.raises(ingestion.ProcessingAllowanceUnavailableError) as caught:
        await s.ingestion_service.recompute_pipeline(doc.id)
    assert caught.value.detail["reason"] == "source_changed"
    with pytest.raises(ingestion.AbstractionAllowanceExhausted, match="identity changed"):
        await s.ingestion_service._inspect_retained_source(doc)
    result = await s.ingestion_service._reproject_retained_source(doc, m._vault_source_store())
    assert "source differs" in result.reason


@remote
async def test_the_recorded_hashes_do_not_move(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path, "xlsx")
    await m.verify_vault_source_files(True)
    await s.ingestion_service._inspect_retained_source(doc)
    await s.ingestion_service._reproject_retained_source(doc, m._vault_source_store())
    await s.ingestion_service.recompute_pipeline(doc.id)
    current = await settle(s, doc)
    assert (current.source_content_hash, current.stored_content_hash) == (
        doc.source_content_hash,
        doc.stored_content_hash,
    )


@remote
@pytest.mark.parametrize("force", [False, True])
async def test_an_entry_for_an_earlier_copy_does_not_count(mpi_vault, tmp_path, force):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    old = await s.graph_store.retained_package(doc.id)
    if force:
        del mpi_vault[2].fake_client.sources[doc.source_path]
        result = _parse(
            await ingest_document(
                "test_vault",
                str(path),
                "docx",
                config={"heading_style_map": {"Office Heading": 2}},
                force=True,
            )
        )
        assert result.get("id") == doc.id, result
        report = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
        assert report.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    else:
        write(alter(raw, "customXml/data.xml"))
        report = await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
    assert report.stored_content_hash != old["stored_hash"]
    assert not await s.graph_store.record_retained_package(doc.id, old)
    assert (await s.graph_store.retained_package(doc.id))[
        "stored_hash"
    ] == report.stored_content_hash
    from sage.services.retained_copy import holds_retained_copy

    current = await s.graph_store.get_document(doc.id)
    assert not holds_retained_copy(
        current, doc.stored_content_hash, old, lambda: old["fingerprint"]
    )


@pytest.mark.parametrize("vault_source_backend", ["filesystem"], indirect=True)
async def test_a_store_with_a_local_tree_records_nothing(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    write(alter(raw))
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1
    assert await s.graph_store.retained_package(doc.id) is None


@remote
async def test_a_file_stored_unchanged_still_gets_an_entry(mpi_vault, tmp_path, monkeypatch):
    monkeypatch.setattr(mpi_vault[2].fake_client, "_store_form", lambda name, data: data)
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    assert doc.source_content_hash == doc.stored_content_hash
    assert await s.graph_store.retained_package(doc.id)


@remote
async def test_a_document_without_an_entry_is_judged_by_its_hash_alone(
    mpi_vault, tmp_path, monkeypatch
):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)

    async def absent(document_id):
        return None

    monkeypatch.setattr(s.graph_store, "retained_package", absent, raising=False)
    write(alter(raw))
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1


@remote
async def test_a_failed_fingerprint_does_not_fail_the_ingest(
    mpi_vault, tmp_path, monkeypatch, caplog
):
    from sage.services import retained_copy

    def error(*args):
        raise OSError("package unavailable")

    monkeypatch.setattr(retained_copy, "package_fingerprint", error)
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    assert await s.graph_store.retained_package(doc.id) is None
    assert "fingerprint" in caplog.text.lower()
    write(alter(raw))
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1


def _commented_zip(comment=b"archive", member=b"note", repack=False):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.comment = comment
        names = ["word/document.xml", "[trash]/file.dat"]
        for name in reversed(names) if repack else names:
            info = zipfile.ZipInfo(name, (2022 if repack else 2021, 1, 1, 0, 0, 0))
            info.comment = member if name.startswith("[trash]") else b"body"
            archive.writestr(info, b"value", compress_type=zipfile.ZIP_DEFLATED if repack else 0)
    return output.getvalue()


@pytest.mark.parametrize("prefix,suffix", [(b"before", b""), (b"", b"after")])
def test_zip_boundaries(tmp_path, prefix, suffix):
    from sage.services.retained_copy import package_fingerprint
    from sage.source_adapters.base import SourceBytes

    path = tmp_path / "test.docx"
    data = prefix + _commented_zip() + suffix
    path.write_bytes(data)
    assert package_fingerprint(path) is None
    assert package_fingerprint(SourceBytes(data, path)) is None


@pytest.mark.parametrize("changes", [{"comment": b"\xff"}, {"member": b"\xfe"}, {"repack": True}])
def test_zip_comments_and_repacking(tmp_path, changes):
    from sage.services.retained_copy import package_fingerprint

    path = tmp_path / "test.docx"
    path.write_bytes(_commented_zip())
    original = package_fingerprint(path)
    path.write_bytes(_commented_zip(**changes))
    changed = package_fingerprint(path)
    assert original and changed
    assert (original == changed) == ("repack" in changes)
