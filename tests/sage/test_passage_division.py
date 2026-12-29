"""Exact passage boundaries for fresh and stored text."""

import ast
from pathlib import Path

from sage.adapters.stubs import StubEmbeddingProvider
from sage.source_adapters.base import HeadingNode, ProjectedPassage, ProjectionResult
from tests.sage.test_passage_bound_migration import OVERSIZE, _doc


class Bytes:
    max_input_tokens = 16

    def count_tokens(self, text):
        return len(text.encode())


def cases():
    def projection(text="", headings=(), **kwargs):
        return ProjectionResult(
            text=text,
            headings=list(headings),
            content_hash="sha256:example",
            adapter_version="1",
            title="Tides",
            **kwargs,
        )

    yield (
        projection(
            headings=[HeadingNode(1, "Bay", "Bay", "low"), HeadingNode(1, "Bay", "Bay", "high")],
            preamble="Dawn",
        ),
        [
            (0, "", "Dawn", None),
            (1, "Bay", "# Bay\n\nlow", None),
            (2, "Bay", "# Bay\n\nhigh", None),
        ],
    )
    yield (
        projection("a" * 11 + "\r\n\r" + "b" * 12 + "\r\r" + "c" * 8),
        [
            (0, "", "a" * 11 + "\r\n\r", None),
            (0, "", "b" * 12 + "\r\r", None),
            (0, "", "c" * 8, None),
        ],
    )
    yield projection("波" * 6), [(0, "", "波" * 5, None), (0, "", "波", None)]
    # Ten path bytes and two separator bytes leave exactly four.
    yield (
        projection(
            headings=[
                HeadingNode(1, "abcdef", "h" * 10, ""),
                HeadingNode(1, "abcdef", "h" * 11, ""),
            ]
        ),
        [(0, "h" * 10, "# ab", None), (0, "h" * 10, "cdef", None), (1, "h" * 11, "# abcdef", None)],
    )
    yield (
        projection(passages=[ProjectedPassage("Row", "display", "authored", 3)]),
        [(3, "Row", "display", "authored")],
    )


def shape(chunks):
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert all(c.document_id == OVERSIZE for c in chunks)
    return [(c.section_index, c.heading_path, c.content, c.keyword_content) for c in chunks]


def test_division_output_is_unchanged(ingestion_service):
    ingestion_service._embedding = Bytes()
    for projection, expected in cases():
        assert shape(ingestion_service._chunk_projection(OVERSIZE, projection)) == expected


async def test_stored_passages_divide_like_a_fresh_document(
    ingestion_service, graph_store, stub_content_store
):
    await graph_store.insert_document(_doc(OVERSIZE))
    # Mixed line endings, multibyte text, then the quarter-budget heading.
    _, mixed, multibyte, crowded, _ = cases()
    for projection, expected in (mixed, multibyte, crowded):
        ingestion_service._embedding = StubEmbeddingProvider(max_input_tokens=4096)
        stored = ingestion_service._chunk_projection(OVERSIZE, projection)
        assert len(stored) < len(expected)
        for c in stored:
            c.indexed_structure = f"reef-{c.section_index}"
        await stub_content_store.index_chunks(OVERSIZE, stored)
        ingestion_service._embedding = StubEmbeddingProvider(max_input_tokens=16)
        assert await ingestion_service._divide_stored_passages(OVERSIZE)
        actual = await stub_content_store.get_all_chunks(OVERSIZE)
        assert shape(actual) == expected
        for c in actual:
            assert c.indexed_structure == f"reef-{c.section_index}"


def test_no_script_builds_a_hollow_ingestion_service():
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    assert (scripts / "sage_recovery/inspect_inputs.py").is_file()
    for path in scripts.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "__new__"
            ):
                assert ast.unparse(node.func.value).split(".")[-1] != "IngestionService", path
                assert not (
                    ast.unparse(node.func.value) == "object"
                    and node.args
                    and ast.unparse(node.args[0]).split(".")[-1] == "IngestionService"
                ), path


def test_functions_match_the_service(ingestion_service):
    from sage.services.passage_division import divide_projection, redivide_stored

    for projection, expected in cases():
        assert shape(divide_projection(Bytes(), OVERSIZE, projection)) == expected
        if projection.passages is None:
            original = ingestion_service._chunk_projection(OVERSIZE, projection)
            assert (
                shape(redivide_stored(Bytes(), OVERSIZE, original, split_paragraphs=False))
                == expected
            )


def test_redivision_carries_each_sections_fields():
    from sage.services.passage_division import divide_projection, redivide_stored

    # A store overwrites the document scalars on write, so read them before one.
    fields = ("indexed_structure", "doc_type", "lifecycle_status", "project")
    projection, expected = list(cases())[3]
    stored = divide_projection(StubEmbeddingProvider(max_input_tokens=4096), OVERSIZE, projection)
    for c in stored:
        for field in fields:
            setattr(c, field, f"{field}-{c.section_index}")
    divided = redivide_stored(Bytes(), OVERSIZE, stored, split_paragraphs=False)
    assert shape(divided) == expected and len(divided) > len(stored) > 1
    for c in divided:
        for field in fields:
            assert getattr(c, field) == f"{field}-{c.section_index}"


def test_cell_evidence_is_not_redivided(ingestion_service):
    from sage.services.passage_division import redivide_stored

    projection, _ = list(cases())[-1]
    stored = ingestion_service._chunk_projection(OVERSIZE, projection)
    assert redivide_stored(Bytes(), OVERSIZE, stored, split_paragraphs=False) is None
