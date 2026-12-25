"""Batch version-chain repair may reverse a link it inferred, and never crosses it."""

import asyncio
from types import SimpleNamespace

import pytest

from sage.models.schemas import LinkRequest
from sage.services.batch_inference import (
    EdgeInferenceEngine,
    InferenceItem,
    ParsedMetadata,
    resolve_and_execute,
)
from tests.helpers.writer_schedules import outcome
from tests.sage.test_lifecycle_doc_type_scoping import _doc

INFERRED = {"rationale": "[version_chain] inferred", "rationale_kind": "version_chain"}


@pytest.fixture
def chain(
    graph_store,
    graph_ops_service,
    lifecycle_service,
    lock_manager,
    stub_content_store,
    minimal_config,
):
    """Store documents and links, plan a repair for their new labels, and run it."""

    async def build(states, links, labels, new):
        docs = {name: _doc(name, None, lifecycle_status=state) for name, state in states.items()}
        for doc in docs.values():
            await graph_store.insert_document(doc)
        ids = {name: doc.id for name, doc in docs.items()}
        stored = [
            (
                await graph_ops_service._create_edge_strict(
                    LinkRequest(
                        source_id=ids[newer],
                        target_id=ids[older],
                        edge_type="supersedes",
                        **INFERRED,
                    )
                )
            ).edge
            for newer, older in links
        ]
        items = {
            name: InferenceItem(ids[name], name != new, ParsedMetadata(title="chain", version=v))
            for name, v in labels.items()
        }
        plan = EdgeInferenceEngine(
            minimal_config.edge_inference, graph_ops_service._edge_type_registry
        ).build_edge_plan([items[new]], [i for n, i in items.items() if n != new], stored)
        plan.planned_states = {ids[n]: s for n, s in states.items() if n != new}
        names = {i: n for n, i in ids.items()}

        async def edges():
            return {
                (names[e.source_id], names[e.target_id])
                for i in ids.values()
                for e in await graph_store.get_edges_by_source(i, "supersedes")
            }

        async def run():
            return await resolve_and_execute(
                plan,
                {ids[new]: ids[new]},
                graph_store,
                graph_ops_service,
                lifecycle_service,
                lock_manager,
                stub_content_store,
            )

        planned = [(names[e.source_ref], names[e.target_ref]) for e in plan.edges]
        removals = [(names[r.source_id], names[r.target_id]) for r in plan.removals]
        return SimpleNamespace(
            ids=ids, plan=plan, planned=planned, removals=removals, edges=edges, run=run
        )

    return build


def _fail_add(monkeypatch, graph_store, source_id, error):
    write = graph_store._exec_insert_edge

    async def failing(conn, edge):
        if edge.source_id == source_id:
            raise error
        await write(conn, edge)

    monkeypatch.setattr(graph_store, "_exec_insert_edge", failing)


async def _beneath(chain):
    """x supersedes y is stored; the labels now order x, y, z."""
    case = await chain(
        {"x": "active", "y": "archived", "z": "active"},
        [("x", "y")],
        {"x": "v1", "y": "v2", "z": "v3"},
        "z",
    )
    assert case.planned == [("y", "x"), ("z", "y")] and case.removals == [("x", "y")]
    assert case.plan.planned_states[case.ids["y"]] == "archived"
    assert all(edge.repair_group for edge in case.plan.edges)
    return case


def _reads_of_links(monkeypatch, graph_store):
    """The targets whose incoming links are read: twice each where an add checks them."""
    read, asked = graph_store.get_edges_by_target, []

    async def reading(target, *args):
        asked.append(target)
        return await read(target, *args)

    monkeypatch.setattr(graph_store, "get_edges_by_target", reading)
    return asked


async def test_repair_reverses_a_link_beneath_a_newer_version(chain, graph_store, monkeypatch):
    case = await _beneath(chain)
    asked = _reads_of_links(monkeypatch, graph_store)
    result = await case.run()
    assert asked.count(case.ids["y"]) == 2, "once when settled and once under the target's lock"
    assert await case.edges() == {("y", "x"), ("z", "y")}
    assert (result.edges_removed, result.edges_dropped, result.warnings) == (1, 0, [])
    states = [(await graph_store.get_document(case.ids[n])).lifecycle_status for n in "xyz"]
    assert states == ["archived", "archived", "active"]


def _before_the_first_add(monkeypatch, graph_store, change):
    """Another request changes the links once the repair is settled and about to write."""
    write, changed = graph_store.supersede_atomic, []

    async def writing(*args, **kwargs):
        if not changed:
            changed.append(await change())
        return await write(*args, **kwargs)

    monkeypatch.setattr(graph_store, "supersede_atomic", writing)
    return changed


async def test_a_replaced_link_another_request_removed_counts_as_removed(
    chain, graph_store, graph_ops_service, monkeypatch
):
    case = await _beneath(chain)
    [removal] = case.plan.removals
    changed = _before_the_first_add(
        monkeypatch, graph_store, lambda: graph_ops_service.unlink(removal.edge_id)
    )
    asked = _reads_of_links(monkeypatch, graph_store)
    result = await case.run()
    assert len(changed) == 1
    assert asked.count(case.ids["y"]) == 2
    assert await case.edges() == {("y", "x"), ("z", "y")}
    assert (result.edges_removed, result.edges_dropped, result.warnings) == (1, 0, [])


async def test_a_link_another_request_added_still_stops_the_repair(
    chain, graph_store, graph_ops_service, monkeypatch
):
    case = await _beneath(chain)
    other = _doc("w", None, lifecycle_status="active")
    await graph_store.insert_document(other)
    link = LinkRequest(source_id=other.id, target_id=case.ids["y"], edge_type="supersedes")
    changed = _before_the_first_add(
        monkeypatch, graph_store, lambda: graph_ops_service._create_edge_strict(link)
    )
    asked = _reads_of_links(monkeypatch, graph_store)
    result = await case.run()
    assert len(changed) == 1
    assert asked.count(case.ids["y"]) == 2
    assert ("z", "y") not in await case.edges()
    superseding = await graph_store.get_edges_by_target(case.ids["y"], "supersedes")
    assert other.id in {edge.source_id for edge in superseding}
    reasons = [warning.reason for warning in result.warnings]
    assert reasons.count("supersede_target_not_transitionable") == 1


@pytest.mark.parametrize("route", ["transition", "historical"])
async def test_reversal_never_stores_both_directions_when_a_later_add_fails(
    chain, graph_store, monkeypatch, route
):
    if route == "transition":
        case, reversed_link = await _beneath(chain), ("y", "x")
    else:
        # x was superseded by something since removed, so no transition is due.
        case = await chain(
            {"x": "archived", "y": "archived", "z": "active"},
            [("x", "y")],
            {"x": "v1", "y": "v2", "z": "v3"},
            "z",
        )
        reversed_link = ("y", "x")
        assert case.planned == [("y", "x"), ("z", "y")] and case.removals == [("x", "y")]
        assert {case.ids["x"], case.ids["y"]} <= set(case.plan.planned_states)
        assert all(edge.repair_group for edge in case.plan.edges)
    _fail_add(monkeypatch, graph_store, case.ids["z"], RuntimeError("write failed"))
    asked = _reads_of_links(monkeypatch, graph_store)
    result = await case.run()
    if route == "historical":
        assert asked.count(case.ids["x"]) == 2
    assert await case.edges() == {reversed_link}
    assert [w.reason for w in result.warnings] == ["edge_creation_failed"]
    assert result.edges_removed == 1


@pytest.mark.parametrize("route", ["supersede_atomic", "insert_edge"])
async def test_a_link_deleted_by_an_add_whose_answer_was_lost_counts_as_removed(
    chain, graph_store, monkeypatch, route
):
    """The add is stored and has deleted the old link; only its answer fails."""
    if route == "supersede_atomic":
        case = await _beneath(chain)
    else:
        case = await chain(
            {"x": "archived", "y": "archived", "z": "active"},
            [("x", "y")],
            {"x": "v1", "y": "v2", "z": "v3"},
            "z",
        )
    write, lost = getattr(graph_store, route), []

    async def losing(*args, **kwargs):
        await write(*args, **kwargs)
        lost.append(args)
        raise RuntimeError("the answer was lost")

    monkeypatch.setattr(graph_store, route, losing)
    result = await case.run()
    [replaced] = case.removals
    assert lost
    assert replaced not in await case.edges()
    assert result.edges_removed == 1
    assert "chain_repair_withheld" not in [warning.reason for warning in result.warnings]


async def test_repair_reverses_an_inferred_link(chain):
    """The reversed pair is the newest of the chain; nothing follows it."""
    case = await chain(
        {"one": "archived", "two": "active", "three": "active"},
        [("two", "one")],
        {"one": "v3", "two": "v2", "three": "v1"},
        "three",
    )
    assert case.removals == [("two", "one")]
    result = await case.run()
    assert await case.edges() == {("two", "three"), ("one", "two")}
    assert (result.edges_removed, result.warnings) == (1, [])


@pytest.mark.parametrize("stop", ["failed", "cancelled"])
async def test_interrupted_repair_cuts_no_document_out(chain, graph_store, monkeypatch, stop):
    """v3 > v2 > v1 is stored; v4 arrives and v1 is relabelled v5."""
    case = await chain(
        {"one": "archived", "two": "archived", "three": "active", "four": "active"},
        [("two", "one"), ("three", "two")],
        {"one": "v5", "two": "v2", "three": "v3", "four": "v4"},
        "four",
    )
    assert case.planned == [("four", "three"), ("one", "four")]
    error = RuntimeError("write failed") if stop == "failed" else asyncio.CancelledError()
    _fail_add(monkeypatch, graph_store, case.ids["one"], error)
    result = await outcome(case.run())
    assert isinstance(result, asyncio.CancelledError) is (stop == "cancelled")
    assert await case.edges() == {("two", "one"), ("three", "two"), ("four", "three")}
