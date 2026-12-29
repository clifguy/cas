"""Storing each paragraph as its own passage, for the document types that ask for it.

One vector stands for a whole passage, so a section covering several subjects is
found poorly for any one of them. A document type can store its paragraphs as
passages instead. The choice is recorded with the passages it made, and only
processing a document again changes it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from sage.adapters.interfaces import Chunk, EmbeddingScopeChangedError
from sage.adapters.stubs import StubEmbeddingProvider
from sage.config import DocTypeEntry
from sage.models.discovery import SelectionConfig
from sage.models.enums import RetrievalMode, SourceType
from sage.models.schemas import DiscoverRequest, IngestRequest, UpdateMetadataRequest
from sage.services.discovery_selection import selection_identity
from sage.services.filename_parser import FilenameParser
from sage.services.metadata import MetadataService
from sage.services.passage_division import divide_projection, divide_sections
from sage.services.passage_split import group_sections, section_text
from sage.services.retrieval import RetrievalService
from sage.services.selective_embedding import paragraphs_were_split, select_passages
from sage.source_adapters.base import HeadingNode, ProjectedPassage, ProjectionResult
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.source_adapters.xlsx_adapter import XlsxAdapter
from scripts.private_evaluation.treatments import divide, parse_treatments
from scripts.reindex_chunks_with_heading_context import reindex_with_services
from tests.helpers.pipeline_wait import await_pipeline_idle
from tests.sage.test_embedding_resend import _recording
from tests.sage.test_processing_allowance import (
    COMPLETE,
    _assert_refused_untouched,
    _assert_unavailable,
    _document,
    _force,
    _ledgers,
    _run,
)
from tests.sage.test_running_abstract_protection import _reproject
from tests.sage.test_text_before_first_heading_migration import _observed
from tests.sage.test_text_before_first_heading_migration import vault as _shared_vault

vault = _shared_vault

TEXT = b"# Guide\n\nFirst subject.\n\nSecond subject.\n"
WHOLE = ["# Guide\n\nFirst subject.\n\nSecond subject."]
SPLIT = ["# Guide\n\n", "First subject.\n\n", "Second subject."]
STORED = {True: SPLIT, False: WHOLE}
DIRECTIONS = pytest.mark.parametrize("splits", [True, False], ids=["to-split", "to-whole"])


class Bytes:
    """Counts a token per byte."""

    def __init__(self, bound=24):
        self.max_input_tokens = bound

    def count_tokens(self, text):
        return len(text.encode())


def _contents(chunks):
    return [chunk.content for chunk in chunks]


def _divided(text, heading="", bound=24, split=True):
    return _contents(
        divide_sections(Bytes(bound), "00000001_a", [(heading, text)], split_paragraphs=split)
    )


# --- Dividing a section ------------------------------------------------------


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_each_paragraph_is_a_passage_with_the_blank_text_beside_it(end):
    gap = end * 2
    text = f"{gap}one{gap}  {gap}two{end}more{end * 3}x{gap}"
    assert _divided(text) == [f"{gap}one{gap}  {gap}", f"two{end}more{end * 3}", f"x{gap}"]
    assert _divided(text, bound=2000, split=False) == [text], "control: it fits whole"


def test_a_paragraph_over_the_limit_is_divided_as_it_is_without_the_setting():
    long = "aaaa bbbb cccc\ndddd eeee ffff gggg"
    pieces = _divided(long, split=False)
    assert len(pieces) == 2, "control: the paragraph does not fit"
    assert _divided(f"hi\n\n{long}\n\nbye") == ["hi\n\n", pieces[0], pieces[1] + "\n\n", "bye"]


def test_a_section_under_a_crowded_heading_stays_whole():
    text = "one\n\ntwo\n\nthree"
    assert _divided(text, heading="h" * 16) == ["one\n\n", "two\n\n", "three"]
    assert _divided(text, heading="h" * 17) == [text]


@pytest.mark.parametrize("text", ["", "\n\n \n\n"])
def test_a_section_without_text_is_still_one_passage(text):
    assert _divided(text) == [text]


def _projection(**kwargs):
    fields = {"text": "", "headings": [], "content_hash": "", "adapter_version": "1", "title": ""}
    return ProjectionResult(**{**fields, **kwargs})


def test_a_projection_keeps_its_headings_and_rejoins():
    headings = [
        HeadingNode(1, "Bay", "Bay", "low\n\nhigh"),
        HeadingNode(2, "Reef", "Bay > Reef", ""),
        HeadingNode(1, "Bay", "Bay", "again"),
    ]
    whole = divide_projection(
        Bytes(200), "00000001_a", _projection(headings=headings, preamble="Dawn\n\nDusk")
    )
    split = divide_projection(
        Bytes(200),
        "00000001_a",
        _projection(headings=headings, preamble="Dawn\n\nDusk", split_paragraphs=True),
    )
    assert [(c.section_index, c.heading_path, c.content) for c in split] == [
        (0, "", "Dawn\n\n"),
        (0, "", "Dusk"),
        (1, "Bay", "# Bay\n\n"),
        (1, "Bay", "low\n\n"),
        (1, "Bay", "high"),
        (2, "Bay > Reef", "## Reef"),
        (3, "Bay", "# Bay\n\n"),
        (3, "Bay", "again"),
    ]
    assert [c.chunk_index for c in split] == list(range(8))
    assert [section_text(g) for g in group_sections(split)] == _contents(whole)


def test_the_split_is_the_one_that_was_evaluated():
    text = (
        "\n\n\r\n\r\nred\n\n\n \n\n"
        + "leaf stem\n" * 9
        + "\r\r"
        + "blue\r\n\r\n"
        + "x" * 90
        + "\n\n"
    )
    [treatment] = parse_treatments(
        [{"name": "p", "kind": "smaller", "allowance": "none", "paragraph_minimum": 0}]
    )
    for heading in ("", "Fern", "h" * 17):
        whole = [Chunk("00000001_a", heading, text, 0, section_index=0)]
        units, _, _ = divide(Bytes(), treatment, whole)
        assert _divided(text, heading) == [unit.text for unit in units]


# --- The recorded identity ---------------------------------------------------


async def test_passages_and_identity_without_the_setting_are_as_they_were(tmp_path):
    """The values were taken from the code as it was before the setting."""
    source = tmp_path / "a.md"
    source.write_bytes(
        b"Opening line.\n\n# Guide\n\nFirst subject.\n\nSecond subject.\r\n\r\n"
        b"Third\nsubject.\n\n\n## Part\n\nLast.\n"
    )
    projection = await MarkdownAdapter().project(source)
    projection.adapter_version = "1"
    provider = StubEmbeddingProvider()

    def made():
        chunks = divide_projection(provider, "00000001_doc", projection)
        selection = select_passages(
            chunks, projection, provider, "sha256:" + "1" * 64, title="Guide"
        )
        return [(c.section_index, c.heading_path, c.content) for c in chunks], selection.identity

    passages, identity = made()
    assert passages == [
        (0, "", "Opening line."),
        (1, "Guide", "# Guide\n\nFirst subject.\n\nSecond subject.\r\n\r\nThird\nsubject."),
        (2, "Guide > Part", "## Part\n\nLast."),
    ]
    assert hashlib.sha256(identity.model_dump_json().encode()).hexdigest() == (
        "20c2c759cd3393185b0c3fceb01ed5dfb1df7e1c0503f6082a5da8a27fcd2db1"
    )
    projection.split_paragraphs = True
    _, split = made()
    assert split.configuration == {**identity.configuration, "split_paragraphs": True}


def test_the_choice_survives_a_configuration_too_large_to_record():
    def recorded(split):
        return selection_identity(
            source_hash="1" * 64,
            adapter_version="1",
            tokenizer_identity="t",
            config=SelectionConfig(),
            adapter_configuration={"note": "n" * 5000},
            split_paragraphs=split,
        ).processing_identity()

    assert recorded(True).configuration["effective_configuration_omitted"] is True
    assert recorded(True).configuration["split_paragraphs"] is True
    assert "split_paragraphs" not in recorded(False).configuration


def test_the_setting_is_published_as_it_is_read():
    schema = json.loads(Path("docs/fs/sage/document_types.schema.json").read_text())
    published = schema["properties"]["doc_types"]["items"]["properties"]["split_paragraphs"]
    field = DocTypeEntry.model_fields["split_paragraphs"]
    assert published == {"type": "boolean", "description": field.description, "default": False}
    assert DocTypeEntry(value="note", label="Note").split_paragraphs is False


# --- Whole documents ---------------------------------------------------------


@pytest.fixture(autouse=True)
def shipped(request, monkeypatch):
    if "vault" not in request.fixturenames:
        return
    made = request.getfixturevalue("vault")

    async def no_backoff(_seconds):
        return None

    made.ship_adapters()
    made.ingestion._adapters[SourceType.XLSX] = XlsxAdapter()
    monkeypatch.setattr(made.ingestion, "_sleep_for_backoff", no_backoff)
    made.config.document_types.doc_types.append(DocTypeEntry(value="misc", label="Misc"))


def _set(vault, splits, *doc_types):
    for entry in vault.config.document_types.doc_types:
        if entry.value in (doc_types or ("note",)):
            entry.split_paragraphs = splits


async def _add(vault, name="a.md", text=TEXT, doc_type="note", **fields):
    (vault.root / "sources" / name).write_bytes(text)
    if doc_type:
        fields["metadata"] = {"doc_type": doc_type}
    fields.setdefault("source_type", SourceType.MARKDOWN)
    result = await vault.ingestion.ingest(IngestRequest(source=name, **fields))
    await await_pipeline_idle(vault.graph_store, result.document.id, service=vault.ingestion)
    return result.document.id


async def _stored(vault, document_id):
    return _contents(await vault.store.get_all_chunks(document_id))


async def _recorded(vault, document_id):
    return paragraphs_were_split((await _document(vault, document_id)).processing_coverage)


async def _retype(vault, document_id, doc_type):
    service = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)
    await service._update_metadata(document_id, UpdateMetadataRequest(doc_type=doc_type))


def _recompute(vault, reason=None):
    async def operation(document_id):
        await vault.ingestion.recompute_pipeline(document_id, reprocessing_decision=reason)

    return operation


@pytest.mark.parametrize("route", ["supplied", "filename", "inherited", "default"])
async def test_the_type_a_document_ends_up_with_decides(vault, route):
    decides = "misc" if route == "default" else "note"
    if route == "filename":
        vault.ingestion._filename_parser = FilenameParser(
            {
                "filename_extraction": {
                    "pattern": "{code}_{title}",
                    "separator": "_",
                    "segment_fields": {"code": "doc_code", "title": "title"},
                    "known_code_patterns": ["^NB$"],
                    "code_to_doc_type": [{"code": "NB", "doc_type": "note"}],
                }
            }
        )
    for splits in (True, False):
        _set(vault, splits, decides)
        # Every other type disagrees, so taking the wrong one shows.
        _set(vault, not splits, *({"note", "memo", "misc"} - {decides}))
        body = TEXT + f"\nCase {splits}.\n".encode()
        name = f"{'NB_' if route == 'filename' else ''}{'on' if splits else 'off'}.md"
        fields = {
            "doc_type": "note" if route == "supplied" else None,
            "needs_review": route == "filename",
        }
        if route == "inherited":
            fields["predecessor_id"] = await _add(vault, "old-" + name, body + b"\nOld.\n")
        document_id = await _add(vault, name, body, **fields)
        assert (await _document(vault, document_id)).doc_type == decides
        assert len(await _stored(vault, document_id)) == (4 if splits else 1)
        assert await _recorded(vault, document_id) is splits


async def test_reads_are_the_same_either_way(vault):
    text = b"Lead.\n\nMore.\n\n" + TEXT
    text += b"\n## Part\n\nA.\n\n\nB.\r\n\r\nC.\n\n# Guide\n\nD.\n\nE.\n"
    read = {}
    for splits in (True, False):
        _set(vault, splits)
        document_id = await _add(vault, f"{splits}.md", text + f"\n{splits}\n".encode())
        chunks = await vault.store.get_all_chunks(document_id)
        utilities = vault.utilities()
        projected = (await utilities.read_projection(document_id)).projection_text
        headings = await vault.store.get_heading_paths(document_id)
        retrieval = _retrieval(vault)
        sections = {}
        for heading in headings:
            found = await retrieval.discover(
                DiscoverRequest(
                    mode=RetrievalMode.DETERMINISTIC, document_id=document_id, heading_path=heading
                )
            )
            section = await utilities.read_section(document_id, heading)
            sections[heading] = (section.section_text, [r.chunk_content for r in found.results])
        listed = (await utilities.list_headings(document_id)).headings
        # The bytes must differ, so each document names its case once.
        shown = repr([projected, headings, listed, sections]).replace(str(splits), "")
        read[splits] = len(chunks), shown
    assert (read[True][0], read[False][0]) == (13, 4)
    assert read[True][1] == read[False][1]


async def test_spreadsheet_passages_are_the_same_either_way(vault, tmp_path):
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["Bird", "Notes"])
    book.active.append(["Wren", "Small.\n\nLoud."])
    book.save(tmp_path / "a.xlsx")
    data = (tmp_path / "a.xlsx").read_bytes()
    document_id = await _add(vault, "a.xlsx", data, source_type=SourceType.XLSX)
    before = await vault.store.get_all_chunks(document_id)
    assert any(chunk.keyword_content is not None for chunk in before)
    identity = (await _document(vault, document_id)).processing_coverage.projection.identity
    _set(vault, True)
    refusal, doc, state = await _run(vault, _recompute(vault), document_id)
    assert (refusal, state) == (None, COMPLETE), "the setting asked for a decision"
    assert await vault.store.get_all_chunks(document_id) == before
    assert doc.processing_coverage.projection.identity == identity


async def test_a_recording_needs_no_decision(vault):
    document_id = await _recording(vault)
    assert (await _document(vault, document_id)).doc_type == "misc"
    _set(vault, True, "misc")
    refusal, _, _ = await _run(vault, _recompute(vault), document_id)
    assert refusal is None
    assert await _recorded(vault, document_id) is False


def test_passages_an_adapter_supplies_are_never_split():
    supplied = _projection(
        passages=[ProjectedPassage("Row", "a\n\nb", "a\n\nb", 0)], split_paragraphs=True
    )
    assert _contents(divide_projection(Bytes(), "00000001_a", supplied)) == ["a\n\nb"]


# --- Changing the setting or the type ----------------------------------------


@DIRECTIONS
@pytest.mark.parametrize("change", ["setting", "type"])
async def test_a_change_waits_for_a_recompute_with_a_decision(vault, change, splits):
    _set(vault, not splits, "note")
    _set(vault, splits, "memo")
    document_id = await _add(vault)
    if change == "setting":
        _set(vault, splits, "note")
    else:
        await _retype(vault, document_id, "memo")
    assert await _stored(vault, document_id) == STORED[not splits]

    refusal = await _assert_refused_untouched(vault, _recompute(vault), document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")
    refusal, _, state = await _run(vault, _recompute(vault, "split differently"), document_id)
    assert (refusal, state) == (None, COMPLETE)
    assert await _stored(vault, document_id) == STORED[splits]
    assert await _recorded(vault, document_id) is splits
    # The allowance is the new split's own.
    assert (await _run(vault, _recompute(vault), document_id))[0] is None


@DIRECTIONS
async def test_recompute_if_changed_sees_a_changed_setting(vault, splits):
    _set(vault, not splits)
    document_id = await _add(vault)
    recompute = vault.ingestion.recompute_pipeline
    assert (await recompute(document_id, only_if_changed=True))["status"] == "unchanged"
    _set(vault, splits)
    await recompute(document_id, only_if_changed=True, reprocessing_decision="split differently")
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    assert await _stored(vault, document_id) == STORED[splits]


@DIRECTIONS
async def test_a_forced_reingest_to_a_type_that_splits_differently_is_a_decision(
    vault, pg_pool, splits
):
    _set(vault, not splits, "note")
    _set(vault, splits, "memo")
    document_id = await _add(vault)
    _, before = await _ledgers(pg_pool, document_id)
    refusal, doc, state = await _run(
        vault, _force(vault, metadata={"doc_type": "memo"}), document_id
    )
    assert (refusal, state, doc.doc_type) == (None, COMPLETE, "memo")
    assert await _stored(vault, document_id) == STORED[splits]
    _, after = await _ledgers(pg_pool, document_id)
    assert after["authorization"]["previous_identity"] == before["identity"]


async def test_a_forced_reingest_to_a_type_that_splits_alike_opens_nothing(vault, pg_pool):
    document_id = await _add(vault)
    refusal, doc, _ = await _run(vault, _force(vault, metadata={"doc_type": "memo"}), document_id)
    assert (refusal, doc.doc_type) == (None, "memo")
    assert not any(ledger.get("authorization") for ledger in await _ledgers(pg_pool, document_id))


@DIRECTIONS
async def test_a_forced_reingest_under_a_changed_setting_is_refused(vault, splits):
    _set(vault, not splits)
    document_id = await _add(vault)
    _set(vault, splits)
    refusal = await _assert_refused_untouched(vault, _force(vault), document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")
    assert "recompute_pipeline" in refusal.message


async def test_a_type_given_during_a_forced_reingest_is_the_one_judged(vault, monkeypatch):
    _set(vault, True, "memo")
    document_id = await _add(vault)
    check, edits = vault.ingestion._refuse_uncovered_indexing, ["memo"]

    async def checked(*args, **kwargs):
        await check(*args, **kwargs)
        if edits:
            await _retype(vault, document_id, edits.pop())

    monkeypatch.setattr(vault.ingestion, "_refuse_uncovered_indexing", checked)
    refusal, doc, _ = await _run(vault, _force(vault), document_id)
    _assert_unavailable(refusal, document_id, "embedding", "changed")
    assert (doc.doc_type, edits) == ("memo", [])
    assert await _stored(vault, document_id) == WHOLE


@DIRECTIONS
@pytest.mark.parametrize("work", ["ingest", "recompute"])
async def test_a_change_does_not_reach_queued_work(vault, monkeypatch, splits, work):
    _set(vault, splits, "note")
    _set(vault, not splits, "memo")
    if work == "recompute":
        document_id = await _add(vault)
    held, stages = asyncio.Event(), vault.ingestion._execute_pipeline_stages

    async def waiting(*args):
        await held.wait()
        await stages(*args)

    monkeypatch.setattr(vault.ingestion, "_execute_pipeline_stages", waiting)
    if work == "ingest":
        (vault.root / "sources" / "a.md").write_bytes(TEXT)
        document_id = (
            await vault.ingestion.ingest(
                IngestRequest(
                    source="a.md", source_type=SourceType.MARKDOWN, metadata={"doc_type": "note"}
                ),
                wait_for_pipeline=False,
            )
        ).document.id
    else:
        await vault.ingestion.recompute_pipeline(document_id)
    await _retype(vault, document_id, "memo")
    _set(vault, not splits, "note")
    held.set()
    doc = await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    assert (doc.pipeline_status, doc.doc_type) == ("abstraction_complete", "memo")
    assert await _stored(vault, document_id) == STORED[splits]
    assert await _recorded(vault, document_id) is splits


# --- Work that keeps a document's own split ----------------------------------


async def _pair(vault, text=TEXT):
    """One document stored split and one whole, with the setting then swapped."""
    made = {}
    for splits, doc_type in ((True, "note"), (False, "memo")):
        _set(vault, splits, doc_type)
        made[splits] = await _add(vault, f"{doc_type}.md", text + doc_type.encode(), doc_type)
    _set(vault, False, "note")
    _set(vault, True, "memo")
    return made


async def test_dividing_over_the_limit_keeps_each_split(vault):
    text = b"# Guide\n\nRed.\n\nBlue.\n\n" + b"word " * 60 + b"\n\n"
    made = await _pair(vault, text)
    before = {splits: len(await _stored(vault, key)) for splits, key in made.items()}
    assert before == {True: 5, False: 1}
    vault.embedder._max_input_tokens = 200
    assert await vault.ingestion.divide_passages_over_input_bound(reprocessing_decision="op") == 2
    split, whole = [await _stored(vault, made[splits]) for splits in (True, False)]
    assert split[:3] == ["# Guide\n\n", "Red.\n\n", "Blue.\n\n"]
    assert whole[0].startswith("# Guide\n\nRed.\n\nBlue.")
    for splits, key in made.items():
        assert await _recorded(vault, key) is splits


async def test_storing_the_opening_text_keeps_each_split(vault):
    adapter = _observed(MarkdownAdapter, withhold=True)
    current = vault.ingestion._adapters[SourceType.MARKDOWN]
    vault.ingestion._adapters[SourceType.MARKDOWN] = adapter
    made = await _pair(vault, b"Dawn.\n\nDusk.\n\n# Guide\n\nRed.\n\nBlue.\n\n")
    vault.ingestion._adapters[SourceType.MARKDOWN] = current
    done, skipped = await vault.ingestion.store_text_before_first_heading(
        reprocessing_decision="op"
    )
    assert (done, skipped) == (2, [])
    assert (await _stored(vault, made[True]))[:4] == [
        "Dawn.\n\n",
        "Dusk.",
        "# Guide\n\n",
        "Red.\n\n",
    ]
    assert (await _stored(vault, made[False]))[0] == "Dawn.\n\nDusk."
    for splits, key in made.items():
        assert await _recorded(vault, key) is splits


async def test_the_reindex_script_keeps_each_split(vault):
    made = await _pair(vault)
    before = {key: await _document(vault, key) for key in made.values()}
    vault.store.writes = 0
    failed = await reindex_with_services(
        graph=vault.graph_store,
        store=vault.store,
        embedder=vault.embedder,
        configuration_for=vault.ingestion.passage_configuration,
        execute=True,
        batch_size=10,
    )
    assert (failed, vault.store.writes) == (0, 0), "each is already as its record says"
    for splits, key in made.items():
        assert await _document(vault, key) == before[key]
        assert await _recorded(vault, key) is splits


async def test_the_reprojection_script_keeps_each_split(vault):
    made = await _pair(vault)
    before = {key: await _stored(vault, key) for key in made.values()}
    assert await _reproject(vault) == (2, 0, 0)
    for splits, key in made.items():
        assert await _stored(vault, key) == before[key]
        assert await _recorded(vault, key) is splits


async def test_comparing_with_a_new_projection_uses_each_split(vault):
    for key in (await _pair(vault)).values():
        doc = await _document(vault, key)
        projection = await vault.ingestion._adapters[SourceType.MARKDOWN].project(
            vault.root / "sources" / doc.source_path
        )
        assert await vault.ingestion.compare_passages(key, projection) == "same"


async def _interrupt(vault, document_id, *, lost_vector):
    """Leave a finished document as a stopped server would have."""
    status, stage = (
        ("abstraction_in_progress", "abstraction")
        if lost_vector
        else ("indexing_in_progress", "indexing")
    )
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET pipeline_status = %s, processing_resume_stage = %s WHERE id = %s",
            (status, stage, document_id),
        )
        if lost_vector:
            await conn.execute(
                "UPDATE chunks SET embedding = NULL WHERE document_id = %s", (document_id,)
            )
            await conn.execute(
                "UPDATE documents SET processing_coverage = jsonb_set(processing_coverage, "
                "'{passage_embeddings,limitations}', '[\"embedding_failed\"]') WHERE id = %s",
                (document_id,),
            )


@pytest.mark.parametrize("lost_vector", [True, False], ids=["lost-vector", "indexing"])
async def test_recovery_keeps_each_split(vault, lost_vector):
    made = await _pair(vault)
    before = {key: await _stored(vault, key) for key in made.values()}
    for key in made.values():
        await _interrupt(vault, key, lost_vector=lost_vector)
    vault.embedder.embedded.clear()
    assert await vault.ingestion.recover_incomplete_documents() == 2
    for splits, key in made.items():
        doc = await await_pipeline_idle(vault.graph_store, key, service=vault.ingestion)
        assert (doc.pipeline_status, doc.pipeline_error) == COMPLETE
        assert await _stored(vault, key) == before[key]
        assert await _recorded(vault, key) is splits
        chunks = await vault.store.get_all_chunks(key)
        vectors = await vault.store.read_embedding_vectors(key, list(range(len(chunks))))
        assert len(vectors) == len(chunks)


@DIRECTIONS
async def test_a_lost_vector_does_not_apply_a_decision_waiting_for_a_recompute(vault, splits):
    """The allowance is open to either split, so only the recorded one can settle it."""
    _set(vault, not splits)
    document_id = await _add(vault)
    await vault.store.authorize_reprocessing(document_id, None, "a fresh allowance")
    _set(vault, splits)
    await _interrupt(vault, document_id, lost_vector=True)
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    assert await _stored(vault, document_id) == STORED[not splits]


@DIRECTIONS
async def test_an_interrupted_recompute_resumes_with_the_split_it_was_opened_for(
    vault, monkeypatch, splits
):
    _set(vault, not splits)
    document_id = await _add(vault)
    _set(vault, splits)

    async def stopped(*_args):
        await asyncio.Future()

    with monkeypatch.context() as patch:
        patch.setattr(vault.ingestion, "_execute_pipeline_stages", stopped)
        await vault.ingestion.recompute_pipeline(document_id, reprocessing_decision="split")
        await asyncio.sleep(0)
        await vault.ingestion.stop_worker()
    assert await _stored(vault, document_id) == STORED[not splits], "control: not yet applied"
    assert await vault.ingestion.recover_incomplete_documents() == 1
    await await_pipeline_idle(vault.graph_store, document_id, service=vault.ingestion)
    assert await _stored(vault, document_id) == STORED[splits]


async def test_recovery_that_neither_split_covers_changes_nothing(vault, monkeypatch):
    _set(vault, True)
    document_id = await _add(vault)
    _set(vault, False)
    adapter = type(vault.ingestion.registered_adapters[SourceType.MARKDOWN])
    monkeypatch.setattr(adapter, "VERSION", "99.0.0")
    with pytest.raises(EmbeddingScopeChangedError):
        await vault.ingestion._reproject_from_source(document_id)
    assert await _stored(vault, document_id) == SPLIT


# --- What the allowance leaves out -------------------------------------------


async def test_paragraphs_left_without_vectors_are_reported(vault):
    text = b"\n\n".join(b"Subject number %d." % n for n in range(12))
    vault.config.adapter_defaults = {"markdown": {"discovery_selection": {"max_excerpts": 5}}}
    whole = (await _document(vault, await _add(vault, "whole.md", text))).processing_coverage
    assert whole.passage_embeddings.scope == "complete", "control: one passage is embedded"
    _set(vault, True)
    document_id = await _add(vault, "split.md", text + b"\n\nLast.")
    coverage = (await _document(vault, document_id)).processing_coverage.passage_embeddings
    assert coverage.scope == "limited"
    assert "selection_budget" in coverage.limitations
    [count] = coverage.counts
    # One of the five inputs is the title.
    assert (count.represented, count.observed, count.total) == (4, 13, 13)
    for n in range(12):
        found = await _keyword(vault, f'"number {n}"')
        assert document_id in found


def _retrieval(vault):
    return RetrievalService(vault.graph_store, vault.store, vault.embedder, vault.config)


async def _keyword(vault, query):
    response = await _retrieval(vault).discover(
        DiscoverRequest(query=query, mode=RetrievalMode.KEYWORD)
    )
    return {row.document.id for row in response.results}
