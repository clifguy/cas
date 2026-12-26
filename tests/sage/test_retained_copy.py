"""Office retention through a rewriting store and a local store."""

import io
import json
import zipfile

import pytest

from sage import mcp_server
from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.stubs import StubAbstractionProvider, StubEmbeddingProvider
from sage.config import VaultConfig
from sage.mcp_server import ingest_document
from sage.models.enums import PipelineStatus, SourceType
from sage.services import ingestion
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.conftest import initialize_services_for_test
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


async def stored(vault, root, kind="docx", status=PipelineStatus.ABSTRACTION_COMPLETE):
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
    assert doc.pipeline_status == status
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
@pytest.mark.parametrize("kind", ["docx", "xlsx"])
async def test_the_recorded_hashes_do_not_move(mpi_vault, tmp_path, kind):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path, kind)
    assert doc.source_content_hash != doc.stored_content_hash
    write(alter(raw))
    assert (await m.verify_vault_source_files(True)).summary["rewritten_by_store"] == 1
    if kind == "xlsx":
        await s.ingestion_service._inspect_retained_source(doc)
        assert isinstance(
            await s.ingestion_service._reproject_retained_source(doc, m._vault_source_store()),
            tuple,
        )
        migrated = await s.graph_store.get_document(doc.id)
    else:
        await s.graph_store.update_document(doc.id, {"adapter_version": "0.1.0"})
        _, errors = await s.ingestion_service.store_text_before_first_heading()
        migrated = await s.graph_store.get_document(doc.id)
        assert not errors and migrated.adapter_version == doc.adapter_version
    assert (migrated.source_content_hash, migrated.stored_content_hash) == (
        doc.source_content_hash,
        doc.stored_content_hash,
    )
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


@remote
@pytest.mark.parametrize("fault", ["compute", "read", "record", "cancel", "force"])
async def test_replacement_retires_old_evidence(mpi_vault, tmp_path, monkeypatch, fault):
    import asyncio

    from sage.services import retained_copy as rc
    from sage.source_adapters.base import SourceBytes

    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    graph = s.graph_store
    modified = alter(raw, "customXml/data.xml")
    write(modified)
    assert await graph.record_retained_package(
        doc.id,
        {
            "stored_hash": doc.stored_content_hash,
            "fingerprint": rc.package_fingerprint(SourceBytes(modified, path)),
        },
    )
    monkeypatch.setattr(mpi_vault[2].fake_client, "_store_form", lambda *args: raw)

    async def fail(*args):
        raise OSError()

    if fault == "record":
        monkeypatch.setattr(graph, "record_retained_package", fail)
    if fault == "read":

        def broken(*args):
            raise OSError()

        monkeypatch.setattr(type(m._vault_source_store()), "read_source", broken)
    if fault in ("compute", "force"):
        monkeypatch.setattr(rc, "compute", lambda *args: None)
    if fault == "force":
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
        assert result.get("id") == doc.id
        await await_pipeline_idle(graph, doc.id, service=s.ingestion_service)
    elif fault == "cancel":

        async def cancel(*args):
            raise asyncio.CancelledError()

        monkeypatch.setattr(rc, "refresh", cancel)
        with pytest.raises(asyncio.CancelledError):
            await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
    else:
        assert (
            await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
        ).status == "restored"
    assert not await graph.retained_package(doc.id)


@remote
@pytest.mark.parametrize("changed", [True, False])
async def test_migration_evidence_outage(mpi_vault, tmp_path, monkeypatch, changed):
    import psycopg

    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    if changed:
        write(alter(raw))
    graph = s.graph_store
    await graph.update_document(doc.id, {"adapter_version": "0.1.0"})

    async def unavailable(*args):
        raise psycopg.OperationalError()

    with monkeypatch.context() as patch:
        patch.setattr(graph, "retained_package", unavailable)
        await s.ingestion_service.store_text_before_first_heading()
        assert doc.id not in await graph.reprojection_skips()
        if not changed:
            assert (await graph.get_document(doc.id)).adapter_version == doc.adapter_version
    await s.ingestion_service.store_text_before_first_heading()
    assert (await graph.get_document(doc.id)).adapter_version == doc.adapter_version


@remote
@pytest.mark.parametrize("damage", [True, False])
async def test_audit_uses_latest_bytes(mpi_vault, tmp_path, monkeypatch, damage):
    import hashlib

    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    write(alter(raw))
    last = alter(raw, "customXml/data.xml" if damage else "customXml/itemProps42.xml")
    monkeypatch.setattr(type(m._vault_source_store()), "read_source", lambda *args: last)
    audit = await m.verify_vault_source_files(True)
    if damage:
        assert (
            audit.entries[0].observed_content_hash == "sha256:" + hashlib.sha256(last).hexdigest()
        )
    else:
        assert audit.summary["rewritten_by_store"] == 1


def test_long_suffix_cause(tmp_path):
    from sage.services.retained_copy import inspect_package

    p = tmp_path / "sample.docx"
    p.write_bytes(_commented_zip() + b"x" * 65536)
    assert "after ZIP" in inspect_package(p)[1]


@remote
async def test_a_copy_that_changed_after_the_write_is_not_recorded(mpi_vault, tmp_path):
    from sage.services import retained_copy as rc

    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    await s.graph_store.update_document(doc.id, {"retained_package": None}, advance_version=False)
    await rc.refresh(s.graph_store, doc, doc.stored_content_hash, lambda: alter(raw))
    assert not await s.graph_store.retained_package(doc.id)
    await rc.refresh(s.graph_store, doc, doc.stored_content_hash, lambda: raw)
    assert await s.graph_store.retained_package(doc.id)


@remote
async def test_restoring_an_intact_copy_records_its_fingerprint(mpi_vault, tmp_path):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    await s.graph_store.update_document(doc.id, {"retained_package": None}, advance_version=False)
    report = await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
    assert report.status == "already_intact"
    entry = await s.graph_store.retained_package(doc.id)
    assert entry["stored_hash"] == doc.stored_content_hash and entry["fingerprint"]


@remote
async def test_audit_judges_again_when_the_entry_changes(mpi_vault, tmp_path, monkeypatch):
    s, m, doc, path, raw, write = await stored(mpi_vault, tmp_path)
    graph = s.graph_store
    write(alter(raw))
    entry = await graph.retained_package(doc.id)
    match = m._matches_package

    def retire(*args):
        found = match(*args)
        monkeypatch.setattr(graph, "retained_package", latest)
        return found

    async def latest(document_id):
        return {**entry, "fingerprint": "sha256:replaced"}

    monkeypatch.setattr(m, "_matches_package", retire)
    audit = await m.verify_vault_source_files(True)
    assert audit.summary["hash_mismatch"] == 1 and audit.summary["rewritten_by_store"] == 0


@pytest.fixture
async def durable_vault(minimal_vault_config_dict, vault_source_backend, graph_store, pg_pool):
    """A vault whose processing allowances are the stored ones, not the stub's."""
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    async with initialize_services_for_test(
        config,
        graph_store=graph_store,
        content_store=PostgresContentStore(pg_pool),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    ) as services:
        mcp_server._vaults["test_vault"] = services
        try:
            yield services, config, vault_source_backend
        finally:
            mcp_server._vaults.pop("test_vault", None)


async def _opened(pg_pool, doc):
    """The decision that opened each allowance: the embedding one, then the abstract one."""
    async with pg_pool.connection() as conn:
        return await (
            await conn.execute(
                "SELECT embedding_accounting#>>'{authorization,decision}', "
                "abstraction_state#>>'{accounting,authorization,decision}' "
                "FROM documents WHERE id = %s",
                (doc.id,),
            )
        ).fetchone()


async def _force(path):
    return _parse(await ingest_document("test_vault", str(path), "docx", force=True))


@remote
@pytest.mark.parametrize("abstracts", [True, False])
async def test_a_missing_copy_delivered_again_is_processed(
    durable_vault, pg_pool, tmp_path, abstracts
):
    """The store gives the new copy other bytes, but the document is the same one."""
    done = PipelineStatus.ABSTRACTION_COMPLETE if abstracts else PipelineStatus.ABSTRACTION_SKIPPED
    durable_vault[1].abstraction.enabled = abstracts
    s, m, doc, path, raw, write = await stored(durable_vault, tmp_path, status=done)
    assert await _opened(pg_pool, doc) == (None, None)
    del durable_vault[2].fake_client.sources[doc.source_path]

    result = await _force(path)

    assert result.get("id") == doc.id, result
    current = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    assert current.pipeline_status == done
    assert current.stored_content_hash != doc.stored_content_hash
    assert current.source_content_hash == doc.source_content_hash
    audit = await m.verify_vault_source_files(True)
    assert not audit.entries
    embedding, abstract = opened = await _opened(pg_pool, doc)
    # Passages are scoped to the delivered bytes, so their allowance still covers them.
    assert embedding is None
    if abstracts:
        assert doc.stored_content_hash in abstract and current.stored_content_hash in abstract
    else:
        assert abstract is None

    await s.ingestion_service.recompute_pipeline(doc.id)
    again = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    assert again.pipeline_status == done
    assert await _opened(pg_pool, doc) == opened, "the same copy opened another allowance"


@remote
@pytest.mark.parametrize("operation", ["recompute", "force"])
async def test_a_restored_document_can_be_processed(durable_vault, pg_pool, tmp_path, operation):
    s, m, doc, path, raw, write = await stored(durable_vault, tmp_path)
    write(alter(raw, "customXml/data.xml"))
    report = await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
    assert report.status == "restored"
    assert report.stored_content_hash != doc.stored_content_hash
    restored = await s.graph_store.get_document(doc.id)

    if operation == "recompute":
        await s.ingestion_service.recompute_pipeline(doc.id)
    else:
        result = await _force(path)
        assert result.get("id") == doc.id, result

    await settle(s, restored)
    embedding, abstract = await _opened(pg_pool, doc)
    assert embedding is None
    assert doc.stored_content_hash in abstract and restored.stored_content_hash in abstract
    assert not (await m.verify_vault_source_files(True)).entries


@remote
@pytest.mark.parametrize("change,allowance", [("adapter", "embedding"), ("limits", "abstract")])
async def test_a_missing_copy_does_not_excuse_another_change(
    durable_vault, pg_pool, tmp_path, monkeypatch, change, allowance
):
    s, m, doc, path, raw, write = await stored(durable_vault, tmp_path)
    del durable_vault[2].fake_client.sources[doc.source_path]
    if change == "adapter":
        adapter = type(s.ingestion_service.registered_adapters[SourceType.DOCX])
        monkeypatch.setattr(adapter, "VERSION", "99.0.0")
    else:
        durable_vault[1].abstraction.max_generation_calls = 2

    result = await _force(path)

    assert result["error"] == "processing_allowance_unavailable", result
    assert (result["detail"]["allowance"], result["detail"]["reason"]) == (allowance, "changed")
    assert await _opened(pg_pool, doc) == (None, None)


@remote
async def test_a_copy_changed_by_something_else_opens_no_allowance(
    durable_vault, pg_pool, tmp_path
):
    s, m, doc, path, raw, write = await stored(durable_vault, tmp_path)
    write(alter(raw, "customXml/data.xml"))

    result = await _force(path)

    assert result["error"] == "processing_allowance_unavailable", result
    assert result["detail"]["reason"] == "changed"
    assert await _opened(pg_pool, doc) == (None, None)
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1


async def _restore(m, doc, path, raw, write):
    """Put the source back over a copy something else changed."""
    write(alter(raw, "customXml/data.xml"))
    report = await m._write_back(doc, path, doc.source_content_hash, provenance_verified=True)
    assert report.status == "restored"


@remote
@pytest.mark.parametrize("abstract_between", [False, True])
async def test_a_failed_write_leaves_the_document_processable(
    durable_vault, pg_pool, tmp_path, monkeypatch, abstract_between
):
    """The allowance opens before the write, so a retry must not need another reason."""
    s, m, doc, path, raw, write = await stored(durable_vault, tmp_path)
    await _restore(m, doc, path, raw, write)
    restored = await s.graph_store.get_document(doc.id)
    update = s.graph_store.update_document

    async def failing(document_id, fields, **kwargs):
        if fields.get("pipeline_status") == PipelineStatus.PROJECTION_COMPLETE.value:
            raise OSError("write failed")
        return await update(document_id, fields, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(s.graph_store, "update_document", failing)
        with pytest.raises(OSError, match="write failed"):
            await s.ingestion_service.recompute_pipeline(doc.id)
    _, opened = await _opened(pg_pool, doc)
    assert restored.stored_content_hash in opened

    if abstract_between:
        # Generates from the stored evidence, so it takes the allowance for the earlier copy.
        await s.ingestion_service.reabstract(doc.id)
        await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    await s.ingestion_service.recompute_pipeline(doc.id)

    current = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    assert current.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE, current.pipeline_error
    assert ((await _opened(pg_pool, doc))[1] != opened) is abstract_between


@remote
async def test_a_reason_given_before_does_not_hide_a_restored_document(
    durable_vault, pg_pool, tmp_path
):
    """A repeated reason opens nothing, so the rewritten copy is met during admission."""
    s, m, doc, path, raw, write = await stored(durable_vault, tmp_path)
    recompute = s.ingestion_service.recompute_pipeline
    await recompute(doc.id, reprocessing_decision="read again")
    doc = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    await _restore(m, doc, path, raw, write)
    restored = await s.graph_store.update_document(
        doc.id, {"pipeline_status": PipelineStatus.FAILED.value}
    )

    await recompute(doc.id, reprocessing_decision="read again", only_if_changed=True)

    current = await await_pipeline_idle(s.graph_store, doc.id, service=s.ingestion_service)
    assert current.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE, current.pipeline_error
    embedding, abstract = await _opened(pg_pool, doc)
    assert embedding == "read again"
    assert restored.stored_content_hash in abstract
