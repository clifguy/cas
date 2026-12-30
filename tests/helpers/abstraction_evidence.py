"""Known authored fixture evidence for tests isolating scheduling/provider behavior."""

from sage.models.discovery import EvidencePackage
from sage.services.discovery_selection import select_discovery
from sage.source_adapters.structure import SourceFact


def authored_package(source_hash: str, text: str) -> EvidencePackage:
    return select_discovery(
        [SourceFact("document", "body", "fixture:0", 0, "string", text, text)],
        source_hash=source_hash,
        adapter_version="fixture-authored:1",
        tokenizer=lambda value: len(value.encode("utf-8")),
        tokenizer_identity="utf8-byte-tokens:1",
    )


async def seed_authored_evidence(content_store, doc, text: str) -> None:
    """Supply the same explicit provenance captured by a normal fixture ingest."""
    current = (
        await content_store._processing_store.get_document(doc.id)
        if hasattr(content_store, "_processing_store")
        else doc
    )
    attempt = current.processing_coverage.attempt
    if attempt < 1:
        attempt = await content_store.begin_processing_attempt(doc.id)
    assert await content_store.save_abstraction_evidence(
        doc.id, attempt, authored_package(doc.source_content_hash, text)
    )


def assert_only_authored_input(text, *forbidden: object) -> None:
    """A provider input carries source text and its context, never processing data.

    ``forbidden`` are the exact processing values of the evidence under test
    (source digest, inspected boundary, inspected counts). Whole-line structure is
    compared too, so a processing record cannot pass by using other wording. The one
    addition allowed is the fixed label naming the kinds of value a field holds.
    """
    import json
    import re

    kinds = "(?:numbers|dates|true/false values|identifiers)"
    listed = f"{kinds}(?:, {kinds})*(?: and {kinds})?"

    lines = str(text).splitlines()
    if lines and lines[0].startswith('{"region": '):
        for line in lines:
            row = json.loads(line)
            assert re.fullmatch(listed, row.pop("value_type", "numbers"))
            assert set(row) - {"structural_label", "authored_value"} == {
                "region",
                "field",
                "classification",
                "context",
            }
    else:
        note = rf"(?m)^(Source field: .*) \({listed}\)$"
        assert re.sub(note, r"\1", str(text)) == text.authored_text
    for value in forbidden:
        assert str(value) not in str(text)
