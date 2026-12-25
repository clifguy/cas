"""Forced re-ingests that name a predecessor do not make two documents supersede each other."""

import asyncio

from tests.helpers.writer_schedules import Seam, assert_refused, outcome
from tests.sage.test_writer_reuse import _force, _processed, vault  # noqa: F401


async def test_forced_reingests_do_not_supersede_each_other(vault):  # noqa: F811
    await vault.ingestion.ingest(_force("new.md", predecessor_id=vault.old))
    await outcome(vault.ingestion.ingest(_force("old.md", predecessor_id=vault.new)))
    edges = [
        bool(await vault.store.find_edge_by_natural_key(source, target, "supersedes"))
        for source, target in ((vault.new, vault.old), (vault.old, vault.new))
    ]
    states = [(await vault.store.get_document(d)).lifecycle_status for d in (vault.old, vault.new)]
    assert edges == [True, False]
    assert states == ["archived", "active"]


async def test_crossing_forced_reingests_one_is_refused_late_and_says_so(
    vault,  # noqa: F811
    monkeypatch,
):
    """The held call passed its checks before the crossing one linked the two."""
    seam = Seam(
        monkeypatch,
        vault.lifecycle,
        "_set_lifecycle",
        when=lambda target, *a, **k: target == vault.new,
    )
    async with seam.holding(
        vault.ingestion.ingest(_force("old.md", predecessor_id=vault.new))
    ) as held:
        crossing = asyncio.create_task(
            vault.ingestion.ingest(_force("new.md", predecessor_id=vault.old))
        )
        assert not isinstance(await outcome(crossing), Exception)
    result = await outcome(held)
    assert_refused(
        result, "supersession_cycle", 409, predecessor_id=vault.new, successor_id=vault.old
    )
    assert f"Document {vault.old} was updated before this refusal" in result.message
    assert "recompute_pipeline" in result.message
    assert await vault.store.get_edges_by_source(vault.old, "supersedes") == []
    assert (await vault.store.get_document(vault.new)).lifecycle_status == "active"
    await vault.ingestion.recompute_pipeline(vault.old)
    await _processed(vault.store, vault.ingestion, vault.old)
