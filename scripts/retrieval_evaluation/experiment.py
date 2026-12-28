"""Shared retrieval requests and document-level scoring."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from statistics import mean

from sage.adapters.interfaces import Chunk, SearchResult
from sage.models.schemas import DiscoverRequest
from sage.services.passage_division import Tokenizer, divide_projection
from sage.services.retrieval import RetrievalService
from sage.source_adapters.base import ProjectionResult
from sage.utils.keyword_fidelity_eval import reciprocal_rank, success_at_k


@dataclass(frozen=True)
class Query:
    id: str
    text: str
    type: str
    targets: list[str]
    sections: list[int] = field(default_factory=list)


def parse_queries(rows: list[dict]) -> list[Query]:
    def label(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())

    queries = []
    seen = set()
    if not isinstance(rows, list):
        raise ValueError("Expected a list of queries")
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"id", "text", "type", "targets", "sections"}:
            raise ValueError("Unexpected query fields")
        targets = row.get("targets")
        sections = row.get("sections", [])
        if (
            not all(label(row.get(k)) for k in ("id", "text", "type"))
            or row["id"] in seen
            or not isinstance(targets, list)
            or not targets
            or not all(map(label, targets))
            or not isinstance(sections, list)
            or not all(type(s) is int and s >= 0 for s in sections)
        ):
            raise ValueError("Invalid or duplicate judgment")
        seen.add(row["id"])
        queries.append(Query(**row))
    return queries


class Mode(StrEnum):
    RAW_SEMANTIC = "raw-semantic"
    RAW_HYBRID = "raw-hybrid"

    SERVICE_SEMANTIC = "service-semantic"
    SERVICE_HYBRID = "service-hybrid"

    async def served(self, service: RetrievalService, text: str, limit: int, filters: dict | None):
        return (
            await service.discover(
                DiscoverRequest(
                    mode="semantic",
                    query=text,
                    limit=limit,
                    filters=filters,
                    response_mode="full",
                    use_hybrid=self is Mode.SERVICE_HYBRID,
                )
            )
        ).results

    async def raw(
        self, service: RetrievalService, text: str, limit: int, filters: dict | None = None
    ) -> list[SearchResult]:
        (vector,) = await service._embedding.embed([text])
        if self is Mode.RAW_HYBRID:
            return await service._hybrid_rrf(vector, text, limit, filters=filters)
        return await service._content.search_semantic(
            vector,
            limit,
            filters=filters,
            demoted_lifecycle_statuses=service._config.lifecycle.displaced_states(),
        )


Treatment = Callable[[Tokenizer, str, ProjectionResult], list[Chunk]]


def whole_section(
    provider: Tokenizer, document_id: str, projection: ProjectionResult
) -> list[Chunk]:
    """Keep the same heading construction but remove the fixture's small budget."""

    class Wide:
        max_input_tokens = 2**31
        count_tokens = provider.count_tokens

    return divide_projection(Wide(), document_id, projection)


TREATMENTS: dict[str, Treatment] = {"production": divide_projection, "whole-section": whole_section}


def score(ranked_ids: list[str], query: Query, cutoffs: Sequence[int]) -> dict:
    relevant = set(query.targets)
    return {
        "rank": next((i for i, key in enumerate(ranked_ids, 1) if key in relevant), None),
        "rr": reciprocal_rank(ranked_ids, relevant),
        "success": {str(k): success_at_k(ranked_ids, relevant, k) for k in cutoffs},
    }


def summarize(queries: list[Query], results: dict, cutoffs: Sequence[int]) -> dict:
    groups = {}
    for query in queries:
        groups.setdefault(query.type, []).append(results[query.id])
    return {
        kind: {
            "count": len(rows),
            "mrr": mean(row["rr"] for row in rows),
            "success": {str(k): mean(row["success"][str(k)] for row in rows) for k in cutoffs},
        }
        for kind, rows in groups.items()
    }
