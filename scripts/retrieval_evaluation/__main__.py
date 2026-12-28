"""Run the fixed public collection in memory."""

import argparse
import asyncio
import json
import math
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import yaml

from sage.adapters.stubs import StubContentStore, StubEmbeddingProvider, StubGraphStore
from sage.config import VaultConfig
from sage.models.enums import SourceType
from sage.models.schemas import Document
from sage.services.document_surface import compose_document_surface, embedding_text
from sage.services.passage_split import embedding_input
from sage.services.retrieval import RetrievalService
from sage.services.vault_registry import VaultRegistryService
from sage.source_adapters.markdown_adapter import MarkdownAdapter

from .experiment import TREATMENTS, Mode, parse_queries, score, summarize

ROOT = Path(__file__).parent
NOT_ESTABLISHED = [
    "PostgreSQL text search, stemming and heading weight",
    "title, tag and abstract boosts",
    "recency and lifecycle order",
    "real embedding quality",
    "speed",
]


class ConceptEmbeddingProvider(StubEmbeddingProvider):
    def __init__(self, concepts: list[list[str]], bound: int) -> None:
        super().__init__(max_input_tokens=bound)
        self.concepts = concepts

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            words = Counter(re.findall(r"\w+", text.casefold()))
            counts = [sum(words[word] for word in axis) for axis in self.concepts]
            norm = math.hypot(*counts) or 1
            vectors.append([n / norm for n in counts])
        return vectors


async def evaluate() -> dict:
    fixture = yaml.safe_load((ROOT / "fixture.yaml").read_text())
    queries = parse_queries(fixture["queries"])
    cutoffs = fixture["cutoffs"]
    provider = ConceptEmbeddingProvider(fixture["concepts"], fixture["bound"])
    config = VaultConfig.model_validate(
        VaultRegistryService.get_default_config("example", "Example", "reader")
    )
    runs = {}
    for name, treatment in TREATMENTS.items():
        store = StubContentStore()
        service = RetrievalService(StubGraphStore(), store, provider, config)
        for key, filename in fixture["documents"].items():
            projection = await MarkdownAdapter().project(ROOT / "documents" / filename)
            chunks = treatment(provider, key, projection)
            vectors = await provider.embed(
                [embedding_input(c.heading_path, c.authored_content) for c in chunks]
            )
            for chunk, vector in zip(chunks, vectors, strict=True):
                chunk.embedding = vector
            await store.index_chunks(key, chunks)
            epoch = datetime(2000, 1, 1, tzinfo=UTC)
            doc = Document(
                id=key,
                title=projection.title,
                source_type=SourceType.MARKDOWN,
                source_path=filename,
                lifecycle_status="active",
                source_content_hash="sha256:" + projection.content_hash,
                adapter_version=projection.adapter_version,
                created_by="fixture",
                created_at=epoch,
                last_modified_by="fixture",
                updated_at=epoch,
            )
            surface = compose_document_surface(key, doc)
            (surface.embedding,) = await provider.embed([embedding_text(surface)])
            await store.upsert_document_surface(surface)
        runs[name] = {}
        for mode in (Mode.RAW_SEMANTIC, Mode.RAW_HYBRID):
            results = {}
            for query in queries:
                hits = await mode.raw(service, query.text, len(fixture["documents"]))
                ids = [hit.document_id for hit in hits]
                results[query.id] = {
                    **score(ids, query, cutoffs),
                    "ranked_ids": ids,
                    "title_only": bool(hits and hits[0].is_document_surface),
                }
            runs[name][mode] = {"queries": results, "summary": summarize(queries, results, cutoffs)}
    return {
        "settings": {
            "cutoffs": cutoffs,
            "bound": fixture["bound"],
            "concepts": fixture["concepts"],
        },
        "runs": runs,
        "not_established": NOT_ESTABLISHED,
    }


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(json.dumps(asyncio.run(evaluate()), sort_keys=True, allow_nan=False))
