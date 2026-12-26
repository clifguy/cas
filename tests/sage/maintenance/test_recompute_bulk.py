"""Selection, reporting and retry behavior for conditional recomputation."""

from datetime import date, datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from sage.api.errors import (
    ProcessingAllowanceUnavailableError,
    RecomputePipelineAlreadyInFlightError,
    SourceFileNotFoundError,
)
from sage.models.enums import SourceType
from sage.services.ingestion import _LOST_VECTOR_LIMITATIONS
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.test_embedding_resend import _fail_on
from tests.sage.test_mcp_profile_invariance import _write_office_file
from tests.sage.test_mcp_profile_invariance import mpi_vault as mpi_vault
from tests.sage.test_processing_allowance import _state
from tests.sage.test_processing_allowance import shipped as shipped
from tests.sage.test_processing_allowance import vault as vault
from tests.sage.test_retained_copy import alter, remote, stored

SPENT = "abstract_not_regenerated_allowance_spent"
UNRECOGNIZED = "text_recognition_failed"


def row(
    name,
    version="0.9.0",
    status="abstraction_complete",
    kind="pdf",
    life="active",
    when=None,
    issue=None,
):
    return NS(
        id=name,
        adapter_version=version,
        pipeline_status=status,
        source_type=kind,
        lifecycle_status=life,
        projected_at=when,
        processing_coverage=NS(
            inspection=NS(selection_summary=NS(selected_tokens=41)),
            projection=NS(limitations=[issue] if issue == UNRECOGNIZED else []),
            abstraction_evidence=NS(limitations=[issue] if issue == SPENT else []),
            passage_embeddings=NS(
                limitations=[issue] if issue and issue not in (SPENT, UNRECOGNIZED) else []
            ),
        ),
    )


def fake(*rows):
    docs = {d.id: d for d in rows}

    async def page(*, offset, default_exclude_failed, **kwargs):
        assert not default_exclude_failed
        return list(docs.values())[offset : offset + 2], len(docs)

    g = NS(query_documents=page, get_document=AsyncMock(side_effect=docs.get))
    svc = NS(
        _config=NS(
            lifecycle=NS(terminal_states=lambda: {"archived"}), abstraction=NS(enabled=True)
        ),
        registered_adapters={"pdf": NS(VERSION="0.10.0")},
        _abstract_limits=lambda: dict(max_input=123, max_output=19, max_calls=3),
        is_processing=lambda d: False,
    )

    async def dispatch(d, *, only_if_changed, reprocessing_decision):
        assert only_if_changed and reprocessing_decision
        docs[d].adapter_version = "0.10.0"
        return {"status": "unchanged"}

    svc.recompute_pipeline = AsyncMock(side_effect=dispatch)
    return g, svc


async def run(pair, apply=True, **kwargs):
    from sage.maintenance.recompute_bulk import recompute_bulk

    return await recompute_bulk(
        graph_store=pair[0],
        ingestion_service=pair[1],
        source_types={"pdf"},
        reason="upgrade",
        apply=apply,
        **kwargs,
    )


async def test_the_selection():
    from sage.maintenance.recompute_bulk import select_documents

    g, svc = fake(
        row("failed", "0.10.0", "failed"),
        row("current", "0.10.0"),
        row("past"),
        row("other", kind="docx"),
        row("gone", life="archived"),
        row("today", when=datetime(2026, 12, 24, tzinfo=timezone.utc)),
        row("interrupted", "0.10.0", "abstraction_interrupted"),
        row("unrecognized", "0.10.0", issue=UNRECOGNIZED),
    )
    docs = await select_documents(g, svc, {"pdf"}, date(2026, 12, 24))
    assert [d.id for d in docs] == ["interrupted", "past", "failed", "unrecognized"]


async def test_a_preview_writes_nothing_and_states_the_cost(capsys):
    pair = fake(row("a"), row("b"))
    pair[0].get_document.side_effect("b").processing_coverage.inspection.selection_summary = None
    assert await run(pair, False) == 0
    out = capsys.readouterr().out
    assert "pdf reader=0.9.0 count=2" in out and "abstracts=2" in out
    assert "Per attempt: abstracts=2 input=246 output=38 calls=6" in out
    assert "Input token estimate=41 unknown=1" in out
    pair[1].recompute_pipeline.assert_not_called()
    pair[1]._config.abstraction.enabled = False
    await run(pair, False)
    assert "disabled" in capsys.readouterr().out


@pytest.mark.parametrize("cause", [SPENT, *sorted(_LOST_VECTOR_LIMITATIONS)])
async def test_settled_problem_remains_eligible(capsys, cause):
    pair = fake(row("target", "0.10.0", issue=cause))
    pair[1].recompute_pipeline = AsyncMock(return_value={"status": "recompute_pipeline_started"})
    assert await run(pair) == 1
    out = capsys.readouterr().out
    assert cause in out and "failed=1" in out and "changed=0" in out
    assert ("new reason" in out) == (cause in {SPENT, "embedding_consumed"})
    assert await run(pair) == 1


@pytest.mark.parametrize("mode", ["busy", "status", "race", "spent"])
async def test_other_hands_and_spent(mode, capsys):
    g, s = fake(row("target"))
    if mode == "busy":
        s.is_processing = lambda d: True
    elif mode == "status":
        g.get_document = AsyncMock(return_value=row("target", status="indexing"))
    elif mode == "race":
        s.recompute_pipeline.side_effect = RecomputePipelineAlreadyInFlightError(
            "target", datetime.now(timezone.utc)
        )
    else:
        s.recompute_pipeline.side_effect = ProcessingAllowanceUnavailableError(
            "target", "abstract", "spent"
        )
    assert await run((g, s)) == int(mode == "spent")
    out = capsys.readouterr().out
    assert ("new reason" if mode == "spent" else "skipped=1") in out
    if mode in ("busy", "status"):
        s.recompute_pipeline.assert_not_called()


async def test_failure_limit_and_resume(capsys):
    g, s = fake(row("a", status="failed"), row("b"), row("c"), row("d"))
    original = s.recompute_pipeline.side_effect
    seen = []

    async def dispatch(d, **kwargs):
        seen.append(d)
        if d == "b" and seen.count(d) == 1:
            raise SourceFileNotFoundError("b")
        return await original(d, **kwargs)

    s.recompute_pipeline.side_effect = dispatch
    assert await run((g, s), limit=1) == 1
    assert seen == ["b", "c"]
    out = capsys.readouterr().out
    assert "b failed" in out and out.count("c unchanged") == 1
    assert await run((g, s), limit=2) == 0
    assert seen == ["b", "c", "b", "d"]


async def test_report_counts_generations_and_calls(capsys):
    from sage.maintenance.recompute_bulk import CountingProvider

    g, s = fake(row("a"), row("b", status="abstraction_skipped"))
    provider = NS(generate_abstract=AsyncMock(side_effect=[ConnectionError(), "ok"]))
    counter = CountingProvider(provider)

    async def dispatch(d, **kwargs):
        if d == "a":
            with pytest.raises(ConnectionError):
                await counter.generate_abstract("body", 20, None)
            await counter.generate_abstract("body", 20, None)
        return {"status": "recompute_pipeline_started"}

    s.recompute_pipeline.side_effect = dispatch
    assert await run((g, s), counter=counter) == 0
    out = capsys.readouterr().out
    assert "generated=1" in out and "calls=2" in out and "changed=2" in out


@remote
async def test_it_works_without_a_local_tree(mpi_vault, tmp_path, capsys):
    from sage.maintenance.recompute_bulk import recompute_bulk

    s, m, d, path, raw, write = await stored(mpi_vault, tmp_path)
    write(alter(raw))
    await s.graph_store.update_document(d.id, {"adapter_version": "0.0.1"})
    assert (
        await recompute_bulk(
            graph_store=s.graph_store,
            ingestion_service=s.ingestion_service,
            source_types={"docx"},
            apply=True,
            reason="reader",
        )
        == 0
    )
    assert "unchanged=1" in capsys.readouterr().out


async def test_failed_embedding_then_consumed(vault, shipped, tmp_path, capsys, pg_pool):
    from sage.maintenance.recompute_bulk import recompute_bulk

    path = _write_office_file(tmp_path, "sample.docx", "Office")
    d = await vault.ingest("a.docx", path.read_bytes(), SourceType.DOCX)
    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE chunks SET embedding=NULL WHERE document_id=%s", (d,))
    await vault.graph_store.update_document(d, {"pipeline_status": "failed"})
    vault.embedder.embedded.clear()
    _fail_on(vault, "Body of the office probe")

    async def sweep(reason):
        return await recompute_bulk(
            graph_store=vault.graph_store,
            ingestion_service=vault.ingestion,
            source_types={"docx"},
            apply=True,
            reason=reason,
        )

    assert await sweep("upgrade") == 1
    out = capsys.readouterr().out
    assert "embedding_consumed" in out and "new reason" in out and "changed=0" in out
    assert await sweep("recover") == 0
    assert "changed=1" in capsys.readouterr().out


async def test_all_failed_calls_fit_preview_and_same_reason_stops(vault, shipped, tmp_path, capsys):
    from sage.maintenance.recompute_bulk import CountingProvider, recompute_bulk

    path = _write_office_file(tmp_path, "retry.docx", "Reading")
    d = await vault.ingest("retry.docx", path.read_bytes(), SourceType.DOCX)
    await vault.graph_store.update_document(d, {"pipeline_status": "failed"})

    async def unavailable(*args, **kwargs):
        raise ConnectionError("unavailable")

    vault.abstraction.generate_abstract = unavailable
    counter = CountingProvider(vault.abstraction)
    vault.ingestion._abstraction = counter
    kwargs = dict(
        graph_store=vault.graph_store,
        ingestion_service=vault.ingestion,
        source_types={"docx"},
        counter=counter,
        reason="upgrade",
    )
    assert await recompute_bulk(**kwargs) == 0
    maximum = vault.ingestion._abstract_limits()["max_calls"]
    assert f"calls={maximum}" in capsys.readouterr().out
    assert await recompute_bulk(**kwargs, apply=True) == 1
    assert 1 < counter.calls <= maximum
    assert f"calls={counter.calls}" in capsys.readouterr().out
    before = counter.calls
    assert await recompute_bulk(**kwargs, apply=True) == 1
    assert counter.calls == before and "new reason" in capsys.readouterr().out


async def test_stalls_stop_after_two(monkeypatch):
    from sage.maintenance import reabstract_bulk as sweep

    pair = fake(row("a"), row("b"), row("c"))
    pair[1].recompute_pipeline = AsyncMock(return_value={"status": "recompute_pipeline_started"})
    monkeypatch.setattr(sweep, "_wait_for_terminal", AsyncMock(return_value=sweep._WAIT_TIMEOUT))
    assert await run(pair) == 1
    assert pair[1].recompute_pipeline.await_count == 2


async def test_hosted_retry_cap_includes_second_worklist(capsys):
    from sage.maintenance.recompute_bulk import CountingProvider

    g, s = fake(row("a"), row("b"), row("c"))
    counter = CountingProvider(NS(generate_abstract=AsyncMock(return_value="ok")))
    seen = []

    async def dispatch(d, **kwargs):
        if d == "a":
            raise SourceFileNotFoundError("missing")
        seen.append(d)
        g.get_document.side_effect(d).adapter_version = "0.10.0"
        for _ in range(3):
            await counter.generate_abstract("text", 19, None)
        return {"status": "recompute_pipeline_started"}

    s.recompute_pipeline.side_effect = dispatch
    assert await run((g, s), False, limit=1) == 0
    preview = capsys.readouterr().out
    for _ in range(2):
        assert await run((g, s), limit=1, counter=counter) == 1
    assert seen == ["b", "c"] and counter.calls == 6
    assert "Per attempt: abstracts=1 input=123 output=19 calls=3" in preview
    assert "Hosted with retry: abstracts=2 input=246 output=38 calls=6" in preview


async def test_dated_retry_explains_scope(capsys):
    pair = fake(row("old", when=datetime(2020, 1, 1, tzinfo=timezone.utc)))
    d = pair[0].get_document.side_effect("old")

    async def dispatch(*args, **kwargs):
        d.projected_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        d.pipeline_status = "failed"
        return {"status": "recompute_pipeline_started"}

    pair[1].recompute_pipeline.side_effect = dispatch
    assert await run(pair, read_before=date(2025, 1, 1)) == 1
    capsys.readouterr()
    assert await run(pair, read_before=date(2025, 1, 1)) == 0
    out = capsys.readouterr().out
    assert "Selected=0" in out and "preview without the cutoff" in out
    assert await run(pair, False) == 0 and "Selected=1" in capsys.readouterr().out


@pytest.mark.parametrize("new_text", [False, True])
async def test_a_failed_recognition_stays_selected(
    vault, shipped, tmp_path, capsys, monkeypatch, new_text
):
    """A PDF whose unread pages could not be recognized has not had its new reading."""
    from sage.maintenance.recompute_bulk import recompute_bulk
    from sage.source_adapters import pdf_adapter as pdf
    from tests.sage.test_pdf_mixed_pages import mixed

    def fail(*args):
        raise ValueError("recognizer refused")

    monkeypatch.setattr(pdf, "_ocr_and_extract", fail)
    d = await vault.ingest("mixed.pdf", mixed(tmp_path).read_bytes(), SourceType.PDF)
    g = vault.graph_store
    await g.update_document(d, {"adapter_version": "0.9.0"})
    if new_text:
        async with vault.store._pool.connection() as conn:
            await conn.execute("UPDATE chunks SET content='earlier' WHERE document_id=%s", (d,))
    before = await _state(vault, d)

    async def sweep():
        code = await recompute_bulk(
            graph_store=g,
            ingestion_service=vault.ingestion,
            source_types={"pdf"},
            apply=True,
            reason="reader",
            limit=1,
        )
        return code, capsys.readouterr().out

    code, out = await sweep()
    assert code == 1 and "failed=1" in out and "unchanged=0" in out
    assert f"{d} failed text recognition failed" in out
    assert await _state(vault, d) == before
    assert not vault.ingestion.is_processing(d)

    def works(path, limit, pages=None):
        read = pdf._extract_from_bytes(path.read_bytes(), path, limit)
        read.page_texts = [t or "recognized words" for t in read.page_texts]
        return read

    monkeypatch.setattr(pdf, "_ocr_and_extract", works)
    code, out = await sweep()
    assert code == 0 and "Selected=1" in out and "changed=1" in out
    text = "\n".join(c.content for c in await vault.store.get_all_chunks(d))
    assert "recognized words" in text and "typed one" in text


async def test_a_failed_recognition_does_not_use_up_the_cap(capsys):
    g, s = fake(row("a"), row("b"), row("c"))
    original = s.recompute_pipeline.side_effect

    async def dispatch(d, **kwargs):
        if d == "a":
            return {"status": "recognition_failed"}
        return await original(d, **kwargs)

    s.recompute_pipeline.side_effect = dispatch
    assert await run((g, s), limit=1) == 1
    out = capsys.readouterr().out
    assert "a failed text recognition failed" in out and "b unchanged" in out
    assert "Beginning c" not in out


async def test_archived_after_selection_is_left_alone(capsys):
    g, s = fake(row("a"))
    g.get_document = AsyncMock(return_value=row("a", life="archived"))
    assert await run((g, s)) == 0
    s.recompute_pipeline.assert_not_called()
    assert "a skipped terminal lifecycle" in capsys.readouterr().out


async def test_a_type_with_no_reader_is_selected():
    from sage.maintenance.recompute_bulk import select_documents

    g, s = fake(row("a", "9.9.9", kind="docx"))
    assert [d.id for d in await select_documents(g, s, {"docx"})] == ["a"]


async def test_a_kept_abstract_is_not_counted_as_generated(capsys):
    pair = fake(row("a", "0.10.0", issue=SPENT))
    pair[1].recompute_pipeline = AsyncMock(return_value={"status": "recompute_pipeline_started"})
    assert await run(pair) == 1
    assert "generated=0" in capsys.readouterr().out


@pytest.mark.parametrize("path", ["ingest", "recompute", "recovery"])
@pytest.mark.parametrize("finds", [True, False])
async def test_a_reading_stored_without_recognition_is_selected_until_it_works(
    vault, shipped, tmp_path, capsys, monkeypatch, path, finds
):
    """The stored version is current, so only coverage says the pages can be tried again."""
    from sage.maintenance.recompute_bulk import recompute_bulk
    from sage.source_adapters import pdf_adapter as pdf
    from tests.sage.test_pdf_mixed_pages import mixed

    def fail(*args):
        raise ValueError("recognizer refused")

    def works(path, limit, pages=None):
        read = pdf._extract_from_bytes(path.read_bytes(), path, limit)
        if finds:
            read.page_texts = [t or "recognized words" for t in read.page_texts]
        return read

    g, service = vault.graph_store, vault.ingestion

    async def limitations(d):
        doc = await g.get_document(d)
        assert doc.adapter_version == pdf.PdfAdapter.VERSION
        return doc.processing_coverage.projection.limitations

    async def sweep():
        code = await recompute_bulk(
            graph_store=g,
            ingestion_service=service,
            source_types={"pdf"},
            apply=True,
            reason="reader",
        )
        return code, capsys.readouterr().out

    monkeypatch.setattr(pdf, "_ocr_and_extract", fail if path == "ingest" else works)
    d = await vault.ingest("mixed.pdf", mixed(tmp_path).read_bytes(), SourceType.PDF)
    if path != "ingest":
        assert UNRECOGNIZED not in await limitations(d)
        monkeypatch.setattr(pdf, "_ocr_and_extract", fail)
    if path == "recompute":
        await service.recompute_pipeline(d, reprocessing_decision="again")
        await await_pipeline_idle(g, d, service=service)
    elif path == "recovery":
        await service._open_allowances(d, "again")
        await g.update_document(
            d, {"pipeline_status": "projection_complete"}, processing_stage="indexing"
        )
        assert await service.recover_incomplete_documents() == 1
        await await_pipeline_idle(g, d, service=service)
    assert UNRECOGNIZED in await limitations(d)

    code, out = await sweep()
    assert code == 1 and "Selected=1" in out
    assert f"{d} failed text recognition failed" in out

    monkeypatch.setattr(pdf, "_ocr_and_extract", works)
    code, out = await sweep()
    assert code == 0 and "Selected=1" in out and "changed=1" in out
    assert UNRECOGNIZED not in await limitations(d)
    text = "\n".join(c.content for c in await vault.store.get_all_chunks(d))
    assert ("recognized words" in text) is finds and "typed one" in text

    code, out = await sweep()
    assert code == 0 and "Selected=0" in out
