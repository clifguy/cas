"""Run the same production requests on independently checked indexes."""

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from . import baseline, indexing
from .copying import copy_population
from .custody import encode, write_new
from .rebuilding import rebuild
from .refusals import Reason, Refused
from .storage import source_locale
from .treatments import parse_treatments


def validate(settings, rows):
    options = settings.parameters
    if set(options) != {"limit", "cutoffs", "treatments"}:
        raise Refused(Reason.EXPERIMENT_INPUT)
    return requests(settings, rows)


def requests(settings, rows):
    options = settings.parameters
    if not options["treatments"]:
        raise Refused(Reason.EXPERIMENT_INPUT)
    try:
        treatments = parse_treatments(options["treatments"])
    except ValueError as exc:
        raise Refused(Reason.EXPERIMENT_INPUT) from exc
    return baseline.validate_requests(settings, rows), treatments


@dataclass
class Arm:
    pool: object
    service: object
    account: dict


@asynccontextmanager
async def open_arms(context, treatments):
    settings = context.settings
    folder = context.log._path.parent
    config, total = await baseline._configuration(context, folder)
    ids = [d["id"] for d in context.population.documents]
    provider = baseline.make_provider(settings.model)
    control = await context.server.create_database(
        "production", await source_locale(context.source)
    )
    counts = await copy_population(
        context.source, settings.vault, context.population, control, settings.vault
    )
    async with control.pool(settings.vault) as pool:
        marks = await rebuild(pool, provider, ids)
        summary, vectors = await indexing.account(pool, provider, ids)
    servers = {t.name: await control.clone("arm-" + t.name) for t in treatments}
    async with AsyncExitStack() as stack:

        async def connect(server):
            return await stack.enter_async_context(server.pool(settings.vault))

        original = await connect(control)
        arms = {
            "production": Arm(original, baseline.open_services(original, provider, config), summary)
        }
        evidence = {"production": {"settings": None, "account": summary}}
        for t, row in zip(treatments, settings.parameters["treatments"], strict=True):
            pool = await connect(servers[t.name])
            built = await indexing.build(pool, provider, t, ids, vectors)
            await indexing.check(original, pool, built)
            arms[t.name] = Arm(pool, baseline.open_services(pool, provider, config), built.account)
            evidence[t.name] = {"settings": row, "account": built.account}
        write_new(folder / "treatments.json", encode(dict(copy=counts, marks=marks, arms=evidence)))
        yield arms, provider, ids, total


async def ask(arms, query, row, options, now, ids, total, log):
    filters = baseline.request_filters(query, row, ids, total, log)
    if filters is None:
        return None
    results = {}
    scores = {}
    for name, arm in arms.items():
        results[name], scores[name] = await baseline.search(
            arm.service, query, options, filters, now
        )
    return {"now": now.isoformat(), "results": results, "scores": scores}


async def passage_treatments(context):
    approved, treatments = validate(context.settings, context.queries)
    async with open_arms(context, treatments) as (arms, _, ids, total):
        now = datetime.now(UTC)
        for query, row in zip(approved, context.queries, strict=True):
            result = await ask(
                arms, query, row, context.settings.parameters, now, ids, total, context.log
            )
            if result is not None:
                context.log.scored(query.id, result)
