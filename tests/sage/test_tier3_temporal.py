"""Date semantics for typed (tier3) metadata fields.

A field whose ``metadata_schema`` declares ``format: date`` or
``format: date-time`` is checked on write, ordered by the moment it names,
matched by that moment, and filterable by range. Stored text is returned as
it was written. Specifications are TEST-SAGE-BH-196 to BH-200 in
``tests/sage/behavioral_tests.md``.

The fixtures are built so each assertion discriminates:

* The ``event`` timeline spells its moments with ``Z``, numeric offsets,
  whole seconds, milliseconds and microseconds, so text order and
  chronological order disagree in several places.
* ``note`` declares ``at`` as a plain string and ``milestone`` declares
  ``due`` as a date-time, so un-narrowed terms meet a disagreement.
* ``loose`` declares nothing about ``seen`` yet stores it, so a range that
  ignored the declaring doc_types would return it.
* Legacy values are written straight to the store, since the write path
  refuses them.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.types import TextContent
from psycopg.types.json import Jsonb

from sage import temporal
from sage.adapters.stubs import (
    StubAbstractionProvider,
    StubContentStore,
    StubEmbeddingProvider,
)
from sage.api.errors import SAGEError, Tier3SchemaViolationError
from sage.app import create_app
from sage.config import VaultConfig
from sage.mcp_server import _vaults as mcp_vaults
from sage.mcp_server import mcp
from sage.models.enums import RetrievalMode, RetrievalTarget, SourceType
from sage.models.schemas import DiscoverRequest, IngestRequest, RetrievalFilters
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.services.retrieval import RetrievalService
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.storage.postgres.graph_store import tier3_temporal_key_sql
from tests.sage.conftest import initialize_services_for_test
from tests.sage.test_tier3_list_operators import _config_dict as _list_config_dict

VAULT_ID = "test_tier3_temporal_vault"

_AT = {"type": ["string", "null"], "format": "date-time"}


def _closed(properties: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": properties}


def _doc_types() -> list[dict]:
    return [
        {
            "value": "event",
            "label": "Event",
            "metadata_schema": _closed(
                {
                    "at": _AT,
                    "seen": {"type": "string", "format": "date-time"},
                    "due": {"type": ["string", "null"], "format": "date"},
                    "either": {"anyOf": [{"type": "string", "format": "date-time"}, _NULL]},
                    "label": {"type": "string"},
                    "count": {"type": "integer"},
                    "link": {"type": "string", "format": "uri"},
                    "mixed": {"type": ["string", "integer"], "format": "date-time"},
                    "untyped": {"format": "date-time"},
                    "times": {
                        "type": "array",
                        "items": {"type": "string", "format": "date-time"},
                    },
                    "detail": {"type": "object"},
                }
            ),
        },
        {
            "value": "note",
            "label": "Note",
            "metadata_schema": _closed({"at": {"type": "string"}}),
        },
        {
            "value": "milestone",
            "label": "Milestone",
            "metadata_schema": _closed({"due": _AT, "detail": _AT}),
        },
        {"value": "loose", "label": "Loose", "metadata_schema": {"type": "object"}},
        {"value": "misc", "label": "Miscellaneous"},
    ]


_NULL = {"type": "null"}


@pytest.fixture
def temporal_config(tmp_vault_dir) -> VaultConfig:
    config = _list_config_dict(tmp_vault_dir)
    config["vault"]["id"] = VAULT_ID
    config["document_types"]["doc_types"] = _doc_types()
    return VaultConfig.model_validate(config)


@pytest.fixture
def ingestion(
    graph_store,
    lock_manager,
    stub_content_store,
    stub_embedding_provider,
    stub_abstraction_provider,
    temporal_config,
) -> IngestionService:
    return IngestionService(
        graph_store=graph_store,
        lock_manager=lock_manager,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        abstraction_provider=stub_abstraction_provider,
        config=temporal_config,
        source_adapters={SourceType.MARKDOWN: MarkdownAdapter()},
        lifecycle_service=LifecycleService(graph_store, lock_manager, temporal_config),
    )


@pytest.fixture
def retrieval(
    graph_store, stub_content_store, stub_embedding_provider, temporal_config
) -> RetrievalService:
    return RetrievalService(
        graph_store=graph_store,
        content_store=stub_content_store,
        embedding_provider=stub_embedding_provider,
        config=temporal_config,
    )


class Corpus:
    """Documents by name, seeded through ingestion or written past validation."""

    def __init__(self, root: Path, ingestion: IngestionService, store: object) -> None:
        self._root = root / "sources"
        self._ingestion = ingestion
        self._store = store
        self.ids: dict[str, str] = {}

    async def add(self, name: str, doc_type: str, tier3: dict | None) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        (self._root / f"{name}.md").write_text(f"# {name}\n\nBody {name}.")
        result = await self._ingestion.ingest(
            IngestRequest(
                source=f"{name}.md",
                source_type=SourceType.MARKDOWN,
                metadata={"doc_type": doc_type},
                tier3_metadata=tier3,
            )
        )
        self.ids[name] = result.document.id

    async def add_legacy(self, name: str, doc_type: str, tier3: dict) -> None:
        """Store values the write path now refuses, as an earlier release could."""
        await self.add(name, doc_type, None)
        await self._store._execute(
            "UPDATE documents SET tier3_metadata = %s WHERE id = %s",
            (Jsonb(tier3), self.ids[name]),
        )

    def names(self, ids: list[str]) -> list[str]:
        by_id = {doc_id: name for name, doc_id in self.ids.items()}
        return [by_id[doc_id] for doc_id in ids]


@pytest.fixture
def corpus(tmp_vault_dir, ingestion, graph_store) -> Corpus:
    return Corpus(tmp_vault_dir, ingestion, graph_store)


async def _catalog(retrieval: RetrievalService, **kwargs: object) -> list[str]:
    tier3 = kwargs.pop("tier3", None)
    doc_type = kwargs.pop("doc_type", "event")
    response = await retrieval.discover(
        DiscoverRequest(
            mode=RetrievalMode.CATALOG,
            filters=RetrievalFilters(doc_type=doc_type, tier3_metadata=tier3),
            **{"limit": 50, **kwargs},
        )
    )
    return [hit.document.id for hit in response.results]


# Chronological order. Text order puts "late_local" (15:02) first, and puts
# the whole second after its own fractions ("." sorts before "Z").
_TIMELINE = [
    ("previous_day_utc", "2026-12-12T00:30:00+10:00"),  # 2026-12-11T14:30:00Z
    ("early", "2026-12-11T21:02:14.999999Z"),
    ("whole", "2026-12-11T21:02:15Z"),
    ("micros", "2026-12-11T21:02:15.000001Z"),
    ("millis", "2026-12-11T21:02:15.786Z"),
    ("late_local", "2026-12-11T15:02:16-06:00"),  # 21:02:16Z
]


async def _seed_timeline(corpus: Corpus) -> None:
    # Ingested out of order, so ingestion order cannot pass for time order.
    for name, at in [*_TIMELINE[3:], *_TIMELINE[:3]]:
        await corpus.add(name, "event", {"at": at})


# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------

_GOOD_DATE_TIMES = [
    "2026-12-11T21:02:15Z",
    "2026-12-11T21:02:15.786Z",
    "2026-12-11T15:02:15-06:00",
    "2026-12-11t21:02:15z",
    "2024-02-29T00:00:00+23:59",
    "0001-01-01T00:00:00+14:00",
    "9999-12-31T23:59:59.9999999999999-00:00",
]
_BAD_DATE_TIMES = [
    "yesterday",
    "",
    "2026-12-11",
    "2026-12-11T21:02:15",
    "2026-12-11 21:02:15Z",
    "2026-12-11T21:02Z",
    "2026-02-30T00:00:00Z",
    "2026-13-01T00:00:00Z",
    "0000-01-01T00:00:00Z",
    "2026-12-11T24:00:00Z",
    "1998-12-31T23:59:60Z",
    "2026-12-11T21:02:15.Z",
    "2026-12-11T21:02:15+24:00",
    "2026-12-11T21:02:15+0600",
    "2026-12-11T21:02:15Z ",
    "٢026-12-11T21:02:15Z",
]
_GOOD_DATES = ["2026-02-28", "2024-02-29", "0001-01-01", "9999-12-31"]
_BAD_DATES = [
    "2026-02-30",
    "2025-02-29",
    "2026-2-3",
    "20260228",
    "2026-02",
    "0000-01-01",
    "2026-W01-1",
    "2026-02-28T00:00:00Z",
    "",
    "٢026-02-28",
]


@pytest.mark.parametrize("value", _GOOD_DATE_TIMES + _BAD_DATE_TIMES)
def test_date_time_verdict_agrees_with_the_reference_validator(value):
    """Parity with the library ``jsonschema`` checks this format by, which it
    hands the uppercased value."""
    from rfc3339_validator import validate_rfc3339

    expected = value in _GOOD_DATE_TIMES
    assert temporal.conforms("date-time", value) is expected
    assert bool(validate_rfc3339(value.upper())) is expected


@pytest.mark.parametrize("value", _GOOD_DATES + _BAD_DATES)
def test_date_verdicts(value):
    assert temporal.conforms("date", value) is (value in _GOOD_DATES)


@pytest.mark.parametrize(
    ("fmt", "value"), [("date", "2026-02-28\n"), ("date-time", "2026-12-11T21:02:15Z\n")]
)
def test_a_trailing_newline_is_refused(fmt, value):
    assert temporal.conforms(fmt, value) is False


def test_the_fraction_is_bounded():
    """The longest fraction the store can compare is the longest admitted."""
    longest = "1" * temporal.MAX_FRACTION_DIGITS
    assert temporal.conforms("date-time", f"2026-12-11T21:02:15.{longest}Z")
    assert not temporal.conforms("date-time", f"2026-12-11T21:02:15.{longest}1Z")


async def test_the_store_parses_exactly_what_the_grammar_admits(graph_store):
    """One table of values through both engines: the SQL key is NULL iff refused."""
    longest = f"2026-12-11T21:02:15.{'1' * temporal.MAX_FRACTION_DIGITS}Z"
    table = {
        "date-time": [*_GOOD_DATE_TIMES, longest, *_BAD_DATE_TIMES, longest[:-1] + "1Z", "x\n"],
        "date": [*_GOOD_DATES, *_BAD_DATES, "2026-02-28\n"],
    }
    for fmt, values in table.items():
        key = tier3_temporal_key_sql("v", fmt)
        rows = await graph_store._fetch_rows(
            f"SELECT v, ({key}) IS NOT NULL AS ok FROM unnest(%s::text[]) AS t(v)",  # noqa: S608
            (values,),
        )
        assert {r["v"]: r["ok"] for r in rows} == {v: temporal.conforms(fmt, v) for v in values}


# ---------------------------------------------------------------------------
# Write validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier3", "field"),
    [
        ({"at": "yesterday"}, "at"),
        ({"at": "2026-12-11T21:02:15"}, "at"),
        ({"either": "yesterday"}, "either"),
        ({"due": "2026-02-30"}, "due"),
        ({"times": ["2026-12-11T21:02:15Z", "noon"]}, "times[1]"),
    ],
)
async def test_a_malformed_value_is_refused_naming_field_and_format(corpus, tier3, field):
    with pytest.raises(Tier3SchemaViolationError) as excinfo:
        await corpus.add("bad", "event", tier3)
    detail = excinfo.value.detail
    assert excinfo.value.code == "tier3_schema_violation"
    assert detail["path"] == f"$.{field}"
    expected = "RFC 3339 calendar date" if field == "due" else "RFC 3339 date-time"
    assert expected in excinfo.value.message


@pytest.mark.parametrize(
    "tier3",
    [
        {"at": "2026-12-11T21:02:15.786Z"},
        {"at": "2026-12-11T15:02:15-06:00"},
        {"at": None, "either": None, "due": None},
        {"due": "2026-02-28"},
        {"times": ["2026-12-11T15:02:15-06:00"]},
    ],
)
async def test_a_conforming_value_is_stored_as_written(corpus, graph_store, tier3):
    await corpus.add("good", "event", tier3)
    stored = await graph_store.get_document(corpus.ids["good"])
    assert stored.tier3_metadata == tier3


async def test_other_declared_formats_stay_annotations(corpus, graph_store):
    """Only the two temporal formats are enforced."""
    await corpus.add("linked", "event", {"link": "not a uri"})
    stored = await graph_store.get_document(corpus.ids["linked"])
    assert stored.tier3_metadata == {"link": "not a uri"}


def test_enforcement_needs_no_optional_package(tmp_path):
    """The check holds in an interpreter where no format library can be imported.

    The runtime image installs no test extra, so a check borrowed from one
    of its packages would pass every bad value there without an error.
    """
    script = """
import json, sys
BLOCKED = {"rfc3339_validator", "strict_rfc3339", "isodate", "isoduration", "dateutil"}
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(name)
sys.meta_path.insert(0, Block())
from sage.config import VaultConfig
config = VaultConfig.model_validate(json.load(sys.stdin))
validator = config.tier3_validator("event")
print(json.dumps([validator.is_valid({"at": v}) for v in ("yesterday", "2026-12-11T21:02:15Z")]))
"""
    config = _list_config_dict(tmp_path)
    config["document_types"]["doc_types"] = _doc_types()
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and script
        [sys.executable, "-c", script],
        input=json.dumps(config),
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert json.loads(result.stdout.splitlines()[-1]) == [False, True]


# ---------------------------------------------------------------------------
# Sort
# ---------------------------------------------------------------------------


async def test_date_time_sort_is_chronological_both_ways(corpus, retrieval):
    await _seed_timeline(corpus)
    await corpus.add("absent", "event", {"label": "x"})
    await corpus.add("null", "event", {"at": None})
    order = [name for name, _ in _TIMELINE]
    last = corpus.names(sorted([corpus.ids["absent"], corpus.ids["null"]]))

    ascending = await _catalog(retrieval, sort_by="tier3:at", sort_order="asc")
    descending = await _catalog(retrieval, sort_by="tier3:at", sort_order="desc")

    assert corpus.names(ascending) == order + last
    assert corpus.names(descending) == order[::-1] + last


async def test_equal_instants_tie_by_id_and_page_once(corpus, retrieval):
    """Two spellings of one instant tie; every page boundary still falls cleanly."""
    await _seed_timeline(corpus)
    for index, at in enumerate(
        ["2026-12-11T21:02:15.000Z", "2026-12-11T15:02:15-06:00", "2026-12-12T07:02:15+10:00"]
    ):
        await corpus.add(f"same_{index}", "event", {"at": at})
    tied = sorted(corpus.ids[n] for n in ("whole", "same_0", "same_1", "same_2"))

    for direction in ("asc", "desc"):
        whole = await _catalog(retrieval, sort_by="tier3:at", sort_order=direction)
        start = whole.index(tied[0])
        assert whole[start : start + 4] == tied
        paged: list[str] = []
        for offset in range(0, len(whole), 2):
            paged += await _catalog(
                retrieval, sort_by="tier3:at", sort_order=direction, limit=2, offset=offset
            )
        assert paged == whole
        assert len(set(paged)) == len(corpus.ids)


async def test_unparseable_legacy_values_sort_with_the_absent(corpus, retrieval):
    """Text order would put "0" first ascending and "yesterday" first descending."""
    await _seed_timeline(corpus)
    await corpus.add("absent", "event", {"label": "x"})
    await corpus.add_legacy("word", "event", {"at": "yesterday"})
    await corpus.add_legacy("zoneless", "event", {"at": "0001-01-01T00:00:00"})
    await corpus.add_legacy("impossible", "event", {"at": "2026-02-30T00:00:00Z"})
    await corpus.add_legacy("number", "event", {"at": 5})
    order = [name for name, _ in _TIMELINE]
    rest = ("absent", "word", "zoneless", "impossible", "number")
    last = corpus.names(sorted(corpus.ids[n] for n in rest))

    ascending = await _catalog(retrieval, sort_by="tier3:at", sort_order="asc")
    descending = await _catalog(retrieval, sort_by="tier3:at", sort_order="desc")

    assert corpus.names(ascending) == order + last
    assert corpus.names(descending) == order[::-1] + last


async def test_date_sort_puts_legacy_values_last(corpus, retrieval):
    await corpus.add("b", "event", {"due": "2026-03-01"})
    await corpus.add("a", "event", {"due": "2026-01-15"})
    await corpus.add_legacy("bad", "event", {"due": "2026-02-30"})
    ascending = await _catalog(retrieval, sort_by="tier3:due", sort_order="asc")
    descending = await _catalog(retrieval, sort_by="tier3:due", sort_order="desc")
    assert corpus.names(ascending) == ["a", "b", "bad"]
    assert corpus.names(descending) == ["b", "a", "bad"]


@pytest.mark.parametrize("field", ["at", "due"])
async def test_sort_over_disagreeing_declarations_is_refused(retrieval, field):
    with pytest.raises(SAGEError) as excinfo:
        await _catalog(retrieval, doc_type=None, sort_by=f"tier3:{field}")
    assert excinfo.value.code == "invalid_parameter"
    assert "doc_type" in excinfo.value.detail["constraint"]


async def test_sort_on_a_plain_string_stays_textual(corpus, retrieval):
    """Control: ``note`` declares ``at`` without a format, so it orders as text."""
    await corpus.add("utc", "note", {"at": "2026-12-11T21:02:14Z"})
    await corpus.add("local", "note", {"at": "2026-12-11T15:02:15-06:00"})
    ids = await _catalog(retrieval, doc_type="note", sort_by="tier3:at", sort_order="asc")
    assert corpus.names(ids) == ["local", "utc"]


@pytest.mark.parametrize("field", ["mixed", "untyped", "link"])
async def test_only_a_string_declared_a_date_is_temporal(corpus, retrieval, field):
    """A field admitting another type, or declaring none, keeps text semantics.

    So does one declaring another format. Text order puts the later moment
    first, so reading the field as a date would reverse the sort.
    """
    await corpus.add_legacy("earlier", "event", {field: "2026-12-11T21:02:14Z"})
    await corpus.add_legacy("later", "event", {field: "2026-12-11T15:02:15-06:00"})
    ids = await _catalog(retrieval, sort_by=f"tier3:{field}", sort_order="asc")
    assert corpus.names(ids) == ["later", "earlier"]

    assert await _catalog(retrieval, tier3={field: "2026-12-11T21:02:15Z"}) == []
    with pytest.raises(SAGEError) as excinfo:
        await _catalog(retrieval, tier3={field: {"gte": "2026-01-01T00:00:00Z"}})
    assert excinfo.value.code == "invalid_filter_shape"


# ---------------------------------------------------------------------------
# Exact match
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "literal",
    [
        "2026-12-11T15:02:15-06:00",
        "2026-12-11T21:02:15Z",
        "2026-12-11T21:02:15.000z",
        "2026-12-12T02:32:15+05:30",
        "2026-12-11T17:32:15-03:30",
    ],
)
async def test_exact_filter_matches_every_spelling_of_the_instant(corpus, retrieval, literal):
    await _seed_timeline(corpus)
    assert corpus.names(await _catalog(retrieval, tier3={"at": literal})) == ["whole"]


async def test_exact_filter_distinguishes_beyond_microseconds(corpus, retrieval):
    """Comparison is exact, not rounded to the store's timestamp resolution."""
    await corpus.add("a", "event", {"at": "2026-12-11T21:02:15.1234567Z"})
    await corpus.add("b", "event", {"at": "2026-12-11T21:02:15.1234568Z"})
    ids = await _catalog(retrieval, tier3={"at": "2026-12-11T21:02:15.12345670Z"})
    assert corpus.names(ids) == ["a"]


async def test_unnarrowed_exact_filter_keeps_text_equality_elsewhere(corpus, retrieval):
    """``note`` declares ``at`` as plain text: only its identical spelling matches."""
    await corpus.add("event", "event", {"at": "2026-12-11T21:02:15Z"})
    await corpus.add("same_text", "note", {"at": "2026-12-11T15:02:15-06:00"})
    await corpus.add("other_text", "note", {"at": "2026-12-11T21:02:15Z"})
    ids = await _catalog(retrieval, doc_type=None, tier3={"at": "2026-12-11T15:02:15-06:00"})
    assert set(corpus.names(ids)) == {"event", "same_text"}


@pytest.mark.parametrize("stored", ["2026-12-11", "2026-12-11T21:02:15"])
async def test_near_miss_legacy_value_is_found_by_its_text(corpus, retrieval, stored):
    """A date alone, or a date-time without a timezone, in a date-time field."""
    await corpus.add("sound", "event", {"at": "2026-12-11T21:02:15Z"})
    await corpus.add_legacy("near_miss", "event", {"at": stored})
    assert corpus.names(await _catalog(retrieval, tier3={"at": stored})) == ["near_miss"]


async def test_date_time_literal_reads_a_date_field_as_text(corpus, retrieval):
    """Unnarrowed, only the doc_type declaring a date-time matches by instant."""
    await corpus.add("milestone", "milestone", {"due": "2026-12-11T21:02:15Z"})
    await corpus.add_legacy("legacy", "event", {"due": "2026-12-11T21:02:15Z"})
    same = await _catalog(retrieval, doc_type=None, tier3={"due": "2026-12-11T21:02:15Z"})
    other = await _catalog(retrieval, doc_type=None, tier3={"due": "2026-12-11T15:02:15-06:00"})
    assert set(corpus.names(same)) == {"milestone", "legacy"}
    assert corpus.names(other) == ["milestone"]


async def test_malformed_literal_finds_the_legacy_value_by_text(corpus, retrieval):
    await _seed_timeline(corpus)
    await corpus.add_legacy("word", "event", {"at": "yesterday"})
    assert corpus.names(await _catalog(retrieval, tier3={"at": "yesterday"})) == ["word"]
    assert "word" not in corpus.names(await _catalog(retrieval, tier3={"at": _TIMELINE[2][1]}))


async def test_null_filter_is_unchanged(corpus, retrieval):
    await _seed_timeline(corpus)
    await corpus.add("null", "event", {"at": None})
    await corpus.add("absent", "event", {"label": "x"})
    ids = await _catalog(retrieval, tier3={"at": None})
    assert set(corpus.names(ids)) == {"null", "absent"}


async def test_facets_keep_counting_stored_text(corpus, retrieval):
    await corpus.add("a", "event", {"at": "2026-12-11T21:02:15Z"})
    await corpus.add("b", "event", {"at": "2026-12-11T15:02:15-06:00"})
    response = await retrieval.discover(
        DiscoverRequest(
            mode=RetrievalMode.CATALOG,
            target=RetrievalTarget.FACETS,
            facet_fields=["tier3:at"],
            filters=RetrievalFilters(doc_type="event"),
        )
    )
    assert response.results[0].total_distinct == 2


# ---------------------------------------------------------------------------
# Range
# ---------------------------------------------------------------------------

_WHOLE_LOCAL = "2026-12-11T15:02:15-06:00"
_LATE = "2026-12-11T21:02:16Z"


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [
        ({"gte": _WHOLE_LOCAL}, ["whole", "micros", "millis", "late_local"]),
        ({"gt": _WHOLE_LOCAL}, ["micros", "millis", "late_local"]),
        ({"lte": _WHOLE_LOCAL}, ["previous_day_utc", "early", "whole"]),
        ({"lt": _WHOLE_LOCAL}, ["previous_day_utc", "early"]),
        ({"gte": _WHOLE_LOCAL, "lt": _LATE}, ["whole", "micros", "millis"]),
        ({"gt": _WHOLE_LOCAL, "lte": _LATE}, ["micros", "millis", "late_local"]),
        ({"gt": _LATE, "lt": _WHOLE_LOCAL}, []),
    ],
)
async def test_date_time_range_compares_instants(corpus, retrieval, bounds, expected):
    await _seed_timeline(corpus)
    await corpus.add("absent", "event", {"label": "x"})
    ids = await _catalog(retrieval, tier3={"at": bounds}, sort_by="tier3:at")
    assert corpus.names(ids) == expected


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [
        ({"gte": "2026-02-01"}, {"feb", "mar"}),
        ({"gt": "2026-02-01"}, {"mar"}),
        ({"lte": "2026-02-01"}, {"jan", "feb"}),
        ({"lt": "2026-02-01"}, {"jan"}),
        ({"gte": "2026-01-15", "lt": "2026-03-01"}, {"jan", "feb"}),
    ],
)
async def test_date_range(corpus, retrieval, bounds, expected):
    for name, due in [("jan", "2026-01-15"), ("feb", "2026-02-01"), ("mar", "2026-03-01")]:
        await corpus.add(name, "event", {"due": due})
    await corpus.add_legacy("bad", "event", {"due": "2026-02-30"})
    ids = await _catalog(retrieval, tier3={"due": bounds})
    assert set(corpus.names(ids)) == expected


async def test_no_range_returns_a_legacy_value(corpus, retrieval):
    await _seed_timeline(corpus)
    for name, at in [("word", "yesterday"), ("zoneless", "2026-12-11T21:02:15"), ("number", 5)]:
        await corpus.add_legacy(name, "event", {"at": at})
    everything = {"at": {"gte": "0001-01-01T00:00:00Z"}}
    ids = await _catalog(retrieval, tier3=everything)
    assert set(corpus.names(ids)) == {name for name, _ in _TIMELINE}


async def test_unnarrowed_range_reaches_only_declaring_doc_types(corpus, retrieval):
    await corpus.add("event", "event", {"seen": "2026-12-11T21:02:15Z"})
    await corpus.add("loose", "loose", {"seen": "2026-12-11T21:02:15Z"})
    ids = await _catalog(retrieval, doc_type=None, tier3={"seen": {"gte": "2026-01-01T00:00:00Z"}})
    assert corpus.names(ids) == ["event"]


async def test_range_agrees_across_every_search_mode(corpus, retrieval):
    """The keyword ``*`` listing, the content pre-filter and the facet slice
    select the documents catalog mode selects."""
    await _seed_timeline(corpus)
    tier3 = {"at": {"gte": _WHOLE_LOCAL, "lt": _LATE}}
    filters = RetrievalFilters(doc_type="event", tier3_metadata=tier3)
    catalog = set(await _catalog(retrieval, tier3=tier3))
    assert set(corpus.names(list(catalog))) == {"whole", "micros", "millis"}

    listing = await retrieval.discover(
        DiscoverRequest(mode=RetrievalMode.KEYWORD, query="*", filters=filters, limit=50)
    )
    assert {hit.document.id for hit in listing.results} == catalog

    for mode in (RetrievalMode.SEMANTIC, RetrievalMode.KEYWORD):
        request = DiscoverRequest(mode=mode, query="body", filters=filters, limit=50)
        prefilter, _ = await retrieval._content_filters(request)
        assert set(prefilter["document_id"]) == catalog
        response = await retrieval.discover(request)
        assert {hit.document.id for hit in response.results} <= catalog

    facets = await retrieval.discover(
        DiscoverRequest(
            mode=RetrievalMode.CATALOG,
            target=RetrievalTarget.FACETS,
            facet_fields=["doc_type"],
            filters=filters,
        )
    )
    assert facets.results[0].values == {"event": 3}


@pytest.mark.parametrize(
    ("tier3", "doc_type"),
    [
        ({"at": {"gte": "yesterday"}}, "event"),
        ({"at": {"gte": "2026-12-11T21:02:15"}}, "event"),
        ({"at": {"gte": "2026-12-11"}}, "event"),
        ({"at": {"gte": None}}, "event"),
        ({"at": {"gte": 5}}, "event"),
        ({"at": {}}, "event"),
        ({"at": {"after": "2026-12-11T21:02:15Z"}}, "event"),
        ({"at": {"gte": "2026-12-11T21:02:15Z", "any": ["x"]}}, "event"),
        ({"at": {"contains": "2026-12-11T21:02:15Z"}}, "event"),
        ({"due": {"gte": "2026-12-11T21:02:15Z"}}, "event"),
        ({"due": {"lt": "2026-02-30"}}, "event"),
        ({"label": {"gte": "2026-12-11"}}, "event"),
        ({"count": {"gte": 1}}, "event"),
        ({"times": {"gte": "2026-12-11T21:02:15Z"}}, "event"),
        ({"times": {"contains": "noon"}}, "event"),
        ({"nowhere": {"gte": "2026-12-11"}}, None),
        ({"at": {"gte": "2026-12-11T21:02:15Z"}}, None),
        ({"due": {"gte": "2026-12-11"}}, None),
    ],
)
async def test_a_range_that_cannot_be_answered_is_refused(retrieval, tier3, doc_type):
    with pytest.raises(SAGEError) as excinfo:
        await _catalog(retrieval, doc_type=doc_type, tier3=tier3)
    assert excinfo.value.code == "invalid_filter_shape"


async def test_object_field_keeps_its_literal_filter(corpus, retrieval):
    """Control: a dict on an object-typed field is a literal, range-shaped or not."""
    await corpus.add("a", "event", {"detail": {"gte": "x"}})
    await corpus.add("b", "event", {"detail": {"gte": "y"}})
    ids = await _catalog(retrieval, tier3={"detail": {"gte": "x"}})
    assert corpus.names(ids) == ["a"]


async def test_object_literal_survives_a_temporal_declaration_elsewhere(corpus, retrieval):
    """``milestone`` declares ``detail`` as a date-time; an object literal still matches."""
    await corpus.add("a", "event", {"detail": {"name": "x"}})
    ids = await _catalog(retrieval, doc_type=None, tier3={"detail": {"name": "x"}})
    assert corpus.names(ids) == ["a"]


# ---------------------------------------------------------------------------
# Both surfaces
# ---------------------------------------------------------------------------


class Surfaces:
    """One vault served by MCP and by the Core API at once."""

    def __init__(self, client: AsyncClient, services: object, root: Path) -> None:
        self._client = client
        self.services = services
        self.root = root

    async def mcp(self, tool: str, **arguments: object) -> dict:
        result = await mcp.call_tool(tool, {"vault_id": VAULT_ID, **arguments})
        block = result[0]
        assert isinstance(block, TextContent)
        return json.loads(block.text)

    async def rest(self, route: str, **kwargs: object) -> dict:
        response = await self._client.post(f"/sage_vaults/{VAULT_ID}/{route}", **kwargs)
        if response.headers["content-type"].startswith("text/event-stream"):
            events = [
                line.removeprefix("data:") for line in response.text.splitlines() if "data:" in line
            ]
            return json.loads(events[-1])
        return response.json()

    def source(self, name: str) -> Path:
        path = self.root / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {name}\n\nBody {name}.")
        return path


@pytest.fixture
async def surfaces(temporal_config, tmp_vault_dir):
    app = create_app(config=temporal_config)
    async with initialize_services_for_test(
        temporal_config,
        content_store=StubContentStore(),
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    ) as services:
        mcp_vaults[VAULT_ID] = services
        app.state.vault_registry = {VAULT_ID: services}
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                yield Surfaces(client, services, tmp_vault_dir / "sources")
        finally:
            mcp_vaults.pop(VAULT_ID, None)


def _ingest_body(path: Path, at: str, **extra: object) -> dict:
    return {
        "source": str(path),
        "source_type": "markdown",
        "metadata": {"doc_type": "event"},
        "tier3_metadata": {"at": at},
        **extra,
    }


async def _ingest(surfaces: Surfaces, surface: str, name: str, at: str, **extra: object) -> dict:
    body = _ingest_body(surfaces.source(name), at, **extra)
    if surface == "mcp":
        return await surfaces.mcp("ingest_document", **body)
    answer = await surfaces.rest("documents", json=body)
    return answer.get("document", answer)


def _code(body: dict) -> str | None:
    return body.get("error") or body.get("code")


@pytest.mark.parametrize("surface", ["mcp", "rest"])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_ingest_and_dry_run_enforce_the_format(surfaces, surface, dry_run):
    bad = await _ingest(surfaces, surface, "bad", "2026-12-11T21:02:15", dry_run=dry_run)
    assert _code(bad) == "tier3_schema_violation", bad
    assert bad["detail"]["path"] == "$.at"
    good = await _ingest(surfaces, surface, "good", "2026-12-11T15:02:15-06:00", dry_run=dry_run)
    assert _code(good) is None, good
    if not dry_run:
        assert good["tier3_metadata"] == {"at": "2026-12-11T15:02:15-06:00"}


@pytest.mark.parametrize("surface", ["mcp", "rest"])
async def test_bulk_ingest_enforces_the_format_per_file(surfaces, surface):
    entries = [
        {
            "parsed_metadata": {"title": name, "doc_type": "event"},
            "tier3_metadata": {"at": at},
        }
        for name, at in [("good", "2026-12-11T21:02:15Z"), ("bad", "yesterday")]
    ]
    paths = [surfaces.source(name) for name in ("good", "bad")]
    if surface == "mcp":
        files = [
            {"file_path": str(path), "source_type": "markdown", **entry}
            for path, entry in zip(paths, entries, strict=True)
        ]
        result = await surfaces.mcp("bulk_ingest_document", files=files)
    else:
        result = await surfaces.rest(
            "documents:batch",
            files=[("files", (p.name, p.read_bytes(), "text/markdown")) for p in paths],
            data={"metadata": json.dumps({"files": entries})},
        )
    assert result["error_count"] == 1, result
    assert "tier3_schema_violation" in json.dumps(result["errors"]), result
    docs, _ = await surfaces.services.graph_store.query_documents()
    assert [d.tier3_metadata for d in docs] == [{"at": "2026-12-11T21:02:15Z"}]


@pytest.mark.parametrize("surface", ["mcp", "rest"])
async def test_metadata_patch_enforces_the_format(surfaces, surface):
    created = await _ingest(surfaces, surface, "doc", "2026-12-11T21:02:15Z")
    doc_id = created["id"]

    async def patch(at: str | None) -> str:
        items = [{"document_id": doc_id, "tier3_metadata": {"set": {"at": at}}}]
        if surface == "mcp":
            return json.dumps(await surfaces.mcp("update_metadata", items=items))
        return json.dumps(await surfaces.rest("metadata", json={"items": items}))

    async def stored() -> dict:
        return (await surfaces.services.graph_store.get_document(doc_id)).tier3_metadata

    refused = await patch("2026-12-11T21:02:15")
    assert "tier3_schema_violation" in refused
    assert temporal.EXPECTATIONS["date-time"] in refused
    assert await stored() == {"at": "2026-12-11T21:02:15Z"}
    for accepted in ("2026-12-11T15:02:16-06:00", None):
        assert "tier3_schema_violation" not in await patch(accepted)
        assert await stored() == {"at": accepted}


async def test_sort_match_and_range_answer_alike_on_both_surfaces(surfaces):
    for name, at in _TIMELINE:
        created = await _ingest(surfaces, "mcp", name, at)
        assert _code(created) is None, created

    async def both(arguments: dict) -> list[str]:
        answers = [
            await surfaces.mcp("search", **arguments),
            await surfaces.rest("discover", json=arguments),
        ]
        spelled = [
            [hit["document"]["tier3_metadata"]["at"] for hit in body["results"]] for body in answers
        ]
        assert spelled[0] == spelled[1]
        return spelled[0]

    base = {"mode": "catalog", "sort_by": "tier3:at"}

    def narrowed(value: object) -> dict:
        return {**base, "filters": {"doc_type": "event", "tier3_metadata": {"at": value}}}

    assert await both({**base, "filters": {"doc_type": "event"}}) == [at for _, at in _TIMELINE]
    assert await both(narrowed(_WHOLE_LOCAL)) == ["2026-12-11T21:02:15Z"]
    assert await both(narrowed({"gt": _WHOLE_LOCAL, "lt": _LATE})) == [
        "2026-12-11T21:02:15.000001Z",
        "2026-12-11T21:02:15.786Z",
    ]


@pytest.mark.parametrize(
    ("code", "arguments"),
    [
        (
            "invalid_filter_shape",
            {"filters": {"doc_type": "event", "tier3_metadata": {"at": {"gte": "yesterday"}}}},
        ),
        (
            "invalid_filter_shape",
            {"filters": {"doc_type": "event", "tier3_metadata": {"label": {"gte": "a"}}}},
        ),
        ("invalid_parameter", {"sort_by": "tier3:at"}),
    ],
)
async def test_refusals_match_on_both_surfaces(surfaces, code, arguments):
    arguments = {"mode": "catalog", **arguments}
    from_mcp = await surfaces.mcp("search", **arguments)
    from_rest = await surfaces.rest("discover", json=arguments)
    assert from_mcp["error"] == from_rest["code"] == code
    assert from_mcp["message"] == from_rest["message"]
    assert from_mcp["detail"] == from_rest["detail"]
