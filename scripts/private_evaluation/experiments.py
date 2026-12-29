"""The experiments a private run may name, and what each one is handed."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .evidence import QueryLog
from .refusals import Reason, Refused
from .settings import Settings
from .storage import DisposableServer, Population, SourceReader


@dataclass(frozen=True)
class RunContext:
    settings: Settings
    queries: list[dict[str, Any]]
    population: Population
    source: SourceReader
    server: DisposableServer
    log: QueryLog


async def check_population(context: RunContext) -> None:
    """Record whether each query's judged targets are in the chosen population."""
    for query in context.queries:
        targets = query.get("targets")
        if (
            not isinstance(targets, list)
            or not targets
            or not all(isinstance(t, str) and t for t in targets)
        ):
            raise Refused(Reason.EXPERIMENT_INPUT)
    if context.settings.parameters or context.settings.model is not None:
        raise Refused(Reason.EXPERIMENT_INPUT)
    async with await context.server.connect() as conn:
        await conn.execute("CREATE TABLE population (id text PRIMARY KEY)")
        async with conn.cursor() as cursor:
            await cursor.executemany(
                "INSERT INTO population VALUES (%s)",
                [(document["id"],) for document in context.population.documents],
            )
        for query in context.queries:
            rows = await conn.execute(
                "SELECT id FROM population WHERE id = ANY(%s)", (query["targets"],)
            )
            present = {row[0] for row in await rows.fetchall()}
            found = {
                "present": [t for t in query["targets"] if t in present],
                "absent": [t for t in query["targets"] if t not in present],
            }
            if found["absent"]:
                context.log.excluded(query["id"], "target_outside_population", found)
            else:
                context.log.scored(query["id"], found)


async def retrieval_baseline(context: RunContext) -> None:
    from .baseline import retrieval_baseline as run

    await run(context)


async def passage_treatments(context: RunContext) -> None:
    from .comparing import passage_treatments as run

    await run(context)


def _baseline(settings, queries):
    from .baseline import validate

    validate(settings, queries)


def _treatments(settings, queries):
    from .comparing import validate

    validate(settings, queries)


def _comparison(settings, queries):
    from .methodology import validate

    validate(settings, queries)


async def passage_comparison(context: RunContext) -> None:
    from .methodology import run

    await run(context)


async def ranking_variants(context: RunContext) -> None:
    from .ranking import ranking_variants as run

    await run(context)


def _ranking(settings, queries):
    from .ranking import validate

    validate(settings, queries)


VALIDATORS = {
    "passage-comparison": _comparison,
    "retrieval-baseline": _baseline,
    "passage-treatments": _treatments,
    "ranking-variants": _ranking,
}

#: The names a run's settings may use.
REGISTRY: dict[str, Callable[[RunContext], Awaitable[None]]] = {
    "passage-comparison": passage_comparison,
    "population-check": check_population,
    "retrieval-baseline": retrieval_baseline,
    "passage-treatments": passage_treatments,
    "ranking-variants": ranking_variants,
}
