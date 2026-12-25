"""A batch file whose version label ties with another never sends itself to the archive."""

import pytest

from sage.mcp_server import _vaults
from sage.models.schemas import EdgeWarning, IngestRequest
from sage.services.batch_ingest import BatchIngestService, FileDescriptor, ParsedMetadataInput
from tests.sage.test_batch_ingest_endpoint import batch_app  # noqa: F401


@pytest.fixture
def vault(batch_app):  # noqa: F811
    return next(iter(_vaults.values()))


def _file(tmp_path, name, version):
    path = tmp_path / name
    path.write_text(f"# {name}\n\nbody of {name}")
    return FileDescriptor(
        str(path), "markdown", ParsedMetadataInput(title="Report", version=version, doc_type="note")
    )


async def _batch(vault, *files):
    return await BatchIngestService().run(list(files), vault)


async def _graph(vault):
    """File name -> (lifecycle state, names it supersedes)."""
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


async def test_corrected_file_with_the_same_label_becomes_the_head(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v1.md", "v1"), _file(tmp_path, "v2.md", "v2"))
    await _batch(vault, _file(tmp_path, "v2_fixed.md", "v2"))
    assert await _graph(vault) == {
        "v1.md": ("archived", []),
        "v2.md": ("archived", ["v1.md"]),
        "v2_fixed.md": ("active", ["v2.md"]),
    }


async def test_later_version_follows_an_existing_corrected_one(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    [old], _ = await vault.graph_store.query_documents(limit=5)
    fixed = tmp_path / "v2_fixed.md"
    fixed.write_text("# fixed\n\ntext")
    await vault.ingestion_service.ingest(
        IngestRequest(
            source=str(fixed),
            source_type="markdown",
            predecessor_id=old.id,
            metadata={"title": "Report", "doc_type": "note", "version_label": "v2"},
        )
    )
    await _batch(vault, _file(tmp_path, "v3.md", "v3"))
    assert await _graph(vault) == {
        "v2.md": ("archived", []),
        "v2_fixed.md": ("archived", ["v2.md"]),
        "v3.md": ("active", ["v2_fixed.md"]),
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [("v6a", "v6b"), ("2026-10-01", "2026-11-01"), ("draft", "final"), ("v1", "final")],
)
async def test_labels_with_no_order_archive_nothing_and_warn(vault, tmp_path, old, new):
    await _batch(vault, _file(tmp_path, "old.md", old))
    summary = await _batch(vault, _file(tmp_path, "new.md", new))
    assert await _graph(vault) == {"old.md": ("active", []), "new.md": ("active", [])}
    assert summary.edge_warnings


async def test_two_new_files_with_one_label_archive_neither(vault, tmp_path):
    summary = await _batch(vault, _file(tmp_path, "a.md", "v2"), _file(tmp_path, "b.md", "v2"))
    assert await _graph(vault) == {"a.md": ("active", []), "b.md": ("active", [])}
    assert summary.edge_warnings


async def test_an_unplaced_file_does_not_stop_the_rest_of_the_chain(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v1.md", "v1"))
    await _batch(vault, _file(tmp_path, "a.md", "draft"), _file(tmp_path, "v2.md", "v2"))
    assert await _graph(vault) == {
        "v1.md": ("archived", []),
        "v2.md": ("active", ["v1.md"]),
        "a.md": ("active", []),
    }


async def _supersede(vault, tmp_path, name, version, old):
    """Ingest `name` one document at a time, naming `old` as its predecessor."""
    path = tmp_path / name
    path.write_text(f"# {name}\n\nbody of {name}")
    result = await vault.ingestion_service.ingest(
        IngestRequest(
            source=str(path),
            source_type="markdown",
            predecessor_id=old,
            metadata={"title": "Report", "doc_type": "note", "version_label": version},
        )
    )
    return result.document.id


async def _id_of(vault, name):
    docs, _ = await vault.graph_store.query_documents(limit=100)
    [found] = [d.id for d in docs if d.source_path.endswith(f"/{name}")]
    return found


async def _warned(vault, summary):
    """The file names the undetermined-order warnings report, in order."""
    docs, _ = await vault.graph_store.query_documents(limit=100)
    names = {d.id: d.source_path.rsplit("/", 1)[-1] for d in docs}
    assert {w.reason for w in summary.edge_warnings} <= {"version_order_undetermined"}
    assert {(w.target, w.edge_type) for w in summary.edge_warnings} <= {("", "supersedes")}
    return sorted(names[w.source] for w in summary.edge_warnings)


@pytest.mark.parametrize(
    ("old", "new"),
    [("v6a", "v6a"), ("2026-10-01", "2026-10-01"), ("v1.2.3.4", "v1.2.3.4"), ("v2.0", "V2")],
)
async def test_the_same_readable_label_replaces_the_existing_document(vault, tmp_path, old, new):
    await _batch(vault, _file(tmp_path, "old.md", old))
    summary = await _batch(vault, _file(tmp_path, "new.md", new))
    assert await _graph(vault) == {"old.md": ("archived", []), "new.md": ("active", ["old.md"])}
    assert not summary.edge_warnings


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("v1.2.3.4", "v1.2.3.5"),
        ("v2", "v2 final"),
        ("v1", "version 2"),
        ("v6a", "v6a.0"),
        ("v2-final_edition", "v2-final.edition"),
        ("v2_final", "v2.final"),
        ("v1.2.3", "v1.2.3.0"),
    ],
)
async def test_a_label_the_sort_reads_only_in_part_archives_nothing(vault, tmp_path, old, new):
    await _batch(vault, _file(tmp_path, "old.md", old))
    summary = await _batch(vault, _file(tmp_path, "new.md", new))
    assert await _graph(vault) == {"old.md": ("active", []), "new.md": ("active", [])}
    assert await _warned(vault, summary) == ["new.md"]


async def test_a_corrected_file_and_a_later_version_arrive_together(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    await _batch(vault, _file(tmp_path, "v3.md", "v3"), _file(tmp_path, "v2_fixed.md", "v2"))
    assert await _graph(vault) == {
        "v2.md": ("archived", []),
        "v2_fixed.md": ("archived", ["v2.md"]),
        "v3.md": ("active", ["v2_fixed.md"]),
    }


async def test_a_corrected_older_version_goes_between_its_neighbours(vault, tmp_path):
    await _batch(vault, *[_file(tmp_path, f"v{n}.md", f"v{n}") for n in (1, 2, 3)])
    await _batch(vault, _file(tmp_path, "v2_fixed.md", "v2"))
    assert await _graph(vault) == {
        "v1.md": ("archived", []),
        "v2.md": ("archived", ["v1.md"]),
        "v2_fixed.md": ("archived", ["v2.md"]),
        "v3.md": ("active", ["v2_fixed.md"]),
    }


async def test_three_documents_with_one_label_keep_their_links(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v6a.md", "v6a"))
    b = await _supersede(vault, tmp_path, "v6b.md", "v6b", await _id_of(vault, "v6a.md"))
    await _supersede(vault, tmp_path, "v6c.md", "v6c", b)
    summary = await _batch(vault, _file(tmp_path, "v7.md", "v7"))
    assert await _graph(vault) == {
        "v6a.md": ("archived", []),
        "v6b.md": ("archived", ["v6a.md"]),
        "v6c.md": ("archived", ["v6b.md"]),
        "v7.md": ("active", ["v6c.md"]),
    }
    assert not summary.edge_warnings


async def test_a_new_file_ties_with_the_newest_of_a_corrected_group(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v6a.md", "v6a"))
    await _supersede(vault, tmp_path, "v6b.md", "v6b", await _id_of(vault, "v6a.md"))
    await _batch(vault, _file(tmp_path, "again.md", "v6b"))
    assert await _graph(vault) == {
        "v6a.md": ("archived", []),
        "v6b.md": ("archived", ["v6a.md"]),
        "again.md": ("active", ["v6b.md"]),
    }


async def test_a_tie_that_would_fork_the_chain_leaves_it_alone_and_names_every_file(
    vault, tmp_path
):
    """Two documents carry one label and no link joins them: which one v3 follows is unknown."""
    await _batch(vault, _file(tmp_path, "v1.md", "v1"), _file(tmp_path, "one.md", "v2"))
    await BatchIngestService().run([_file(tmp_path, "two.md", "v2")], vault, infer_edges=False)
    before = await _graph(vault)
    assert before == {
        "v1.md": ("archived", []),
        "one.md": ("active", ["v1.md"]),
        "two.md": ("active", []),
    }
    summary = await _batch(vault, _file(tmp_path, "v3.md", "v3"))
    assert await _graph(vault) == before | {"v3.md": ("active", [])}
    assert await _warned(vault, summary) == ["one.md", "two.md", "v3.md"]
    assert (summary.edges_created, summary.edges_staged, summary.edges_removed) == ({}, {}, 0)


async def test_an_unreadable_label_above_the_chain_is_not_forked(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v1.md", "v1"))
    await _supersede(vault, tmp_path, "final.md", "final", await _id_of(vault, "v1.md"))
    summary = await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    assert await _graph(vault) == {
        "v1.md": ("archived", []),
        "final.md": ("active", ["v1.md"]),
        "v2.md": ("active", []),
    }
    assert await _warned(vault, summary) == ["final.md", "v2.md"]


async def test_an_unreadable_label_below_the_chain_does_not_stop_it(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "draft.md", "draft"))
    await _supersede(vault, tmp_path, "v1.md", "v1", await _id_of(vault, "draft.md"))
    summary = await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    assert await _graph(vault) == {
        "draft.md": ("archived", []),
        "v1.md": ("archived", ["draft.md"]),
        "v2.md": ("active", ["v1.md"]),
    }
    assert not summary.edge_warnings


async def test_an_older_file_is_still_placed_below_the_head(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v3.md", "v3"))
    summary = await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    assert await _graph(vault) == {"v3.md": ("active", ["v2.md"]), "v2.md": ("archived", [])}
    assert not summary.edge_warnings


async def test_two_corrected_files_stay_beside_the_document_they_tie_with(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    summary = await _batch(
        vault,
        _file(tmp_path, "a.md", "v2"),
        _file(tmp_path, "b.md", "v2"),
        _file(tmp_path, "v3.md", "v3"),
    )
    assert await _graph(vault) == {
        "v2.md": ("archived", []),
        "a.md": ("active", []),
        "b.md": ("active", []),
        "v3.md": ("active", ["v2.md"]),
    }
    assert await _warned(vault, summary) == ["a.md", "b.md"]


async def test_a_second_file_without_a_label_is_not_placed(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "first.md", None), _file(tmp_path, "v1.md", "v1"))
    summary = await _batch(
        vault, _file(tmp_path, "second.md", None), _file(tmp_path, "v2.md", "v2")
    )
    assert await _graph(vault) == {
        "first.md": ("archived", []),
        "v1.md": ("archived", ["first.md"]),
        "second.md": ("active", []),
        "v2.md": ("active", ["v1.md"]),
    }
    assert await _warned(vault, summary) == ["second.md"]


async def test_the_warning_never_names_the_staging_location(vault, tmp_path):
    """An upload is named by its document; one that failed is an error and gets no warning."""
    files = [_file(tmp_path, f"part-{n}.bin", v) for n, v in enumerate(("draft", "v1", "rc.1"))]
    for file, name in zip(files, ("draft.md", "v1.md", "rc1.md")):
        file.declared_source = name
    files[2].sha256 = "sha256:" + "0" * 64
    summary = await _batch(vault, *files)
    assert [e.source_path for e in summary.errors] == ["rc1.md"]
    assert await _warned(vault, summary) == ["part-0.bin"]
    assert str(tmp_path) not in str([w.model_dump() for w in summary.edge_warnings])


@pytest.mark.parametrize(
    ("held", "sent", "chain"),
    [
        (["v1"], ["v1", "v2"], ["v1", "v2"]),
        (["v1", "v2"], ["v1", "v3"], ["v1", "v2", "v3"]),
        (["v1", "v2"], ["v2", "v3"], ["v1", "v2", "v3"]),
        (["v1", "v2"], ["v1", "v2", "v3"], ["v1", "v2", "v3"]),
        (["v1", "v2", "v3"], ["v2"], ["v1", "v2", "v3"]),
        (["v1", "v2", "v3"], ["v2", "v4"], ["v1", "v2", "v3", "v4"]),
    ],
)
async def test_a_file_the_vault_already_holds_changes_nothing(vault, tmp_path, held, sent, chain):
    """The refused copy does not take the document's place, and later files still link."""
    await _batch(vault, *[_file(tmp_path, f"{v}.md", v) for v in held])
    summary = await _batch(vault, *[_file(tmp_path, f"{v}.md", v) for v in sent])
    assert {e.code for e in summary.errors} == {"duplicate_content"}
    assert await _graph(vault) == {
        f"{v}.md": ("active" if v == chain[-1] else "archived", [f"{o}.md"] if o else [])
        for o, v in zip([None, *chain], chain)
    }
    assert (summary.edge_warnings, summary.edges_dropped, summary.edges_removed) == ([], 0, 0)


async def test_other_failed_files_do_not_hold_back_a_corrected_one(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v1.md", "v1"), _file(tmp_path, "v3.md", "v3"))
    bad = [_file(tmp_path, "v2.md", "v2"), _file(tmp_path, "v0.md", "v0")]
    for file in bad:
        file.sha256 = "sha256:" + "0" * 64
    summary = await _batch(
        vault, *bad, _file(tmp_path, "v1_fixed.md", "v1"), _file(tmp_path, "v4.md", "v4")
    )
    assert summary.error_count == 2
    assert await _graph(vault) == {
        "v1.md": ("archived", []),
        "v1_fixed.md": ("archived", ["v1.md"]),
        "v3.md": ("archived", ["v1_fixed.md"]),
        "v4.md": ("active", ["v3.md"]),
    }


async def test_a_failed_file_does_not_share_a_label(vault, tmp_path):
    """Two files carry v2 and one fails, so the other one's place is certain."""
    await _batch(vault, _file(tmp_path, "v1.md", "v1"))
    bad = _file(tmp_path, "b.md", "v2")
    bad.sha256 = "sha256:" + "0" * 64
    summary = await _batch(vault, bad, _file(tmp_path, "a.md", "v2"))
    assert await _graph(vault) == {"v1.md": ("archived", []), "a.md": ("active", ["v1.md"])}
    assert not summary.edge_warnings


async def test_a_refused_copy_leaves_the_other_rules_and_warnings_alone(vault, tmp_path):
    """The vault declares no checklist type, so that file fails and no edge names it."""
    rule = {"tier": 2, "inference_rules": [{"method": "filename_code_match"}]}
    vault.config.edge_inference["tier_assignments"].append({"edge_type": "references", **rule})
    await _batch(vault, _file(tmp_path, "v1.md", "v1"))
    copy, note, checklist = (_file(tmp_path, n, "v1") for n in ("v1.md", "note.md", "list.md"))
    for file, title, doc_type in ((note, "Claims", "note"), (checklist, "Steps", "checklist")):
        file.parsed_metadata = ParsedMetadataInput(title=title, codes=["C1"], doc_type=doc_type)
    summary = await _batch(vault, copy, copy, note, checklist)
    assert summary.error_count == 3
    assert [(w.reason, w.edge_type) for w in summary.edge_warnings] == [
        ("duplicate_batch_entry", "")
    ]


async def test_a_failed_file_in_a_plain_chain_takes_no_part_in_it(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "v1.md", "v1"))
    bad = _file(tmp_path, "v2.md", "v2")
    bad.sha256 = "sha256:" + "0" * 64
    summary = await _batch(vault, bad, _file(tmp_path, "v3.md", "v3"))
    assert [e.source_path for e in summary.errors] == [bad.file_path]
    assert await _graph(vault) == {"v1.md": ("archived", []), "v3.md": ("active", ["v1.md"])}
    assert not summary.edge_warnings


@pytest.mark.parametrize("name", ["v2.md", "v2_fixed.md"])
async def test_a_link_a_person_made_is_only_reviewed_if_the_corrected_file_lands(
    vault, tmp_path, name
):
    """v2_fixed.md belongs between two linked documents; v2.md is refused as a duplicate."""
    await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    await _supersede(vault, tmp_path, "v3.md", "v3", await _id_of(vault, "v2.md"))
    summary = await _batch(vault, _file(tmp_path, name, "v2"), _file(tmp_path, "v4.md", "v4"))
    refused = name == "v2.md"
    expected = {"v2.md": ("archived", []), "v3.md": ("archived", ["v2.md"])}
    if refused:
        expected["v4.md"] = ("active", ["v3.md"])
    else:
        expected["v3.md"] = ("active", ["v2.md"])
        expected |= {"v2_fixed.md": ("active", []), "v4.md": ("active", [])}
    assert await _graph(vault) == expected
    assert summary.edges_staged == ({} if refused else {"supersedes": 3})
    assert not summary.edge_warnings


async def test_two_unreadable_labels_below_the_chain_do_not_stop_it(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "draft.md", "draft"))
    second = await _supersede(
        vault, tmp_path, "draft2.md", "draft 2", await _id_of(vault, "draft.md")
    )
    await _supersede(vault, tmp_path, "v1.md", "v1", second)
    summary = await _batch(vault, _file(tmp_path, "v2.md", "v2"))
    assert await _graph(vault) == {
        "draft.md": ("archived", []),
        "draft2.md": ("archived", ["draft.md"]),
        "v1.md": ("archived", ["draft2.md"]),
        "v2.md": ("active", ["v1.md"]),
    }
    assert not summary.edge_warnings


async def test_a_version_above_an_unreadable_label_gets_no_second_predecessor(vault, tmp_path):
    """v2 supersedes `final`; chaining v1 below v2 would give v2 two predecessors."""
    await _batch(vault, _file(tmp_path, "final.md", "final"))
    await _supersede(vault, tmp_path, "v2.md", "v2", await _id_of(vault, "final.md"))
    summary = await _batch(vault, _file(tmp_path, "v1.md", "v1"))
    assert await _graph(vault) == {
        "final.md": ("archived", []),
        "v2.md": ("active", ["final.md"]),
        "v1.md": ("active", []),
    }
    assert await _warned(vault, summary) == ["final.md", "v1.md"]


async def test_a_dry_run_infers_and_warns_nothing(vault, tmp_path):
    await _batch(vault, _file(tmp_path, "old.md", "v1"))
    summary = await BatchIngestService().run([_file(tmp_path, "new.md", "v2")], vault, dry_run=True)
    assert [len(summary.previews), summary.edge_warnings] == [1, []]
    assert await _graph(vault) == {"old.md": ("active", [])}


def test_the_warning_reason_is_documented():
    assert "`version_order_undetermined`" in EdgeWarning.model_fields["reason"].description


async def test_unreadable_label_warns_even_without_a_neighbour(vault, tmp_path):
    summary = await _batch(vault, _file(tmp_path, "draft.md", "draft"))
    assert await _graph(vault) == {"draft.md": ("active", [])}
    assert await _warned(vault, summary) == ["draft.md"]


def _after_the_plan(monkeypatch, second_writer):
    """Run ``second_writer`` once, between the next batch's plan and its writes."""
    build = BatchIngestService._build_edge_plan
    pending = [second_writer]

    async def build_then_yield(self, *args, **kwargs):
        # Claimed first: a second writer that is itself a batch builds a plan too.
        writer = pending.pop() if pending else None
        plan = await build(self, *args, **kwargs)
        if writer is not None:
            await writer()
        return plan

    monkeypatch.setattr(BatchIngestService, "_build_edge_plan", build_then_yield)


@pytest.mark.parametrize(
    ("waiting", "first", "expected", "refused", "tied"),
    [
        (
            "v3",
            "v2",
            {"first.md": ("archived", ["original.md"]), "waiting.md": ("active", ["first.md"])},
            ["supersede_target_not_transitionable"],
            [],
        ),
        (
            "v2",
            "v3",
            {"waiting.md": ("active", ["original.md"]), "first.md": ("active", [])},
            [],
            ["original.md", "waiting.md"],
        ),
        (
            "v2",
            "v2",
            {"waiting.md": ("active", ["original.md"]), "first.md": ("active", [])},
            [],
            ["first.md", "original.md", "waiting.md"],
        ),
    ],
    ids=["v3-v2", "v2-v3", "v2-v2"],
)
async def test_an_overlapping_batch_cannot_fork_the_planned_head(
    vault, tmp_path, monkeypatch, waiting, first, expected, refused, tied
):
    """The second batch sees the first one's file, stored and not yet linked.

    Where that file carries the label of the existing head, the second batch
    cannot order the two, links nothing and warns, and the first plan lands.
    """
    await _batch(vault, _file(tmp_path, "original.md", "v2"))
    inner = []

    async def advance_head():
        inner.append(await _batch(vault, _file(tmp_path, "first.md", first)))

    _after_the_plan(monkeypatch, advance_head)
    summary = await _batch(vault, _file(tmp_path, "waiting.md", waiting))
    assert await _graph(vault) == {"original.md": ("archived", []), **expected}
    assert summary.edges_dropped == len(refused)
    assert [w.reason for w in summary.edge_warnings] == refused
    assert await _warned(vault, inner[0]) == tied


@pytest.mark.parametrize("order", [("fixed", "next"), ("next", "fixed")])
async def test_serial_correction_and_later_version_form_one_chain(vault, tmp_path, order):
    await _batch(vault, _file(tmp_path, "original.md", "v2"))
    for name in order:
        version = "v2" if name == "fixed" else "v3"
        result = await _batch(vault, _file(tmp_path, f"{name}.md", version))
        assert not result.edge_warnings
    assert await _graph(vault) == {
        "original.md": ("archived", []),
        "fixed.md": ("archived", ["original.md"]),
        "next.md": ("active", ["fixed.md"]),
    }


async def test_overlapping_historical_corrections_keep_the_newer_repair(
    vault, tmp_path, monkeypatch
):
    await _batch(vault, _file(tmp_path, "old.md", "v1"), _file(tmp_path, "head.md", "v4"))

    async def correct():
        result = await _batch(vault, _file(tmp_path, "waiting.md", "v3"))
        assert not result.edge_warnings

    _after_the_plan(monkeypatch, correct)
    summary = await _batch(vault, _file(tmp_path, "first.md", "v2"))
    assert await _graph(vault) == {
        "old.md": ("archived", []),
        "first.md": ("archived", ["old.md"]),
        "waiting.md": ("archived", ["first.md"]),
        "head.md": ("active", ["waiting.md"]),
    }
    assert summary.edges_dropped == 2
    assert any(w.reason == "chain_repair_withheld" for w in summary.edge_warnings)


async def test_a_correction_that_ties_with_a_waiting_one_is_left_beside_it(
    vault, tmp_path, monkeypatch
):
    """The second batch cannot order two stored files under one label, so the plan stands."""
    await _batch(vault, _file(tmp_path, "old.md", "v2"), _file(tmp_path, "head.md", "v3"))
    inner = []

    async def correct():
        inner.append(await _batch(vault, _file(tmp_path, "first.md", "v2")))

    _after_the_plan(monkeypatch, correct)
    summary = await _batch(vault, _file(tmp_path, "waiting.md", "v2"))
    assert await _graph(vault) == {
        "old.md": ("archived", []),
        "waiting.md": ("archived", ["old.md"]),
        "head.md": ("active", ["waiting.md"]),
        "first.md": ("active", []),
    }
    assert {"first.md", "waiting.md"} <= set(await _warned(vault, inner[0]))
    assert (summary.edge_warnings, summary.edges_removed) == ([], 1)


def _files(tmp_path, prefix, labels):
    return [_file(tmp_path, f"{prefix}{v}.md", f"v{v}") for v in labels]


@pytest.mark.parametrize("initial,waiting,first", [("135", "24", "4"), ("3", "2", "1")])
async def test_stale_chain_is_withheld_before_any_replacement(
    vault, tmp_path, monkeypatch, initial, waiting, first
):
    """The second batch links the first one's files, and the stale plan changes nothing."""
    await _batch(vault, *_files(tmp_path, "old", initial))
    committed = {}

    async def advance():
        await _batch(vault, *_files(tmp_path, "first", first))
        committed.update(await _graph(vault))

    _after_the_plan(monkeypatch, advance)
    pending = _files(tmp_path, "waiting", waiting)
    summary = await _batch(vault, *pending)
    assert len(committed) == len(initial + waiting + first)
    assert await _graph(vault) == committed
    assert not summary.edges_created
    assert summary.edges_removed == 0
    assert any(w.reason == "supersede_target_not_transitionable" for w in summary.edge_warnings)
    await _batch(vault, *pending)
    assert await _graph(vault) == committed


async def test_a_plan_still_lands_when_the_second_batch_could_not_place_its_file(
    vault, tmp_path, monkeypatch
):
    await _batch(vault, *_files(tmp_path, "old", "123"))
    inner = []

    async def advance():
        inner.append(await _batch(vault, *_files(tmp_path, "first", "2")))

    _after_the_plan(monkeypatch, advance)
    summary = await _batch(vault, *_files(tmp_path, "waiting", "12"))
    assert await _graph(vault) == {
        "old1.md": ("archived", []),
        "waiting1.md": ("archived", ["old1.md"]),
        "old2.md": ("archived", ["waiting1.md"]),
        "waiting2.md": ("archived", ["old2.md"]),
        "old3.md": ("active", ["waiting2.md"]),
        "first2.md": ("active", []),
    }
    assert (summary.edges_created, summary.edges_removed) == ({"supersedes": 4}, 2)
    assert (summary.edge_warnings, summary.edges_dropped) == ([], 0)
    assert len(await _warned(vault, inner[0])) == 3


async def test_new_source_gains_a_predecessor_during_ingest(vault, tmp_path, monkeypatch):
    async def insert_middle():
        await _batch(vault, _file(tmp_path, "middle.md", "v2"))

    _after_the_plan(monkeypatch, insert_middle)
    summary = await _batch(vault, _file(tmp_path, "head.md", "v3"), _file(tmp_path, "old.md", "v1"))
    assert await _graph(vault) == {
        "old.md": ("archived", []),
        "middle.md": ("archived", ["old.md"]),
        "head.md": ("active", ["middle.md"]),
    }
    assert summary.edges_dropped == 1
    [warning] = summary.edge_warnings
    assert warning.reason == "supersede_target_not_transitionable"
    assert warning.detail == "Version links conflict with the planned supersession."


async def test_missing_target_takes_precedence_over_missing_repair_link(
    vault, tmp_path, monkeypatch
):
    await _batch(vault, _file(tmp_path, "old.md", "v1"), _file(tmp_path, "head.md", "v3"))
    docs, _ = await vault.graph_store.query_documents(limit=5)
    old = next(doc for doc in docs if doc.version_label == "v1")

    async def purge():
        await vault.graph_store.remove_document(old.id)

    _after_the_plan(monkeypatch, purge)
    summary = await _batch(vault, _file(tmp_path, "middle.md", "v2"))
    assert not summary.errors
    assert await _graph(vault) == {"head.md": ("active", []), "middle.md": ("active", [])}
    assert [w.reason for w in summary.edge_warnings if w.target == old.id] == [
        "supersede_target_missing",
        "chain_repair_withheld",
    ]


@pytest.mark.parametrize("version", ["v1", "v3"])
async def test_cross_title_successor_is_a_conflict_without_evidence_of_change(
    vault, tmp_path, version
):
    await _batch(vault, _file(tmp_path, "old.md", "v1"))
    [old], _ = await vault.graph_store.query_documents(limit=5)
    other = tmp_path / "other.md"
    other.write_text("# Other report")
    await vault.ingestion_service.ingest(
        IngestRequest(
            source=str(other),
            source_type="markdown",
            predecessor_id=old.id,
            metadata={"title": "Other", "doc_type": "note", "version_label": "v2"},
        )
    )
    summary = await _batch(vault, _file(tmp_path, "new.md", version))
    assert await _graph(vault) == {
        "old.md": ("archived", []),
        "other.md": ("active", ["old.md"]),
        "new.md": ("active", []),
    }
    [warning] = summary.edge_warnings
    assert warning.reason == "supersede_target_not_transitionable"
    assert warning.detail == "Version links conflict with the planned supersession."


async def test_a_batch_file_with_a_failed_retention_record_is_ingested(
    vault, tmp_path, monkeypatch, caplog
):
    store = vault.content_store
    publish = store.publish_processing

    async def lost(document_id, attempt, dimensions, **kwargs):
        if "source_retention" in dimensions:
            raise RuntimeError("connection lost")
        return await publish(document_id, attempt, dimensions, **kwargs)

    monkeypatch.setattr(store, "publish_processing", lost)
    summary = await _batch(vault, _file(tmp_path, "novel.md", "1"))
    assert (summary.docs_new, summary.error_count, summary.errors) == (1, 0, [])
    assert "connection lost" in caplog.text
