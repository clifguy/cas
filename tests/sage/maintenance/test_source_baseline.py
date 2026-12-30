"""Previously retained Office files and operator acceptance."""

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.sage.test_mcp_profile_invariance import mpi_vault as mpi_vault
from tests.sage.test_retained_copy import alter, stored

pytestmark = pytest.mark.parametrize("vault_source_backend", ["document_store"], indirect=True)


async def setup(vault, root):
    s, m, d, path, raw, write = await stored(vault, root)
    g = s.graph_store
    await g.update_document(d.id, {"retained_package": None}, advance_version=False)
    await g.record_reprojection_skip(d.id, d.adapter_version, "previous refusal")

    async def run(apply=True, accept=False):
        from sage.maintenance.source_baseline import record_baseline

        return await record_baseline(
            graph_store=g,
            ingestion_service=s.ingestion_service,
            apply=apply,
            accept_changed=accept,
            reason="reviewed" if accept else None,
        )

    return s, m, d, raw, write, run


@pytest.mark.parametrize(
    "case",
    [
        "verified",
        "changed, text same",
        "changed, text not comparable",
        "changed, text differs",
        "unreadable",
    ],
)
async def test_a_preview_writes_nothing_and_lists_each_class(mpi_vault, tmp_path, capsys, case):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    if case.startswith("changed"):
        write(alter(raw))
    if case.endswith("not comparable"):
        await s.graph_store.update_document(d.id, {"adapter_version": "old"})
    if case.endswith("differs"):
        from tests.sage.test_mcp_profile_invariance import _write_office_file

        write(_write_office_file(tmp_path, "changed.docx", "Different text here").read_bytes())
    if case == "unreadable":
        write(b"invalid")
    await run(False, True)
    out = capsys.readouterr().out
    assert case in out and d.id in out
    assert not await s.graph_store.retained_package(d.id)
    assert d.id in await s.graph_store.reprojection_skips()


@pytest.mark.parametrize("legacy", [False, True])
async def test_a_verified_copy_needs_no_acceptance(mpi_vault, tmp_path, legacy):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    if legacy:
        await s.graph_store.update_document(
            d.id, {"stored_content_hash": None, "source_content_hash": d.stored_content_hash}
        )
    assert await run() == 0
    entry = await s.graph_store.retained_package(d.id)
    assert entry["stored_hash"] == d.stored_content_hash and "accepted" not in entry
    assert d.id not in await s.graph_store.reprojection_skips()


async def test_a_changed_copy_needs_acceptance(mpi_vault, tmp_path):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    write(alter(raw))
    await run()
    assert not await s.graph_store.retained_package(d.id)
    assert d.id in await s.graph_store.reprojection_skips()


async def test_a_copy_whose_text_differs_is_never_accepted(mpi_vault, tmp_path):
    from tests.sage.test_mcp_profile_invariance import _write_office_file

    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    write(
        _write_office_file(tmp_path, "different.docx", "Different words in the body").read_bytes()
    )
    assert await run(True, True) == 1
    assert not await s.graph_store.retained_package(d.id)
    assert d.id in await s.graph_store.reprojection_skips()


async def test_the_audit_is_clean_afterwards_and_a_later_change_is_reported(
    mpi_vault, tmp_path, monkeypatch
):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    config = {"heading_style_map": {"Office Heading": 2}}
    await s.graph_store.update_document(d.id, {"adapter_config": config})
    service = s.ingestion_service
    merge = service._merge_adapter_config
    seen = []

    def capture(kind, value):
        seen.append(value)
        return merge(kind, value)

    monkeypatch.setattr(service, "_merge_adapter_config", capture)
    changed = alter(raw)
    write(changed)
    assert await run(True, True) == 0 and config in seen
    entry = await s.graph_store.retained_package(d.id)
    assert entry["accepted"]["observed_hash"] == "sha256:" + hashlib.sha256(changed).hexdigest()
    assert entry["accepted"]["reason"] == "reviewed" and entry["accepted"]["at"]
    assert not (await m.verify_vault_source_files(True)).entries
    write(alter(raw, "customXml/data.xml"))
    assert (await m.verify_vault_source_files(True)).summary["hash_mismatch"] == 1


async def test_migration_resumes_after_acceptance(mpi_vault, tmp_path):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    await s.graph_store.update_document(d.id, {"adapter_version": "0.1.0"})
    write(alter(raw, "customXml/data.xml"))
    await run(False, True)
    assert d.id in await s.graph_store.reprojection_skips()
    assert await run(True, True) == 0
    assert d.id not in await s.graph_store.reprojection_skips()
    await s.ingestion_service.store_text_before_first_heading()
    assert (await s.graph_store.get_document(d.id)).adapter_version == d.adapter_version


async def test_a_second_run_reads_no_file_it_settled(mpi_vault, tmp_path, monkeypatch):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    assert await run() == 0
    monkeypatch.setattr(
        type(m._vault_source_store()), "read_source", lambda *a: pytest.fail("read twice")
    )
    assert await run() == 0


async def test_one_unreadable_file_does_not_end_the_run(mpi_vault, tmp_path, monkeypatch, capsys):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    bad = d.model_copy(update={"id": "0000", "source_path": "missing.docx"})
    monkeypatch.setattr(s.graph_store, "list_all_documents", AsyncMock(return_value=[d, bad]))
    assert await run() == 1
    out = capsys.readouterr().out
    assert out.index("0000") < out.index(d.id)
    assert await s.graph_store.retained_package(d.id)


@pytest.mark.parametrize("prefix", [False, True])
@pytest.mark.parametrize("matches", [False, True])
async def test_zip_boundary_has_a_specific_cause(mpi_vault, tmp_path, capsys, prefix, matches):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    data = b"x" + raw if prefix else raw + b"x"
    write(data)
    if matches:
        await s.graph_store.update_document(
            d.id, {"stored_content_hash": "sha256:" + hashlib.sha256(data).hexdigest()}
        )
    assert await run(True, True) == int(not matches)
    out = capsys.readouterr().out
    assert ("before first ZIP" if prefix else "after ZIP") in out and "unreadable" not in out
    assert not await s.graph_store.retained_package(d.id)


async def test_the_comparison_gives_three_answers(mpi_vault, tmp_path, monkeypatch):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    service = s.ingestion_service
    row = SimpleNamespace(content="a", heading_path=["title"], keyword_content="b")
    monkeypatch.setattr(service, "_chunk_projection", lambda i, p: p.rows)
    get = AsyncMock(return_value=[row])
    monkeypatch.setattr(service._content_store, "get_all_chunks", get)

    async def compare(document_id, rows):
        return await service.compare_passages(document_id, SimpleNamespace(rows=rows))

    assert await compare(d.id, [row]) == "same"
    for name in vars(row):
        assert await compare(d.id, [SimpleNamespace(**{**vars(row), name: "other"})]) == "different"
    get.return_value = []
    assert await compare(d.id, [row]) == "none stored"
    assert await compare(d.id, []) == "same"


@pytest.mark.parametrize("check", ["source_is_symlink", "source_is_out_of_root"])
async def test_an_unsafe_path_is_never_read(mpi_vault, tmp_path, monkeypatch, capsys, check):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    store = type(m._vault_source_store())
    monkeypatch.setattr(store, check, lambda *args: True)
    monkeypatch.setattr(store, "read_source", lambda *args: pytest.fail("read"))
    assert await run() == 1
    assert "unsafe" in capsys.readouterr().out
    assert not await s.graph_store.retained_package(d.id)


async def test_an_unavailable_store_stops_the_run(mpi_vault, tmp_path, monkeypatch, capsys):
    from sage.api.errors import VaultSourceStoreUnavailableError
    from sage.maintenance import source_baseline

    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    other = d.model_copy(update={"id": "zzzz"})
    monkeypatch.setattr(s.graph_store, "list_all_documents", AsyncMock(return_value=[d, other]))
    seen = []

    async def unavailable(doc, *args):
        seen.append(doc.id)
        raise VaultSourceStoreUnavailableError.__new__(VaultSourceStoreUnavailableError)

    monkeypatch.setattr(source_baseline, "_baseline", unavailable)
    assert await run() == 1
    assert seen == [d.id] and "stopping" in capsys.readouterr().out


async def test_a_local_store_is_refused(mpi_vault, tmp_path, monkeypatch, capsys):
    s, m, d, raw, write, run = await setup(mpi_vault, tmp_path)
    monkeypatch.setattr(type(m._vault_source_store()), "has_local_tree", True)
    assert await run() == 2
    assert "remote document store" in capsys.readouterr().out
    assert not await s.graph_store.retained_package(d.id)
