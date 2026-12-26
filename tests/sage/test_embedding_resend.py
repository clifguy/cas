"""An embedding input whose vector was lost is sent again by the next run.

An input is debited before the embedder is called, so an interruption can spend
it without storing its vector. A later processing run may send it once more, and
is charged for it from the same allowance (CAS-ADR-059).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import hashlib
import re

import pytest

from sage.adapters.stubs import StubContentStore
from sage.models.enums import PipelineStatus, SourceType
from sage.models.schemas import IngestRequest, UpdateMetadataRequest
from sage.services import selective_embedding
from sage.services.discovery_selection import select_discovery
from sage.services.metadata import MetadataService
from sage.services.passage_split import embedding_input
from sage.services.selective_embedding import reindex_passages
from sage.source_adapters.audio_video_adapter import AudioAdapter
from sage.source_adapters.base import ProjectionResult
from sage.utils.text_normalization import expand_for_index
from scripts.reindex_chunks_with_heading_context import reindex_with_services
from tests.helpers.pipeline_wait import TERMINAL_PIPELINE_STATES, await_pipeline_idle
from tests.sage.test_text_before_first_heading_migration import vault as _shared_vault

pytestmark = pytest.mark.asyncio

vault = _shared_vault

BODY = b"# Guide\n\nGuide body.\n\n## Part\n\nPart saffron.\n"
TITLE_GAP = "document_title_not_embedded"
UNCERTAIN = "embedding_prior_uncertain_work"


@pytest.fixture(autouse=True)
async def shipped(vault, monkeypatch):
    async def no_backoff(_seconds):
        return None

    vault.ship_adapters()
    monkeypatch.setattr(vault.ingestion, "_sleep_for_backoff", no_backoff)
    yield
    # A call a failing test left held would otherwise outlive the store.
    await vault.ingestion.stop_worker()


async def _queue(vault, body=BODY, *, inline=False):
    (vault.root / "sources" / "a.md").write_bytes(body)
    request = IngestRequest(source="a.md", source_type=SourceType.MARKDOWN)
    return (await vault.ingestion.ingest(request, wait_for_pipeline=inline)).document.id


async def _idle(vault, document_id):
    accept = TERMINAL_PIPELINE_STATES | {"abstraction_interrupted"}
    return await await_pipeline_idle(
        vault.graph_store, document_id, service=vault.ingestion, accept=accept
    )


async def _recompute(vault, document_id, reason=None):
    """Run the pipeline again and return the inputs it embedded."""
    vault.embedder.embedded.clear()
    await vault.ingestion.recompute_pipeline(document_id, reprocessing_decision=reason)
    await _idle(vault, document_id)
    return list(vault.embedder.embedded)


async def _vectors(vault, document_id):
    chunks = await vault.store.get_all_chunks(document_id)
    stored = await vault.store.read_embedding_vectors(document_id, list(range(len(chunks))))
    return len(stored), len(chunks)


async def _row(vault, sql, document_id):
    async with vault.store._pool.connection() as conn:
        return await (await conn.execute(sql, (document_id,))).fetchone()


async def _title_embedded(vault, document_id):
    row = await _row(
        vault,
        "SELECT embedding IS NOT NULL AND authored_embedding FROM document_surface "
        "WHERE document_id = %s",
        document_id,
    )
    return row[0]


async def _ledger(vault, document_id):
    return (
        await _row(vault, "SELECT embedding_accounting FROM documents WHERE id = %s", document_id)
    )[0]


async def _gaps(vault, document_id):
    doc = await vault.graph_store.get_document(document_id)
    return doc.processing_coverage.passage_embeddings.limitations


async def _retitle(vault, document_id, title):
    service = MetadataService(vault.graph_store, vault.ingestion._locks, vault.config, vault.store)
    await service._update_metadata(document_id, UpdateMetadataRequest(title=title))


def _limit(vault, **selection):
    vault.config.adapter_defaults = {"markdown": {"discovery_selection": selection}}


def _fail_on(vault, wanted, error=ConnectionError("embedder unavailable")):
    """Fail the first embedder call that carries ``wanted``."""

    async def during():
        if any(wanted in text for text in vault.embedder.embedded):
            vault.embedder.during_embed = None
            raise error

    vault.embedder.during_embed = during


# --- The ledger --------------------------------------------------------------


@pytest.fixture(params=["postgres", "stub"])
async def ledger(request, vault):
    """An admission bound to one document, over either store."""
    document_id = await vault.ingest("a.md", BODY, SourceType.MARKDOWN)
    await _idle(vault, document_id)
    package = await vault.store.read_abstraction_evidence(document_id)
    identity = package.identity.processing_identity()
    store = vault.store
    if request.param == "stub":
        store = StubContentStore()
        store.bind_processing_store(vault.graph_store)
        store._processing_delegate = None
    else:
        async with store._pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET embedding_accounting = NULL WHERE id = %s", (document_id,)
            )

    class Ledger:
        async def run(self):
            """Begin the next processing run."""
            self.attempt = await vault.store.begin_processing_attempt(document_id)
            return self.attempt

        async def admit(self, text, tokens=1, *, attempt=None, **limits):
            limits = {"max_inputs": 4, "max_tokens": 10, **limits}
            return await store.admit_embedding(
                document_id, attempt or self.attempt, identity, text, tokens, **limits
            )

        async def foresee(self, *inputs, **limits):
            """What the next run would be told for each input, on its own."""
            limits = {"max_inputs": 4, "max_tokens": 10, **limits}
            scope = identity.model_copy(update=limits.pop("scope", {}))
            target = limits.pop("document", document_id)
            return await store.embedding_admission(target, scope, list(inputs), **limits)

        async def legacy(self, inputs, tokens):
            """Replace the ledger by one written before sends were recorded."""
            from sage.models.coverage import canonical_configuration_hash

            old = {
                "identity": canonical_configuration_hash(identity.model_dump(mode="json")),
                "source": identity.source_hash,
                "inputs": {hashlib.sha256(k.encode()).hexdigest(): v for k, v in inputs.items()},
                "tokens": tokens,
                "max_inputs": 4,
                "max_tokens": 10,
                "authorization": None,
            }
            if store is not vault.store:
                store._embedding_accounting[document_id] = old
                return
            from psycopg.types.json import Jsonb

            async with store._pool.connection() as conn:
                await conn.execute(
                    "UPDATE documents SET embedding_accounting = %s WHERE id = %s",
                    (Jsonb(old), document_id),
                )

        async def read(self):
            if store is not vault.store:
                return store._embedding_accounting[document_id]
            return await _ledger(vault, document_id)

    bound = Ledger()
    await bound.run()
    return bound


async def test_an_input_is_sent_once_in_a_run_and_again_in_the_next(ledger):
    assert await ledger.admit("a", 3) == "admitted"
    assert await ledger.admit("a", 3) == "consumed"
    first = ledger.attempt
    await ledger.run()
    assert await ledger.admit("a", 3, attempt=first) == "stale"
    assert await ledger.admit("a", 3) == "admitted"
    assert await ledger.admit("a", 3) == "consumed"
    stored = await ledger.read()
    assert stored["tokens"] == sum(stored["inputs"].values()) == 6


async def test_sending_again_stays_within_the_token_limit(ledger):
    assert await ledger.admit("a", 6) == "admitted"
    await ledger.run()
    assert await ledger.admit("a", 6) == "limited"
    assert await ledger.admit("b", 4) == "admitted"
    await ledger.run()
    assert await ledger.admit("b", 1) == "limited"


async def test_sending_again_stays_within_the_input_limit(ledger):
    for _ in range(4):
        assert await ledger.admit("a", 0) == "admitted"
        await ledger.run()
    assert await ledger.admit("a", 0) == "limited"
    assert await ledger.admit("b", 0) == "limited"


async def test_a_reserve_is_kept_from_one_caller_and_not_another(ledger):
    kept = {"reserved_inputs": 1, "reserved_tokens": 2}
    assert await ledger.admit("a", 9, **kept) == "limited"
    assert await ledger.admit("a", 8, **kept) == "admitted"
    assert await ledger.admit("b", 1, **kept) == "limited"
    assert await ledger.admit("b", 1) == "admitted"
    assert await ledger.admit("c", 0) == "admitted"
    assert await ledger.admit("d", 0, **kept) == "limited"
    assert await ledger.admit("d", 0) == "admitted"


async def test_a_ledger_from_before_sends_were_recorded_counts_each_input_once(ledger):
    await ledger.legacy({"a": 2, "b": 2, "c": 2}, 6)
    assert await ledger.admit("a", 2) == "admitted"
    assert await ledger.admit("a", 2) == "consumed"
    assert await ledger.admit("d", 0) == "limited", "four of four inputs were sent"
    stored = await ledger.read()
    assert stored["tokens"] == sum(stored["inputs"].values()) == 8
    assert len(stored["inputs"]) == 3


async def test_the_foreseen_answer_is_the_admission_without_the_charge(ledger):
    kept = {"reserved_inputs": 1, "reserved_tokens": 2}
    steps = [("a", 5, {}), ("a", 3, {}), ("b", 1, kept), ("b", 1, {}), ("c", 9, {}), ("c", 0, {})]
    answers = []
    for text, tokens, limits in steps:
        before = await _stored_ledger(ledger)
        foreseen = await ledger.foresee((text, tokens), **limits)
        assert foreseen == await ledger.foresee((text, tokens), **limits), "asking must not spend"
        assert await _stored_ledger(ledger) == before
        await ledger.run()
        answers.append(await ledger.admit(text, tokens, **limits))
        assert foreseen == answers[-1:]
    assert answers == ["admitted", "admitted", "limited", "admitted", "limited", "admitted"]


async def test_inputs_are_foreseen_each_on_its_own(ledger):
    assert await ledger.admit("a", 4) == "admitted"
    asked = await ledger.foresee(("a", 6), ("b", 6), ("c", 7))
    assert asked == ["admitted", "admitted", "limited"], "one answer does not use up another's room"
    assert await ledger.foresee() == []
    assert await ledger.foresee(("a", 1), max_inputs=5) == ["scope_changed"]


async def test_nothing_is_foreseen_for_another_source_or_a_missing_document(ledger):
    asked = [("a", 1), ("b", 99)]
    assert await ledger.foresee(*asked) == ["admitted", "limited"], "control"
    other = {"source_hash": "sha256:" + "0" * 64}
    assert await ledger.foresee(*asked, scope=other) == ["scope_changed"] * 2
    assert await ledger.foresee(*asked, document="missing") == ["stale"] * 2


async def _stored_ledger(ledger):
    try:
        return copy.deepcopy(await ledger.read())
    except KeyError:
        return None


# --- Healing -----------------------------------------------------------------


async def test_a_restart_during_embedding_loses_no_vectors(vault):
    entered = asyncio.Event()

    async def held():
        if any("Part saffron" in text for text in vault.embedder.embedded):
            entered.set()
            await asyncio.Future()

    vault.embedder.during_embed = held
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    await vault.ingestion.stop_worker()
    assert await _vectors(vault, document_id) == (0, 2), "control: the restart lost the vectors"
    vault.embedder.during_embed = None
    await vault.ingestion.recover_incomplete_documents()
    await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (2, 2)
    assert UNCERTAIN not in await _gaps(vault, document_id)


async def test_a_title_edit_during_embedding_loses_no_vectors(vault):
    async def during():
        if not any("Part saffron" in text for text in vault.embedder.embedded):
            return
        vault.embedder.during_embed = None
        [doc] = await vault.graph_store.list_all_documents()
        await _retitle(vault, doc.id, "Beta")

    vault.embedder.during_embed = during
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert vault.embedder.during_embed is None, "control: the edit must land during the call"
    await vault.ingestion.recover_incomplete_documents()
    await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (2, 2)
    assert await _title_embedded(vault, document_id)


async def test_one_embedder_failure_is_healed_by_a_recompute(vault):
    _fail_on(vault, "Part saffron")
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert await _vectors(vault, document_id) == (0, 2), "control: the failure lost the vectors"
    assert UNCERTAIN in await _gaps(vault, document_id)
    before = await _ledger(vault, document_id)
    assert len(await _recompute(vault, document_id)) == 2
    assert await _vectors(vault, document_id) == (2, 2)
    coverage = (await vault.graph_store.get_document(document_id)).processing_coverage
    assert coverage.passage_embeddings.scope == "complete"
    assert coverage.passage_embeddings.limitations == []
    after = await _ledger(vault, document_id)
    assert after["inputs"].keys() == before["inputs"].keys()
    assert after["tokens"] == sum(after["inputs"].values()) > before["tokens"]
    assert await _recompute(vault, document_id) == []


async def test_a_spent_allowance_is_healed_only_with_a_reason(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE chunks SET embedding = NULL WHERE document_id = %s AND chunk_index = 1",
            (document_id,),
        )
        await conn.execute(
            "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting, "
            "'{tokens}', embedding_accounting->'max_tokens') WHERE id = %s",
            (document_id,),
        )
    assert await _recompute(vault, document_id) == []
    assert await _vectors(vault, document_id) == (1, 2)
    assert "embedding_limited" in await _gaps(vault, document_id)
    [sent] = await _recompute(vault, document_id, "restore the lost vectors")
    assert "Part saffron" in sent
    assert await _vectors(vault, document_id) == (2, 2)


async def test_control_an_unchanged_recompute_embeds_nothing(vault):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert await _recompute(vault, document_id) == []
    assert await _recompute(vault, document_id, "a reason sends nothing that is present") == []


# --- Documents that fill the allowance ----------------------------------------

ALLOWANCE = 8192
RESERVE = ALLOWANCE // 32


def _sections(**tokens):
    """A Markdown body whose passages cost what is asked for, in this order."""
    parts = []
    for heading, cost in tokens.items():
        # The input is the heading path, a blank line and the passage, which
        # opens with its heading line. The test embedder counts bytes.
        fixed = len(f"{heading}\n\n# {heading}\n\n")
        words = f"{heading} body " * 900
        parts.append(f"# {heading}\n\n{words[: cost - fixed - 1]}.\n\n")
    return "".join(parts).encode()


async def _costs(vault, document_id):
    chunks = await vault.store.get_all_chunks(document_id)
    return {
        c.heading_path: vault.embedder.count_tokens(
            embedding_input(c.heading_path, c.authored_content)
        )
        for c in chunks
    }


async def _embedded_headings(vault, document_id):
    chunks = await vault.store.get_all_chunks(document_id)
    stored = await vault.store.read_embedding_vectors(document_id, list(range(len(chunks))))
    return [chunks[i].heading_path for i in sorted(stored)]


async def _reindex(vault, capfd):
    """Run the command; return how its one document ended and what was embedded."""
    vault.embedder.embedded.clear()
    capfd.readouterr()
    status = await reindex_with_services(
        graph=vault.graph_store,
        store=vault.store,
        embedder=vault.embedder,
        configuration_for=vault.ingestion.passage_configuration,
        execute=True,
        batch_size=8,
    )
    out = capfd.readouterr().out
    assert status == 0, out
    counts = re.search(
        r"Done\. (\d+) document\(s\) re-indexed, (\d+) unchanged, (\d+) skipped", out
    )
    ended = {("1", "0", "0"): "updated", ("0", "1", "0"): "unchanged"}[counts.groups()]
    return ended, list(vault.embedder.embedded)


async def _state(vault, document_id):
    """Everything a run that changes nothing must leave alone."""
    row = await _row(
        vault,
        "SELECT to_jsonb(d) - 'embedding_accounting', embedding_accounting "
        "FROM documents d WHERE id = %s",
        document_id,
    )
    return row, vault.store.writes, await _embedded_headings(vault, document_id)


async def _assert_settled(vault, document_id, capfd):
    before = await _state(vault, document_id)
    assert await _reindex(vault, capfd) == ("unchanged", [])
    assert await _state(vault, document_id) == before


@pytest.fixture
def earlier_rules(monkeypatch):
    """Index as before passages were chosen within the share they are embedded in."""

    def apply(patch, *, reserve):
        def choose(*args, token_limit=None, excerpt_limit=None, **kwargs):
            return select_discovery(*args, **kwargs)

        patch.setattr(selective_embedding, "select_discovery", choose)
        if not reserve:
            patch.setattr(selective_embedding, "TITLE_SHARE", 10**9)

    @contextlib.contextmanager
    def rules(*, reserve=True):
        with monkeypatch.context() as patch:
            apply(patch, reserve=reserve)
            yield

    return rules


FULL = {"A": 2020, "B": 2020, "C": 2020, "D": 2020}


async def test_a_document_between_the_two_limits_is_left_alone(vault, capfd):
    document_id = await _queue(vault, _sections(**FULL))
    await _idle(vault, document_id)
    costs = await _costs(vault, document_id)
    assert costs == FULL
    assert ALLOWANCE - RESERVE < sum(costs.values()) <= ALLOWANCE, "control: between the limits"
    assert await _vectors(vault, document_id) == (3, 4)
    assert await _gaps(vault, document_id) == ["selection_budget"]
    for _ in range(2):
        await _assert_settled(vault, document_id, capfd)


async def test_a_document_at_the_input_limit_is_left_alone(vault, capfd):
    _limit(vault, max_excerpts=64)
    body = b"".join(b"# S%d\n\nBody %d.\n\n" % (i, i) for i in range(63))
    document_id = await _queue(vault, body)
    await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (61, 63)
    assert await _gaps(vault, document_id) == ["selection_budget"]
    for _ in range(2):
        await _assert_settled(vault, document_id, capfd)


@pytest.mark.parametrize("spare", [0, -1])
async def test_the_title_is_paid_for_out_of_the_passages_share(vault, spare):
    """The title is charged first, so the last passage fits only beside it."""
    title = "Larkspur saffron harbour quarterly archive ledger meridian copper lantern willow"
    room = ALLOWANCE - RESERVE
    cost = vault.embedder.count_tokens(expand_for_index(title))
    body = _sections(**{title: 1950, "B": 1950, "C": 1950, "D": room - cost - 3 * 1950 - spare})
    document_id = await _queue(vault, body)
    assert (await _idle(vault, document_id)).title == title
    spent = sum((await _costs(vault, document_id)).values()) + cost
    assert spent == room - spare, "control: exactly at the limit, or one token past it"
    assert await _title_embedded(vault, document_id)
    if spare == 0:
        assert await _vectors(vault, document_id) == (4, 4)
        assert await _gaps(vault, document_id) == []
    else:
        assert await _vectors(vault, document_id) == (3, 4)
        assert await _gaps(vault, document_id) == ["selection_budget"]


async def test_a_title_that_is_not_embedded_costs_the_passages_nothing():
    counted = []

    class Provider:
        max_input_tokens = 10

        def count_tokens(self, text):
            counted.append(len(text))
            return len(text) if len(text) < 100 else 1

    texts = ["", "x" * 10, "x" * 11, "x" * 32768, "x" * 32769]
    costs = [selective_embedding.title_tokens(Provider(), text) for text in texts]
    assert costs == [None, 10, None, 1, None]
    assert counted == [10, 11, 32768], "text refused for its length is not counted"


async def test_room_a_passage_cannot_use_goes_to_a_shorter_one(vault):
    document_id = await _queue(vault, _sections(**FULL, E=1800))
    await _idle(vault, document_id)
    assert await _embedded_headings(vault, document_id) == ["A", "B", "C", "E"]


@pytest.mark.parametrize("order", ["ABCD", "ZMBA"])
async def test_an_earlier_document_with_a_refused_passage_settles(
    vault, capfd, earlier_rules, order
):
    """In the second order the passage now chosen is not one of those embedded."""
    with earlier_rules():
        document_id = await _queue(vault, _sections(**dict.fromkeys(order, 2020)))
        await _idle(vault, document_id)
    assert await _embedded_headings(vault, document_id) == list(order[:3])
    assert "embedding_limited" in await _gaps(vault, document_id), "control: one was refused"
    _, sent = await _reindex(vault, capfd)
    assert sent == []
    for _ in range(2):
        await _assert_settled(vault, document_id, capfd)
    assert await _recompute(vault, document_id) == []
    assert await _embedded_headings(vault, document_id) == list(order[:3])


async def test_a_document_embedded_before_the_reserve_keeps_every_vector(
    vault, capfd, earlier_rules
):
    with earlier_rules(reserve=False):
        document_id = await _queue(vault, _sections(**FULL))
        await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (4, 4), "control: embedded in full"
    await _assert_settled(vault, document_id, capfd)
    assert await _recompute(vault, document_id) == []
    assert await _vectors(vault, document_id) == (4, 4)
    coverage = (await vault.graph_store.get_document(document_id)).processing_coverage
    assert coverage.passage_embeddings.scope == "complete"
    assert coverage.passage_embeddings.limitations == [], "nothing is left out"
    await _assert_settled(vault, document_id, capfd)


async def test_kept_vectors_are_read_back_in_bounded_windows(vault, monkeypatch):
    document_id = await _queue(vault, _sections(**dict.fromkeys("ABCDEFG", 60)))
    doc = await _idle(vault, document_id)
    chunks = await vault.store.get_all_chunks(document_id)
    for chunk in chunks:
        chunk.embedding = None
    selection = selective_embedding.select_passages(
        chunks,
        ProjectionResult("", {}, SourceType.MARKDOWN, doc.adapter_version, ""),
        vault.embedder,
        doc.source_content_hash,
        configuration=await vault.ingestion.passage_configuration(doc),
    )
    unchosen = dataclasses.replace(selection.package, selected=())
    selection = dataclasses.replace(selection, package=unchosen)
    asked = []
    read = vault.store.read_embedding_vectors

    async def counted(document_id, indices):
        asked.append(len(indices))
        return await read(document_id, indices)

    await read(document_id, list(range(selective_embedding._VECTOR_READ_WINDOW)))
    with pytest.raises(ValueError, match="bound"):
        await read(document_id, list(range(selective_embedding._VECTOR_READ_WINDOW + 1)))
    monkeypatch.setattr(vault.store, "read_embedding_vectors", counted)
    monkeypatch.setattr(selective_embedding, "_VECTOR_READ_WINDOW", 3)
    await selective_embedding.restore_selected_vectors(vault.store, document_id, selection, chunks)
    assert asked == [0, 3, 3, 1]
    assert all(chunk.embedding is not None for chunk in chunks)


@pytest.mark.parametrize("changed", ["text", "heading"])
async def test_a_vector_is_not_kept_for_an_input_that_changed(vault, earlier_rules, changed):
    with earlier_rules(reserve=False):
        document_id = await _queue(vault, _sections(**FULL))
        doc = await _idle(vault, document_id)
    chunks = await vault.store.get_all_chunks(document_id)
    if changed == "text":
        chunks[3].content = chunks[3].content.replace("D body", "D text")
    else:
        chunks[3].heading_path = "E"
    assert await reindex_passages(
        vault.store,
        vault.embedder,
        doc,
        chunks,
        configuration=await vault.ingestion.passage_configuration(doc),
    ), "changed passages are written"
    assert await _embedded_headings(vault, document_id) == ["A", "B", "C"]


async def test_a_failed_call_is_completed_by_the_command(vault, capfd):
    _fail_on(vault, "Part saffron")
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert await _vectors(vault, document_id) == (0, 2), "control: the failure lost the vectors"
    ended, sent = await _reindex(vault, capfd)
    assert (ended, len(sent)) == ("updated", 2)
    assert await _vectors(vault, document_id) == (2, 2)
    await _assert_settled(vault, document_id, capfd)


async def _lose_the_last_vector(vault, document_id, limitations, *, spent):
    from psycopg.types.json import Jsonb

    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE chunks SET embedding = NULL WHERE document_id = %s AND chunk_index = 1",
            (document_id,),
        )
        await conn.execute(
            "UPDATE documents SET processing_coverage = jsonb_set(processing_coverage, "
            "'{passage_embeddings,limitations}', %s) WHERE id = %s",
            (Jsonb(limitations), document_id),
        )
        if spent:
            await conn.execute(
                "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting, "
                "'{tokens}', embedding_accounting->'max_tokens') WHERE id = %s",
                (document_id,),
            )


@pytest.mark.parametrize(
    "recorded",
    [
        [],
        ["embedding_pending"],
        ["embedding_interrupted"],
        ["embedding_limited", "embedding_pending"],
        ["embedding_limited", "embedding_interrupted"],
        ["embedding_limited", "embedding_failed"],
    ],
)
async def test_a_loss_the_allowance_cannot_repair_is_recorded_once(vault, capfd, recorded):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    await _lose_the_last_vector(vault, document_id, recorded, spent=True)
    assert await _reindex(vault, capfd) == ("updated", [])
    assert await _gaps(vault, document_id) == ["embedding_limited"]
    assert await _vectors(vault, document_id) == (1, 2)
    for _ in range(2):
        await _assert_settled(vault, document_id, capfd)


async def test_a_recorded_limit_is_not_believed_when_there_is_room(vault, capfd):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    await _lose_the_last_vector(vault, document_id, ["embedding_limited"], spent=False)
    ended, sent = await _reindex(vault, capfd)
    assert (ended, len(sent)) == ("updated", 1)
    assert await _vectors(vault, document_id) == (2, 2)
    assert await _gaps(vault, document_id) == []


@pytest.mark.parametrize("answer", ["stale", "scope_changed"])
async def test_only_a_refusal_for_want_of_room_settles_a_document(
    vault, capfd, monkeypatch, answer
):
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    await _lose_the_last_vector(vault, document_id, ["embedding_limited"], spent=False)

    async def answered(_document_id, _identity, inputs, **_limits):
        return [answer] * len(inputs)

    monkeypatch.setattr(vault.store, "embedding_admission", answered)
    ended, sent = await _reindex(vault, capfd)
    assert (ended, len(sent)) == ("updated", 1)


async def test_a_refused_passage_does_not_hold_back_one_that_fits(vault, capfd):
    document_id = await _queue(vault, _sections(A=2020, B=200))
    await _idle(vault, document_id)
    await _lose_the_last_vector(vault, document_id, ["embedding_limited"], spent=False)
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE chunks SET embedding = NULL WHERE document_id = %s", (document_id,)
        )
        await conn.execute(
            "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting, "
            "'{tokens}', to_jsonb(%s::int)) WHERE id = %s",
            (ALLOWANCE - RESERVE - 500, document_id),
        )
    ended, sent = await _reindex(vault, capfd)
    assert (ended, len(sent)) == ("updated", 1)
    assert await _embedded_headings(vault, document_id) == ["B"]
    assert await _gaps(vault, document_id) == ["embedding_limited"]
    await _assert_settled(vault, document_id, capfd)


async def test_a_migration_leaves_a_full_document_alone(vault, monkeypatch, earlier_rules):
    """Its passages are long enough to be measured again, and are found to fit."""
    monkeypatch.setattr(vault.embedder, "count_tokens", lambda text: len(text.encode()) // 2)
    with earlier_rules():
        document_id = await _queue(vault, _sections(**dict.fromkeys("ABCD", 4040)))
        await _idle(vault, document_id)
    assert await _costs(vault, document_id) == FULL
    assert await _vectors(vault, document_id) == (3, 4)
    before = await _state(vault, document_id)
    for _ in range(2):
        await vault.migrate()
        assert (await _state(vault, document_id))[1:] == before[1:]
    assert await vault.graph_store.passage_division_examined(), "control: it was examined"


# --- The title ---------------------------------------------------------------


async def test_restoring_a_title_restores_its_vector(vault):
    document_id = await _queue(vault)
    original = (await _idle(vault, document_id)).title
    await _retitle(vault, document_id, "Beta")
    await _retitle(vault, document_id, original)
    assert not await _title_embedded(vault, document_id), "control: the edit set the vector aside"
    assert len(await _recompute(vault, document_id)) == 1
    assert await _title_embedded(vault, document_id)


async def test_passages_cannot_take_the_whole_allowance_from_the_title(vault):
    _limit(vault, max_excerpts=1)
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert await _title_embedded(vault, document_id)
    assert await _vectors(vault, document_id) == (0, 2)
    assert await _gaps(vault, document_id) == ["selection_budget"]


async def test_passages_leave_room_for_a_later_title(vault):
    _limit(vault, max_excerpts=64)
    body = b"".join(b"# S%d\n\nBody %d.\n\n" % (i, i) for i in range(70))
    document_id = await _queue(vault, body)
    await _idle(vault, document_id)
    assert (await _vectors(vault, document_id))[0] == 61, "the title and two reserved inputs"
    await _retitle(vault, document_id, "Beta")
    assert len(await _recompute(vault, document_id)) == 1
    assert await _title_embedded(vault, document_id)


@pytest.mark.parametrize("cause", ["spent", "failed", "too-long"])
async def test_a_title_without_a_vector_is_reported(vault, monkeypatch, cause):
    if cause == "failed":
        vault.config.abstraction.max_attempts = 1
        _fail_on(vault, "")
    elif cause == "too-long":
        monkeypatch.setattr(
            vault.embedder,
            "count_tokens",
            lambda text: 10**6 if text.startswith("Guide") and "body" not in text else 5,
        )
    document_id = await _queue(vault, inline=cause == "failed")
    if cause == "spent":
        await _idle(vault, document_id)
        assert TITLE_GAP not in await _gaps(vault, document_id)
        await _retitle(vault, document_id, "Beta")
        async with vault.store._pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET embedding_accounting = jsonb_set(embedding_accounting, "
                "'{tokens}', embedding_accounting->'max_tokens') WHERE id = %s",
                (document_id,),
            )
        assert await _recompute(vault, document_id) == []
    else:
        await _idle(vault, document_id)
    assert not await _title_embedded(vault, document_id)
    gaps = await _gaps(vault, document_id)
    assert TITLE_GAP in gaps
    assert ("embedding_failed" in gaps) is (cause == "failed")


async def test_reindexing_passages_keeps_the_title_gap(vault):
    _fail_on(vault, "")
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert await _gaps(vault, document_id) == [TITLE_GAP], "control: only the title is missing"
    chunks = await vault.store.get_all_chunks(document_id)
    await reindex_passages(
        vault.store, vault.embedder, doc, chunks, configuration={}, decision="a reason"
    )
    assert TITLE_GAP in await _gaps(vault, document_id)


async def test_a_title_changed_while_passages_embed_gets_its_vector(vault):
    """The record can change before the edit reaches the index and stops the run."""

    async def during():
        if any("Part saffron" in text for text in vault.embedder.embedded):
            vault.embedder.during_embed = None
            [doc] = await vault.graph_store.list_all_documents()
            await vault.graph_store.update_document(doc.id, {"title": "Beta"})

    vault.embedder.during_embed = during
    document_id = await _queue(vault)
    await _idle(vault, document_id)
    assert vault.embedder.during_embed is None, "control: the edit must land during the call"
    matchable = await _row(
        vault, "SELECT matchable FROM document_surface WHERE document_id = %s", document_id
    )
    assert matchable == ("Beta",)
    assert await _title_embedded(vault, document_id)


async def test_a_failed_title_call_still_embeds_the_passages(vault):
    _fail_on(vault, "")
    document_id = await _queue(vault)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.ABSTRACTION_COMPLETE
    assert await _vectors(vault, document_id) == (2, 2)
    assert await _gaps(vault, document_id) == [TITLE_GAP]
    assert len(await _recompute(vault, document_id)) == 1
    assert await _title_embedded(vault, document_id)
    assert await _gaps(vault, document_id) == []


async def test_a_failed_run_reports_the_missing_title_too(vault):
    async def unavailable():
        raise ConnectionError("embedder unavailable")

    vault.embedder.during_embed = unavailable
    document_id = await _queue(vault, inline=True)
    doc = await _idle(vault, document_id)
    assert doc.pipeline_status == PipelineStatus.FAILED
    assert {TITLE_GAP, "embedding_failed"} <= set(await _gaps(vault, document_id))


async def test_a_restart_during_the_title_call_resumes_indexing(vault):
    entered = asyncio.Event()

    async def held():
        entered.set()
        await asyncio.Future()

    vault.embedder.during_embed = held
    document_id = await _queue(vault)
    await asyncio.wait_for(entered.wait(), 10)
    assert len(vault.embedder.embedded) == 1, "control: the title is embedded first"
    await vault.ingestion.stop_worker()
    assert await vault.graph_store.get_processing_stage(document_id) == "indexing"
    vault.embedder.during_embed = None
    await vault.ingestion.recover_incomplete_documents()
    await _idle(vault, document_id)
    assert await _title_embedded(vault, document_id)
    assert await _vectors(vault, document_id) == (2, 2)


async def test_a_passage_that_reads_as_the_title_shares_its_vector(vault):
    document_id = await _queue(vault, b"a")
    await _idle(vault, document_id)
    assert vault.embedder.embedded == ["a"]
    assert await _vectors(vault, document_id) == (1, 1)
    assert await _title_embedded(vault, document_id)
    assert await _gaps(vault, document_id) == []


# --- Recordings --------------------------------------------------------------


async def _recording(vault):
    from tests.helpers import media_fixtures as fx

    vault.ingestion._adapters[SourceType.AUDIO] = AudioAdapter()
    (vault.root / "sources" / "harbour.wav").write_bytes(fx.wav())
    result = await vault.ingestion.ingest(
        IngestRequest(source="harbour.wav", source_type=SourceType.AUDIO), wait_for_pipeline=False
    )
    await _idle(vault, result.document.id)
    return result.document.id


async def test_an_unchanged_recording_is_recomputed_without_a_call(vault):
    document_id = await _recording(vault)
    assert await _title_embedded(vault, document_id)
    assert await _recompute(vault, document_id) == []
    assert await _title_embedded(vault, document_id)
    assert await _recompute(vault, document_id, "a reason sends nothing that is present") == []
    assert await _title_embedded(vault, document_id)
    doc = await vault.graph_store.get_document(document_id)
    assert doc.indexed_at is not None
    assert doc.processing_coverage.passage_embeddings.limitations == ["media_recording"]


async def test_a_retitled_recording_embeds_its_new_title(vault):
    document_id = await _recording(vault)
    await _retitle(vault, document_id, "Harbour at dawn")
    assert await _recompute(vault, document_id) == ["Harbour at dawn"]
    assert await _title_embedded(vault, document_id)


async def test_a_title_edited_while_it_is_embedded_is_not_overwritten(vault):
    async def during():
        vault.embedder.during_embed = None
        [doc] = await vault.graph_store.list_all_documents()
        await _retitle(vault, doc.id, "Harbour at dusk")

    vault.embedder.during_embed = during
    document_id = await _recording(vault)
    assert vault.embedder.during_embed is None
    row = await _row(
        vault, "SELECT matchable FROM document_surface WHERE document_id = %s", document_id
    )
    assert row == ("Harbour at dusk",)
    assert await _title_embedded(vault, document_id)
    assert vault.embedder.embedded[-1] == "Harbour at dusk", "the vector is of the new title"


async def test_a_recording_reports_a_title_without_a_vector(vault):
    _fail_on(vault, "")
    document_id = await _recording(vault)
    assert not await _title_embedded(vault, document_id)
    coverage = (await vault.graph_store.get_document(document_id)).processing_coverage
    assert coverage.passage_embeddings.scope == "not_applicable"
    assert coverage.passage_embeddings.limitations == [TITLE_GAP, "media_recording"]


async def test_new_source_bytes_set_the_old_title_vector_aside(vault):
    """The vector of the replaced source is not taken as proof for the new one."""
    document_id = await _recording(vault)
    async with vault.store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET embedding_accounting = "
            "jsonb_set(embedding_accounting, '{source}', '\"sha256:other\"') WHERE id = %s",
            (document_id,),
        )
    assert len(await _recompute(vault, document_id)) == 1
