"""Batch version links follow the documents that were stored, not what the call described."""

import asyncio
import dataclasses
import json

import pytest

from sage.mcp_server import _vaults
from sage.models.schemas import BulkLifecycleRequest, BulkMetadataRequest, LinkRequest
from sage.services.batch_ingest import BatchIngestService, FileDescriptor, ParsedMetadataInput
from sage.services.graph_ops import GraphOpsService
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.storage.locks import DocumentLockManager
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from tests.sage.test_batch_ingest_endpoint import (
    _client,
    _md_part,
    _parse_sse_events,
    batch_app,  # noqa: F401
)


@pytest.fixture
def minimal_vault_config_dict(minimal_vault_config_dict):
    """The shared vault config plus a filename rule reading ``Title_vN`` and a checklist type."""
    minimal_vault_config_dict["metadata_extraction"] = {
        "filename_extraction": {
            "pattern": "x",
            "separator": "_",
            "segment_fields": ["title", "version"],
            "keyword_to_doc_type": [{"keyword": "Report", "doc_type": "note"}],
        }
    }
    types = minimal_vault_config_dict["document_types"]["doc_types"]
    types.append({"value": "checklist", "label": "Checklist"})
    return minimal_vault_config_dict


@pytest.fixture
def vault(batch_app):  # noqa: F811
    return next(iter(_vaults.values()))


def _file(tmp_path, name, version=None, *, bare=False):
    path = tmp_path / name
    path.write_text(f"# {name}\n\nbody of {name}")
    described = (
        None if bare else ParsedMetadataInput(title="Report", version=version, doc_type="note")
    )
    return FileDescriptor(str(path), "markdown", described)


async def _batch(vault, *files):
    return await BatchIngestService().run(list(files), vault)


async def _graph(vault):
    docs, _ = await vault.graph_store.query_documents(limit=100)
    names = {d.id: d.source_path.rsplit("/", 1)[-1] for d in docs}
    return {
        names[d.id]: (
            d.lifecycle_status,
            [
                names[e.target_id]
                for e in await vault.graph_store.get_edges_by_source(d.id, "supersedes")
            ],
        )
        for d in docs
    }


async def _documents(vault):
    """File name -> stored document."""
    docs, _ = await vault.graph_store.query_documents(limit=100)
    return {d.source_path.rsplit("/", 1)[-1]: d for d in docs}


async def _move(vault, name, action):
    document = (await _documents(vault))[name]
    answer = await vault.lifecycle_service.bulk_set_lifecycle(
        BulkLifecycleRequest(items=[{"document_id": document.id, "action": action}])
    )
    assert answer.results[0].status == "success", answer


CHAIN = {
    "Report_v1.md": ("archived", []),
    "Report_v2.md": ("archived", ["Report_v1.md"]),
    "Report_v3.md": ("active", ["Report_v2.md"]),
}


async def test_versions_read_from_the_filename_are_chained(vault, tmp_path):
    await _batch(vault, *(_file(tmp_path, f"Report_v{n}.md", bare=True) for n in (1, 2, 3)))
    assert await _graph(vault) == CHAIN


async def test_resending_a_folder_links_the_new_version(vault, tmp_path):
    one, two, three = (_file(tmp_path, f"Report_v{n}.md", f"v{n}") for n in (1, 2, 3))
    await _batch(vault, one, two)
    summary = await _batch(vault, one, two, three)
    assert [e.code for e in summary.errors] == ["duplicate_content"] * 2
    assert await _graph(vault) == CHAIN


async def test_resending_files_ingested_without_links_makes_them(vault, tmp_path):
    files = [_file(tmp_path, f"Report_v{n}.md", f"v{n}") for n in (1, 2, 3)]
    await BatchIngestService().run(files, vault, infer_edges=False)
    await _batch(vault, *files)
    assert await _graph(vault) == CHAIN


async def test_missing_bare_filename_fails_alone(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "Report_v1.md", "v1"))
    summary = await _batch(
        vault,
        FileDescriptor(
            "missing_v2.md",
            "markdown",
            ParsedMetadataInput("Report", version="v2", doc_type="note"),
        ),
        _file(tmp_path, "Report_v3.md", "v3"),
    )
    assert [e.source_path for e in summary.errors] == ["missing_v2.md"]
    assert await _graph(vault) == {
        "Report_v1.md": ("archived", []),
        "Report_v3.md": ("active", ["Report_v1.md"]),
    }


async def test_a_version_without_a_type_links_to_the_stored_default_type(vault, tmp_path):
    for version in ("v1", "v2"):
        file = _file(tmp_path, f"memo-{version}.md")
        file.parsed_metadata = ParsedMetadataInput(title="Plan", version=version)
        await _batch(vault, file)
    assert {d.doc_type for d in (await _documents(vault)).values()} == {"misc"}
    assert await _graph(vault) == {
        "memo-v1.md": ("archived", []),
        "memo-v2.md": ("active", ["memo-v1.md"]),
    }


async def _by_service(app, vault, paths, *, bare):
    files = [_file(p.parent, p.name, p.stem.split("_")[1], bare=bare) for p in paths]
    summary = await _batch(vault, *files)
    assert not summary.errors


async def _by_upload(app, vault, paths):
    async with _client(app) as client:
        response = await client.post(
            f"/sage_vaults/{vault.config.vault.id}/documents:batch",
            files=[_md_part(p.name, p.read_bytes()) for p in paths],
            data={"metadata": json.dumps({"files": [{"source_type": "markdown"} for _ in paths]})},
        )
    assert response.status_code == 200, response.text
    assert _parse_sse_events(response.text)[-1]["error_count"] == 0


async def _by_scan(app, vault, paths):
    vault_id = vault.config.vault.id
    async with _client(app) as client:
        scan = await client.post(
            "/app/scan", json={"vault_id": vault_id, "directory": str(paths[0].parent)}
        )
        assert scan.status_code == 200, scan.text
        files = [
            {key: found[key] for key in ("file_path", "source_type", "parsed_metadata")}
            for found in scan.json()["files"]
            if found["sage_status"] == "new"
        ]
        assert [f["parsed_metadata"]["version"] for f in files] == ["v1.0", "v2.0", "v3.0"]
        response = await client.post("/app/ingest", json={"vault_id": vault_id, "files": files})
    assert response.status_code == 200, response.text
    assert _parse_sse_events(response.text)[-1]["error_count"] == 0


async def _by_mcp(app, vault, paths):
    [content] = await app.state.mcp_mounts["/mcp"].call_tool(
        "bulk_ingest_document",
        {
            "vault_id": vault.config.vault.id,
            "files": [{"file_path": str(p), "source_type": "markdown"} for p in paths],
        },
    )
    assert json.loads(content.text)["error_count"] == 0, content.text


@pytest.mark.parametrize(
    "send",
    [
        pytest.param(lambda *a: _by_service(*a, bare=False), id="service-described"),
        pytest.param(lambda *a: _by_service(*a, bare=True), id="service-bare"),
        pytest.param(_by_upload, id="rest-upload"),
        pytest.param(_by_scan, id="scan-then-ingest"),
        pytest.param(_by_mcp, id="mcp-bare"),
    ],
)
async def test_every_surface_gives_the_same_links(batch_app, vault, tmp_path, send):  # noqa: F811
    folder = tmp_path / "inbox"
    folder.mkdir()
    paths = [folder / f"Report_v{n}.md" for n in (1, 2, 3)]
    for path in paths:
        path.write_text(f"# {path.name}\n\nbody of {path.name}")
    await send(batch_app[0], vault, paths)
    assert await _graph(vault) == CHAIN


async def test_a_copy_of_an_archived_document_under_another_name_is_that_document(vault, tmp_path):
    first, second = _file(tmp_path, "first.md", "v1"), _file(tmp_path, "second.md", "v2")
    await BatchIngestService().run([first, second], vault, infer_edges=False)
    await _move(vault, "first.md", "archive")
    copies = [_file(tmp_path, f"Report_v{n}.md", f"v{n}") for n in (1, 2)]
    for copy, original in zip(copies, ("first.md", "second.md"), strict=True):
        (tmp_path / copy.file_path).write_bytes((tmp_path / original).read_bytes())
    summary = await _batch(vault, *copies)
    assert [e.code for e in summary.errors] == ["duplicate_content"] * 2
    assert await _graph(vault) == {
        "first.md": ("archived", []),
        "second.md": ("active", ["first.md"]),
    }


async def test_a_reactivated_document_is_not_archived_again(vault, tmp_path):
    one, two, three = (_file(tmp_path, f"Report_v{n}.md", f"v{n}") for n in (1, 2, 3))
    await _batch(vault, one, two)
    await _move(vault, "Report_v1.md", "reactivate")
    before = {"Report_v1.md": ("active", []), "Report_v2.md": ("active", ["Report_v1.md"])}
    assert await _graph(vault) == before
    await _batch(vault, one, two)
    assert await _graph(vault) == before
    await _batch(vault, one, two, three)
    assert await _graph(vault) == {
        "Report_v1.md": ("active", []),
        "Report_v2.md": ("archived", ["Report_v1.md"]),
        "Report_v3.md": ("active", ["Report_v2.md"]),
    }


async def test_resending_only_the_unversioned_original_changes_nothing(vault, tmp_path):
    original = _file(tmp_path, "Report.md")
    await _batch(vault, original, *(_file(tmp_path, f"v{n}.md", f"v{n}") for n in (1, 2)))
    before = await _graph(vault)
    assert before == {
        "Report.md": ("archived", []),
        "v1.md": ("archived", ["Report.md"]),
        "v2.md": ("active", ["v1.md"]),
    }
    summary = await _batch(vault, original)
    assert [e.code for e in summary.errors] == ["duplicate_content"]
    assert await _graph(vault) == before
    assert (summary.edge_warnings, summary.edges_dropped) == ([], 0)


async def _checklist_and_note(vault, tmp_path, **note):
    """One batch holding a checklist with code C1 and a note; returns the staged edges."""
    vault.config.edge_inference["tier_assignments"].append(
        {
            "edge_type": "references",
            "tier": 2,
            "inference_rules": [{"method": "filename_code_match"}],
        }
    )
    files = [_file(tmp_path, "list.md"), _file(tmp_path, "note.md")]
    files[0].parsed_metadata = ParsedMetadataInput(
        title="Steps", codes=["C1"], doc_type="checklist"
    )
    files[1].parsed_metadata = ParsedMetadataInput(title="Claims", doc_type="note", **note)
    summary = await _batch(vault, *files)
    assert not summary.errors
    assert (await _documents(vault))["note.md"].tags == ["C1"]
    return summary.edges_staged.get("references", 0)


async def test_a_new_file_does_not_match_a_code_rule_through_its_tags(vault, tmp_path):
    assert await _checklist_and_note(vault, tmp_path, tags=["C1"]) == 0


async def test_a_code_rule_still_links_described_files(vault, tmp_path):
    assert await _checklist_and_note(vault, tmp_path, codes=["C1"]) == 1


async def test_a_failed_first_entry_keeps_its_path_out_of_inference(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    bad, good = _file(tmp_path, "v3.md", "v3"), _file(tmp_path, "v3.md", "v3")
    bad.sha256 = "sha256:" + "0" * 64
    summary = await _batch(vault, bad, good)
    assert summary.error_count == 1
    assert [w.reason for w in summary.edge_warnings] == ["duplicate_batch_entry"]
    assert summary.edges_dropped == 0
    assert await _graph(vault) == {"v2.md": ("active", []), "v3.md": ("active", [])}


async def _named(vault, summary):
    """The file names the undetermined-order warnings report, in order."""
    names = {d.id: name for name, d in (await _documents(vault)).items()}
    assert {w.reason for w in summary.edge_warnings} <= {"version_order_undetermined"}
    return sorted(names[w.source] for w in summary.edge_warnings)


def _versions(tmp_path, *labels):
    return [_file(tmp_path, f"Report_{label}.md", label) for label in labels]


async def test_unversioned_file_beside_a_chain_does_not_fork_it(vault, tmp_path):
    await _batch(vault, *_versions(tmp_path, "v1", "v2", "v3"))
    summary = await _batch(vault, _file(tmp_path, "Report.md"))
    assert await _graph(vault) == {**CHAIN, "Report.md": ("active", [])}
    assert "version_order_undetermined" in [w.reason for w in summary.edge_warnings]


async def test_an_unversioned_file_left_beside_a_chain_stays_there(vault, tmp_path):
    late = _file(tmp_path, "Report.md")
    await _batch(vault, *_versions(tmp_path, "v1", "v2", "v3"))
    await _batch(vault, late)
    grown = {
        **CHAIN,
        "Report_v3.md": ("archived", ["Report_v2.md"]),
        "Report_v4.md": ("active", ["Report_v3.md"]),
        "Report.md": ("active", []),
    }
    summary = await _batch(vault, *_versions(tmp_path, "v4"))
    assert await _graph(vault) == grown
    assert await _named(vault, summary) == ["Report.md"]
    summary = await _batch(vault, late)
    assert [e.code for e in summary.errors] == ["duplicate_content"]
    assert await _graph(vault) == grown
    assert await _named(vault, summary) == ["Report.md"]


@pytest.mark.parametrize("arrival", ["same-batch", "alone-first", "before-an-unlinked-version"])
async def test_an_unversioned_file_is_the_original_when_it_came_first(vault, tmp_path, arrival):
    original = _file(tmp_path, "Report.md")
    one, two = _versions(tmp_path, "v1", "v2")
    if arrival == "same-batch":
        summary = await _batch(vault, original, one, two)
    elif arrival == "alone-first":
        await _batch(vault, original)
        summary = await _batch(vault, one, two)
    else:
        await _batch(vault, original)
        await BatchIngestService().run([one], vault, infer_edges=False)
        summary = await _batch(vault, two)
    assert await _graph(vault) == {
        "Report.md": ("archived", []),
        "Report_v1.md": ("archived", ["Report.md"]),
        "Report_v2.md": ("active", ["Report_v1.md"]),
    }
    assert not summary.edge_warnings


async def test_a_chain_whose_original_was_listed_after_its_first_version_still_grows(
    vault, tmp_path
):
    one, two = _versions(tmp_path, "v1", "v2")
    await _batch(vault, one, _file(tmp_path, "Report.md"))
    summary = await _batch(vault, two)
    assert await _graph(vault) == {
        "Report.md": ("archived", []),
        "Report_v1.md": ("archived", ["Report.md"]),
        "Report_v2.md": ("active", ["Report_v1.md"]),
    }
    assert not summary.edge_warnings


async def test_a_chain_already_forked_by_an_unversioned_file_takes_no_new_version(vault, tmp_path):
    await _batch(vault, *_versions(tmp_path, "v1", "v2", "v3"))
    await BatchIngestService().run([_file(tmp_path, "Report.md")], vault, infer_edges=False)
    documents = await _documents(vault)
    await vault.graph_ops_service._create_edge_strict(
        LinkRequest(
            source_id=documents["Report_v3.md"].id,
            target_id=documents["Report.md"].id,
            edge_type="supersedes",
            rationale="[version_chain] inferred",
            rationale_kind="version_chain",
        )
    )
    if (await _documents(vault))["Report.md"].lifecycle_status == "active":
        await _move(vault, "Report.md", "archive")
    forked = await _graph(vault)
    assert forked["Report.md"] == ("archived", [])
    assert sorted(forked["Report_v3.md"][1]) == ["Report.md", "Report_v2.md"]
    summary = await _batch(vault, *_versions(tmp_path, "v4"))
    assert await _graph(vault) == {**forked, "Report_v4.md": ("active", [])}
    assert await _named(vault, summary) == ["Report.md", "Report_v4.md"]


async def test_an_older_version_under_a_late_listed_original_is_left_alone_and_named(
    vault, tmp_path
):
    one, two = _versions(tmp_path, "v1", "v2")
    await _batch(vault, two, _file(tmp_path, "Report.md"))
    summary = await _batch(vault, one)
    assert await _graph(vault) == {
        "Report.md": ("archived", []),
        "Report_v2.md": ("active", ["Report.md"]),
        "Report_v1.md": ("active", []),
    }
    assert await _named(vault, summary) == ["Report.md", "Report_v1.md"]


@pytest.mark.parametrize(
    ("chain", "label", "arriving", "expected", "removed", "named"),
    [
        (
            ("v1", "v2", "v3"),
            "v4",
            "v5",
            {
                "Report_v1.md": ("archived", []),
                "Report_v2.md": ("archived", ["Report_v1.md"]),
                "Report_v3.md": ("archived", ["Report_v2.md"]),
                "Report.md": ("archived", ["Report_v3.md"]),
                "Report_v5.md": ("active", ["Report.md"]),
            },
            0,
            [],
        ),
        (
            ("v1", "v3"),
            "v2",
            "v4",
            {
                "Report_v1.md": ("archived", []),
                "Report.md": ("archived", ["Report_v1.md"]),
                "Report_v3.md": ("archived", ["Report.md"]),
                "Report_v4.md": ("active", ["Report_v3.md"]),
            },
            1,
            [],
        ),
        (
            ("v1", "v2", "v3"),
            "v2",
            "v4",
            {**CHAIN, "Report.md": ("active", []), "Report_v4.md": ("active", [])},
            0,
            ["Report.md", "Report_v2.md", "Report_v4.md"],
        ),
    ],
    ids=["above-the-head", "between-two-versions", "a-label-the-chain-holds"],
)
async def test_a_late_file_given_a_version_label_is_placed_by_it(
    vault, tmp_path, chain, label, arriving, expected, removed, named
):
    await _batch(vault, *_versions(tmp_path, *chain))
    await BatchIngestService().run([_file(tmp_path, "Report.md")], vault, infer_edges=False)
    late = (await _documents(vault))["Report.md"]
    answer = await vault.metadata_service.bulk_update_metadata(
        BulkMetadataRequest(items=[{"document_id": late.id, "version_label": label}])
    )
    assert answer.results[0].status == "success", answer
    late = (await _documents(vault))["Report.md"]
    assert (late.version_label, late.lifecycle_status) == (label, "active")
    summary = await _batch(vault, *_versions(tmp_path, arriving))
    assert await _graph(vault) == expected
    assert summary.edges_removed == removed
    assert await _named(vault, summary) == named


# --- Batches that overlap -----------------------------------------------------


async def _overlap(monkeypatch, vault, first, second):
    """Run two batches that both plan after both have stored, and before either writes a link."""
    plan = BatchIngestService._build_edge_plan
    stored, planned = asyncio.Barrier(2), asyncio.Barrier(2)

    async def together(self, *args, **kwargs):
        await stored.wait()
        result = await plan(self, *args, **kwargs)
        await planned.wait()
        return result

    monkeypatch.setattr(BatchIngestService, "_build_edge_plan", together)
    async with asyncio.timeout(30):
        return await asyncio.gather(_batch(vault, *first), _batch(vault, *second))


@pytest.mark.parametrize(
    "labels", [("v1",), ("v1", "v2"), ("v1", "v2", "v3"), ("v2", "v1")], ids="-".join
)
async def test_overlapping_batches_leave_one_chain(vault, tmp_path, monkeypatch, labels):
    """Each batch sees its own files as new and the other's as existing, so they disagree."""
    summaries = await _overlap(
        monkeypatch,
        vault,
        *([_file(tmp_path, f"{batch}_{label}.md", label) for label in labels] for batch in "ab"),
    )
    graph = await _graph(vault)
    [head] = [name for name, (state, _) in graph.items() if state == "active"]
    chain = [head]
    while older := graph[chain[-1]][1]:
        [name] = older
        assert name not in chain, graph
        chain.append(name)
    assert sorted(chain) == sorted(graph), graph
    refused = [w for s in summaries for w in s.edge_warnings]
    assert {w.reason for w in refused} == {"supersede_target_not_transitionable"}
    assert sum(s.edges_dropped for s in summaries) == len(refused)
    if len(labels) == 1:
        [warning] = refused
        assert warning.detail == "Version links conflict with the planned supersession."


@pytest.fixture
async def other_process(vault):
    """The same vault as a second server holds it: its own pool, store, locks and services."""
    async with vault.graph_store._pool.connection() as conn:
        [path] = await (await conn.execute("SHOW search_path")).fetchone()
        dsn = conn.info.dsn
    pool = pool_from_conninfo(dsn, search_path=path)
    await pool.open()
    store = PostgresGraphStore(pool)
    await store.initialize()
    locks, config, content = DocumentLockManager(), vault.config, vault.content_store
    lifecycle = LifecycleService(store, locks, config, content)
    links = GraphOpsService(store, config, vault.graph_ops_service._edge_type_registry)
    ingestion = IngestionService(
        graph_store=store,
        lock_manager=locks,
        content_store=content,
        embedding_provider=vault.ingestion_service._embedding,
        abstraction_provider=vault.ingestion_service._abstraction,
        config=config,
        source_adapters=vault.ingestion_service._adapters,
        lifecycle_service=lifecycle,
        graph_ops_service=links,
    )
    try:
        yield dataclasses.replace(
            vault,
            graph_store=store,
            lock_manager=locks,
            lifecycle_service=lifecycle,
            graph_ops_service=links,
            ingestion_service=ingestion,
        )
    finally:
        await ingestion.stop_worker()
        await store.close()
        await pool.close()


@pytest.mark.parametrize("labels", [("v1",), ("v1", "v2", "v3")], ids="-".join)
async def test_overlapping_batches_from_two_processes_leave_one_newest_version(
    vault, other_process, tmp_path, monkeypatch, labels
):
    """No lock is shared, so only the database can refuse the link that closes the loop."""
    stored, planned = asyncio.Barrier(2), asyncio.Barrier(2)
    plan = BatchIngestService._build_edge_plan

    async def together(self, *args, **kwargs):
        await stored.wait()
        result = await plan(self, *args, **kwargs)
        await planned.wait()
        return result

    monkeypatch.setattr(BatchIngestService, "_build_edge_plan", together)
    files = [[_file(tmp_path, f"{b}_{label}.md", label) for label in labels] for b in "ab"]
    async with asyncio.timeout(30):
        await asyncio.gather(_batch(vault, *files[0]), _batch(other_process, *files[1]))
    graph = await _graph(vault)
    [head] = [name for name, (state, _) in graph.items() if state == "active"]
    ids = {name: document.id for name, document in (await _documents(vault)).items()}
    assert set(await vault.graph_store.get_supersedes_lineage(ids[head])) == set(ids.values())
    superseded = [name for _, older in graph.values() for name in older]
    assert sorted([*superseded, head]) == sorted(graph), graph
