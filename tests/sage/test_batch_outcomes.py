"""A batch and a scan say what happened to every file."""

import json
import os

import pytest

from sage.mcp_server import _vaults, bulk_ingest_document
from sage.services.batch_ingest import BatchIngestService, FileDescriptor, ParsedMetadataInput
from sage.services.scan import build_extension_map, scan_directory
from tests.sage.test_batch_ingest_endpoint import (
    _client,
    _md_part,
    _parse_sse_events,
    batch_app,  # noqa: F401
)


@pytest.fixture
def vault(batch_app):  # noqa: F811
    return next(iter(_vaults.values()))


@pytest.fixture
def indexing_down(vault, monkeypatch):
    async def down(*args, **kwargs):
        raise RuntimeError("embedding provider down")

    monkeypatch.setattr(vault.ingestion_service, "_stage2_indexing", down)


async def _batch(vault, path, text):
    path.write_text(text)
    return await BatchIngestService().run([FileDescriptor(str(path), "markdown")], vault)


def _version(tmp_path, number):
    path = tmp_path / f"v{number}.md"
    path.write_text(f"# v{number}\n\nbody {number}")
    said = ParsedMetadataInput(title="Report", version=f"v{number}", doc_type="note")
    return FileDescriptor(str(path), "markdown", said)


def _created(summary):
    return summary.to_dict()["documents_created"]


async def test_failed_indexing_is_not_a_generated_abstract(vault, tmp_path, indexing_down):
    summary = await _batch(vault, tmp_path / "a.md", "# a\n\ntext")
    [doc], _ = await vault.graph_store.query_documents(limit=5, default_exclude_failed=False)
    assert doc.pipeline_status == "failed"
    assert (summary.abstracts_generated, summary.error_count) == (0, 0)
    assert summary.abstracts_deferred == 0
    [failure] = summary.to_dict()["pipeline_failures"]
    assert failure == {
        "file_index": 0,
        "filename": "a.md",
        "document_id": doc.id,
        "pipeline_error": doc.pipeline_error,
    }
    assert "embedding provider down" in failure["pipeline_error"]


async def test_file_with_no_text_counts_as_deferred(vault, tmp_path):
    summary = await _batch(vault, tmp_path / "empty.md", "# only a heading\n")
    [doc], _ = await vault.graph_store.query_documents(limit=5)
    assert doc.pipeline_status == "abstraction_skipped"
    assert (summary.abstracts_generated, summary.abstracts_deferred) == (0, 1)


async def test_every_surface_names_the_failed_document(
    batch_app,  # noqa: F811
    vault,
    tmp_path,
    indexing_down,
):
    app, vault_id, _ = batch_app
    async with _client(app) as client:
        response = await client.post(
            f"/sage_vaults/{vault_id}/documents:batch",
            files=[_md_part("rest.md", b"rest text")],
            data={"metadata": json.dumps({"files": [{"source_type": "markdown"}]})},
        )
    rest = _parse_sse_events(response.text)[-1]
    path = tmp_path / "tool.md"
    path.write_text("tool text")
    entry = {"file_path": str(path), "source_type": "markdown"}
    tool = await bulk_ingest_document(vault_id, [entry])

    docs, _ = await vault.graph_store.query_documents(limit=5, default_exclude_failed=False)
    stored = {doc.source_path.rsplit("/", 1)[-1]: doc.id for doc in docs}
    for summary, name in ((rest, "rest.md"), (tool, "tool.md")):
        [failure] = summary["pipeline_failures"]
        assert (failure["filename"], failure["document_id"]) == (name, stored[name])
        assert (summary["errors"], summary["error_count"]) == ([], 0)
        assert (summary["abstracts_generated"], summary["abstracts_deferred"]) == (0, 0)


async def test_a_file_that_succeeds_an_earlier_document_is_a_new_version(vault, tmp_path):
    first = await BatchIngestService().run([_version(tmp_path, 1)], vault)
    assert _created(first) == {"new": 1, "new_version": 0}
    second = await BatchIngestService().run([_version(tmp_path, 2)], vault)
    assert _created(second) == {"new": 0, "new_version": 1}


async def test_a_file_an_earlier_document_succeeds_is_new(vault, tmp_path):
    await BatchIngestService().run([_version(tmp_path, 2)], vault)
    older = await BatchIngestService().run([_version(tmp_path, 1)], vault)
    assert older.edges_created == {"supersedes": 1}
    assert _created(older) == {"new": 1, "new_version": 0}


async def test_a_file_placed_between_two_versions_is_a_new_version(vault, tmp_path):
    files = [_version(tmp_path, 1), _version(tmp_path, 3)]
    await BatchIngestService().run(files, vault)
    between = await BatchIngestService().run([_version(tmp_path, 2)], vault)
    assert (between.edges_created, between.edges_removed) == ({"supersedes": 2}, 1)
    assert _created(between) == {"new": 0, "new_version": 1}


async def test_an_unlinked_version_and_a_file_sent_again_are_not_new_versions(vault, tmp_path):
    files = [_version(tmp_path, 1), _version(tmp_path, 2)]
    unlinked = await BatchIngestService().run(files, vault, infer_edges=False)
    assert _created(unlinked) == {"new": 2, "new_version": 0}
    again = await BatchIngestService().run(files, vault)
    assert again.edges_created == {"supersedes": 1}
    assert [error.code for error in again.errors] == ["duplicate_content"] * 2
    assert _created(again) == {"new": 0, "new_version": 0}


async def test_a_dry_run_counts_nothing_and_lists_no_failure(vault, tmp_path, indexing_down):
    summary = await BatchIngestService().run([_version(tmp_path, 1)], vault, dry_run=True)
    assert _created(summary) == {"new": 0, "new_version": 0}
    assert summary.to_dict()["pipeline_failures"] == []
    assert (summary.abstracts_generated, summary.abstracts_deferred) == (0, 0)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
async def test_scan_names_an_unreadable_file_and_lists_the_rest(vault, tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    for name in ("a.md", "b.md", "c.md"):
        (folder / name).write_text(name)
    (folder / "b.md").chmod(0)
    result = await scan_directory(
        folder,
        vault.config,
        vault.graph_store,
        build_extension_map(vault.ingestion_service.registered_adapters),
    )
    assert [os.path.basename(f.file_path) for f in result.files] == ["a.md", "c.md"]
    assert any("b.md" in warning for warning in result.warnings)
