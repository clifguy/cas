from dataclasses import replace

import pytest

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import Chunk
from sage.adapters.stubs import SeededEmbeddingProvider
from sage.adapters.tokenization import MAX_TOKENIZATION_CHARACTERS
from sage.services.document_surface import compose_document_surface
from sage.services.passage_division import divide_sections
from sage.services.selective_embedding import reindex_passages
from sage.storage.postgres.graph_store import PostgresGraphStore
from scripts.private_evaluation.treatments import divide, parse_treatments, select
from tests.sage.conftest import pg_dsn, pg_pool, pg_schema  # noqa: F401
from tests.sage.test_postgres_graph_store import _doc


class Words(SeededEmbeddingProvider):
    max_input_tokens = 8

    def count_tokens(self, text):
        return len(text.split())


P = Words()
ROW = dict(name="fine-1", kind="smaller", allowance="production", paragraph_minimum=0)


def arm(**changes):
    row = {**ROW, **changes}
    if "tokens" in changes or row["kind"] == "production":
        del row["paragraph_minimum"]
    return parse_treatments([row])[0]


def chunk(text, i=0, heading=""):
    return Chunk(
        document_id="00000001_doc_1",
        heading_path=heading,
        content=text,
        chunk_index=i,
        section_index=i,
    )


def chosen(units, allowance="production"):
    return select(
        P,
        units,
        source_hash="sha256:" + "1" * 64,
        adapter_version="1",
        configuration={"selection": {"max_excerpts": 2}},
        title="Garden",
        allowance=allowance,
    )


def test_treatments_are_checked():
    assert arm(tokens=1, cap=2).cap == 2
    assert arm(name="a" * 40).paragraph_minimum == 0
    assert arm(kind="production", allowance="none").tokens is None
    for change in (
        dict(name=""),
        dict(name="a" * 41),
        dict(name="A"),
        dict(name="_"),
        dict(name="production"),
        dict(kind="other"),
        dict(allowance="other"),
        dict(extra=1),
        dict(cap=0),
        dict(cap=False),
        dict(paragraph_minimum=-1),
        dict(paragraph_minimum=True),
        dict(tokens=1),
        dict(kind="production", allowance="none"),
    ):
        with pytest.raises(ValueError):
            parse_treatments([{**ROW, **change}])
    for k in ROW:
        with pytest.raises(ValueError):
            parse_treatments([{a: b for a, b in ROW.items() if a != k}])
    for n in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            arm(tokens=n)
    with pytest.raises(ValueError):
        arm(kind="production")
    with pytest.raises(ValueError):
        arm(kind="production", allowance="none", cap=1)
    with pytest.raises(ValueError):
        parse_treatments([ROW, ROW])
    for rows in (None, {}, "", 1, [1], [None], ["fine"], [{**ROW, "name": 1}]):
        with pytest.raises(ValueError):
            parse_treatments(rows)


def test_units_cover_each_section_exactly():
    for sep in ("\n", "\r\n", "\r"):
        first = sep * 2 + "fern leaf" + sep * 2
        second = "blue rain" + sep * 2 + "thin ice"
        rows = [chunk(first), replace(chunk(second, 1), section_index=0), chunk("oak", 2)]
        for treatment in (arm(tokens=2), arm(), arm(paragraph_minimum=3)):
            units, omitted, _ = divide(P, treatment, rows)
            assert not omitted
            assert (units[-1].section_key, units[-1].start, units[-1].end, units[-1].text) == (
                2,
                0,
                3,
                "oak",
            )
            pos = 0
            for u in units[:-1]:
                assert (u.section_key, u.start, u.text) == (0, pos, (first + second)[pos : u.end])
                assert u.end > pos
                assert (first + second)[u.end - 1 : u.end + 1] != "\r\n"
                pos = u.end
            assert pos == len(first + second)
            if treatment.tokens:
                assert all(P.count_tokens(u.text) <= 2 for u in units)


def test_paragraph_minimum():
    a, b, c, d = "one two\n\n", "three\n\n", "four five six\n\n", "seven"

    def parts(n, text):
        return [u.text for u in divide(P, arm(paragraph_minimum=n), [chunk(text)])[0]]

    assert parts(0, a + b + c + d) == [a, b, c, d]
    assert parts(3, a + b + c + d) == [a + b, c + d]
    assert parts(3, a + b + c + "red blue green\n\n" + d) == [a + b, c, "red blue green\n\n" + d]
    assert parts(8, a + b) == [a + b]
    assert parts(8, "one two three four five six seven eight\n\nlast") == [
        "one two three four five six seven eight\n\n",
        "last",
    ]
    assert parts(0, "\n\n" + a + " \n\n" + b) == ["\n\n" + a + " \n\n", b]
    # Ten words together, against a bound of eight.
    assert parts(7, "a b c\n\nd e f g h i\n\nj") == ["a b c\n\n", "d e f g h i\n\nj"]


def test_the_heading_counts_against_the_bound():
    units, _, _ = divide(
        P, arm(), [chunk("one two three four five six seven", heading="Long path")]
    )
    assert [u.text for u in units] == ["one two three four five six ", "seven"]
    assert all(u.heading_path == "Long path" for u in units)
    units, _, _ = divide(P, arm(tokens=2), [chunk("red leaf\n\nblue sky", heading="Tree")])
    assert [u.text for u in units] == ["red leaf\n\n", "blue sky"]
    units, _, marks = divide(P, arm(), [chunk("red\n\nblue", heading="a b c d e f")])
    assert not marks and [u.text for u in units] == ["red\n\n", "blue"]


def test_equal_text_in_two_places_stays_two_units():
    units, _, _ = divide(P, arm(), [chunk("red\n\nred"), chunk("red", 1)])
    assert [(u.section_key, u.start, u.production_index) for u in units if u.text == "red"] == [
        (0, 5, None),
        (1, 0, 1),
    ]
    text = "red\n\none two three four five six seven eight\n\nred\n\nblue"
    rows = divide_sections(P, "00000001_doc_1", [("", text)])
    units, _, _ = divide(P, arm(), rows)
    assert [(u.start, u.end, u.production_index) for u in units if u.text == "red\n\n"] == [
        (0, 5, 0),
        (46, 51, None),
    ]


def test_combined_does_not_repeat_a_production_passage():
    units, _, _ = divide(P, arm(kind="combined"), [chunk("red\n\nblue"), chunk("gold", 1)])
    assert [(u.text, u.production_index) for u in units] == [
        ("red\n\nblue", 0),
        ("red\n\n", None),
        ("blue", None),
        ("gold", 1),
    ]


def test_the_cap_spreads_and_reports():
    rows = [chunk("red\n\nblue\n\ngold\n\ngreen"), chunk("grey", 1)]
    units, omitted, _ = divide(P, arm(cap=3), rows)
    assert ([u.text for u in units], omitted) == (["red\n\n", "gold\n\n", "grey"], 2)
    assert chosen(units) == {1}
    units, omitted, _ = divide(P, arm(kind="combined", cap=1), rows)
    assert ([u.production_index for u in units], units[1].text, omitted) == (
        [0, None, 1],
        "gold\n\n",
        3,
    )


def test_crowded_headings_and_cells_keep_production_passages():
    for heading, t in [("a b c d e f g", arm()), ("a b c d e", arm(tokens=4))]:
        units, _, marks = divide(P, t, [chunk("red\n\nblue", heading=heading)])
        assert [u.production_index for u in units] == [0] and "crowded_heading" in marks
    # Blank, so it costs no words and only its length can crowd out the text.
    endless = " " * MAX_TOKENIZATION_CHARACTERS
    units, _, marks = divide(P, arm(), [chunk("red\n\nblue", heading=endless)])
    assert [u.production_index for u in units] == [0] and "crowded_heading" in marks
    units, _, marks = divide(
        P, arm(), [chunk("red\n\nblue"), replace(chunk("display", 1), keyword_content="")]
    )
    assert [u.production_index for u in units] == [0, 1] and "cell_evidence" in marks


def test_the_allowance_changes_what_is_embedded():
    rows = [chunk("red petals\n\nblue sky\n\ngold answer")]
    units, _, _ = divide(P, arm(), rows)
    assert chosen(units) == {1}
    assert chosen(units, "none") == {0, 1, 2}
    assert chosen(divide(P, arm(kind="production", allowance="none"), rows)[0]) == {0}
    both, _, _ = divide(P, arm(kind="combined"), rows)
    assert chosen(both) == {2} and both[2].production_index is None
    words = "one two three four five six"
    for heading, expected in [("", {0}), ("a b", {0}), ("a b c", set())]:
        crowded, _, _ = divide(
            P, arm(kind="production", allowance="none"), [chunk(words, heading=heading)]
        )
        assert chosen(crowded, "none") == expected


def test_cell_text_is_what_is_embedded():
    rows = [
        replace(chunk("display " * 10), keyword_content="blue sky"),
        replace(chunk("bright sun", 1), keyword_content=""),
    ]
    units, _, _ = divide(P, arm(), rows)
    assert [u.embed_text for u in units] == ["blue sky", ""]
    empty = [replace(c, content="", section_index=0) for c in rows]
    assert [u.production_index for u in divide(P, arm(), empty)[0]] == [0, 1]
    for allowance in ("none", "production"):
        assert chosen(units, allowance) == {0}
    long_cell = replace(chunk("short"), keyword_content="word " * 9)
    assert chosen(divide(P, arm(), [long_cell])[0], "none") == set()


@pytest.mark.parametrize(
    "heading, limits, expected",
    [("", dict(max_excerpts=2), {1, 3}), ("a b c", dict(max_tokens=12), {0})],
)
async def test_selection_equals_production(pg_pool, heading, limits, expected):  # noqa: F811
    doc = _doc(1, title="Garden")
    await PostgresGraphStore(pg_pool).insert_document(doc)
    store = PostgresContentStore(pg_pool)
    rows = [
        chunk(t, i, heading)
        for i, t in enumerate(["red petals", "blue sky", "gold answer", "blue sky"])
    ]
    config = {"selection": limits}
    await reindex_passages(store, P, doc, rows, configuration=config)
    async with pg_pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT chunk_index FROM chunks WHERE document_id = %s AND embedding IS NOT NULL",
            (doc.id,),
        )
        actual = {i for (i,) in await cursor.fetchall()}
    units, _, _ = divide(P, arm(kind="production", allowance="none"), rows)
    assert (
        select(
            P,
            units,
            source_hash=doc.source_content_hash,
            adapter_version=doc.adapter_version,
            configuration=config,
            title=compose_document_surface(doc.id, doc).matchable,
            allowance="production",
        )
        == actual
        == expected
    )
