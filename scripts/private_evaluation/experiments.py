"""The experiments a private run may name, and what each one is handed."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cache import CacheIdentity, VectorCache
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
    cache_directory: Path

    def open_cache(self, dimension: int) -> VectorCache:
        """Open this owner's cache for the configured model."""
        if self.settings.model is None:
            raise Refused(Reason.EXPERIMENT_INPUT)
        identity = CacheIdentity(
            self.settings.owner,
            self.settings.deployment,
            self.settings.vault,
            self.settings.model.name,
            self.settings.model.revision,
            dimension,
        )
        return VectorCache(self.cache_directory / identity.filename, identity)


@dataclass(frozen=True)
class Experiment:
    """``name``, ``description`` and ``metrics`` are public and exportable.

    They must be literal text in the source. Never build them from a run.
    """

    name: str
    description: str
    metrics: tuple[str, ...]
    run: Callable[[RunContext], Awaitable[None]]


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


REGISTRY: dict[str, Experiment] = {
    "population-check": Experiment(
        name="population-check",
        description="Checks that every judged target belongs to the selected population.",
        metrics=("target_present",),
        run=check_population,
    )
}
