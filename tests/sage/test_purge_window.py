"""The purge window means the same instants however its bounds are written."""

from datetime import datetime, timedelta, timezone

import pytest

from sage.maintenance import purge_batch as cli
from sage.maintenance import purge_cloud
from sage.maintenance.purge_batch import purge_batch
from tests.sage.maintenance.conftest import StubAuditSink
from tests.sage.test_postgres_purge_ports import _did, _doc

# [Dec 1 00:00, Dec 2 00:00) in each zone is a different UTC window.
_PLACED = {
    "d1_03z": datetime(2026, 12, 1, 3, tzinfo=timezone.utc),
    "d1_12z": datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
    "d2_05z": datetime(2026, 12, 2, 5, tzinfo=timezone.utc),
    "n30_20z": datetime(2026, 11, 30, 20, tzinfo=timezone.utc),
}


@pytest.fixture
async def store(postgres_graph_store):
    for name, moment in _PLACED.items():
        await postgres_graph_store.insert_document(_doc(name, created_at=moment))
    return postgres_graph_store


@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        ("-08:00", ["d1_12z", "d2_05z"]),
        ("+09:00", ["n30_20z", "d1_03z", "d1_12z"]),
        ("+00:00", ["d1_03z", "d1_12z"]),
        ("Z", ["d1_03z", "d1_12z"]),
        ("", ["d1_03z", "d1_12z"]),
    ],
)
@pytest.mark.parametrize("parse", [cli._parse_timestamp, purge_cloud._parse_timestamp])
async def test_window_bounds_are_compared_as_instants(store, parse, offset, expected):
    since = parse(f"2026-12-01T00:00:00{offset}")
    until = parse(f"2026-12-02T00:00:00{offset}")
    found = await store.find_documents_ingested_between(since, until)
    assert [doc.id for doc in found] == [_did(name) for name in expected]


@pytest.mark.parametrize("offset_hours", [-10, 9])
async def test_open_window_lower_bound_is_an_instant(store, offset_hours):
    moment = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    since = moment.astimezone(timezone(timedelta(hours=offset_hours)))
    found = await store.find_documents_ingested_between(since, None)
    assert [doc.id for doc in found] == [_did("d1_12z"), _did("d2_05z")]


@pytest.mark.parametrize("bound_is", ["since", "until"])
async def test_a_document_in_the_same_second_as_a_whole_second_bound(store, bound_is):
    """The bound carries no fraction and the stored time does."""
    bound = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)
    just_after = bound + timedelta(milliseconds=500)
    await store.insert_document(_doc("d3_08z", created_at=just_after))
    if bound_is == "since":
        found = await store.find_documents_ingested_between(bound, None)
        expected = [_did("d3_08z")]
    else:
        found = await store.find_documents_ingested_between(bound - timedelta(hours=1), bound)
        expected = []
    assert [doc.id for doc in found] == expected


async def test_purge_removes_the_requested_window_and_shows_it_in_utc(
    store, stub_content_store, capsys
):
    code = await purge_batch(
        graph_store=store,
        content_store=stub_content_store,
        audit_sink=StubAuditSink(),
        since=cli._parse_timestamp("2026-12-01T00:00:00-08:00"),
        until=cli._parse_timestamp("2026-12-02T00:00:00-08:00"),
        reason="r",
        apply=True,
        input_fn=lambda _prompt: "2",
    )
    assert code == 0
    left = [name for name in _PLACED if await store.get_document(_did(name)) is not None]
    assert left == ["d1_03z", "n30_20z"]
    assert (
        "Window:       [2026-12-01T08:00:00+00:00, 2026-12-02T08:00:00+00:00)"
        in capsys.readouterr().out
    )
