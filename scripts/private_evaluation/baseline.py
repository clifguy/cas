"""Run production ranking over a verified snapshot and an optional separate rebuild."""

from contextlib import AsyncExitStack
from datetime import UTC, datetime
from unittest.mock import patch

from psycopg import sql

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.embedding_nomic import MODEL_REVISIONS, NomicEmbeddingProvider
from sage.adapters.tokenization import require_bounded_tokenizer_input
from sage.api.errors import SAGEError
from sage.config import STORED_CONFIG_CONTEXT, VaultConfig
from sage.models.schemas import DiscoverRequest
from sage.services import retrieval
from sage.services.retrieval import RetrievalService
from sage.storage.postgres.graph_store import PostgresGraphStore
from scripts.retrieval_evaluation.experiment import Mode, parse_queries, score

from .copying import copy_population
from .custody import digest, encode, write_new
from .experiments import RunContext
from .rebuilding import compare_copies, rebuild
from .refusals import Reason, Refused
from .storage import source_locale


def make_provider(model):
    return NomicEmbeddingProvider(model.name)


def open_services(connections, provider, config, kind=RetrievalService, **options):
    stores = PostgresGraphStore(connections), PostgresContentStore(connections)
    return kind(*stores, provider, config, **options)


def validate(settings, rows):
    options = settings.parameters
    if set(options) != {"limit", "cutoffs", "rebuild"} or type(options["rebuild"]) is not bool:
        raise Refused(Reason.EXPERIMENT_INPUT)
    return validate_requests(settings, rows)


def validate_requests(settings, rows):
    options = settings.parameters
    model = settings.model
    limit = options.get("limit")
    cutoffs = options.get("cutoffs")
    if (
        type(limit) is not int
        or not isinstance(cutoffs, list)
        or not cutoffs
        or not all(type(k) is int and 1 <= k <= limit for k in cutoffs)
        or len(set(cutoffs)) != len(cutoffs)
        or not model
        or MODEL_REVISIONS.get(model.name) != model.revision
    ):
        raise Refused(Reason.EXPERIMENT_INPUT)
    try:
        queries = parse_queries([{k: v for k, v in r.items() if k != "filters"} for r in rows])
        for query, row in zip(queries, rows, strict=True):
            require_bounded_tokenizer_input(query.text)
            filters = row.get("filters", {})
            if not isinstance(filters, dict) or any(
                value is None or (isinstance(value, str) and not value.strip())
                for value in filters.values()
            ):
                raise ValueError
            request = DiscoverRequest(
                mode="semantic",
                query=query.text,
                limit=limit,
                filters=filters or None,
                response_mode="full",
            )
            # Resolving even a principal key can consult names from omitted
            # documents and edges. Explicit null matches the row itself.
            provenance = request.filters.provenance if request.filters else None
            if provenance and (
                provenance.created_by is not None or provenance.last_modified_by is not None
            ):
                raise Refused(Reason.EXPERIMENT_INPUT)
    except ValueError as exc:
        raise Refused(Reason.EXPERIMENT_INPUT) from exc
    return queries


def _excerpt(text):
    return None if text is None else digest(text.encode())


async def run_modes(services, query_text, limit, filters, now, modes=Mode):
    """Fix only the retrieval module's recency clock during the serial evaluation."""
    instant = now

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None)

    raw = dict(filters or {})
    if "document_ids" in raw:
        raw["document_id"] = raw.pop("document_ids")
    results = {}
    with patch.object(retrieval, "datetime", Fixed):
        for mode in modes:
            if mode in (Mode.RAW_SEMANTIC, Mode.RAW_HYBRID):
                if raw.keys() - {"document_id", "project", "doc_type", "lifecycle_status"}:
                    results[mode.value] = None
                    continue
                rows = await mode.raw(services, query_text, limit, raw or None)
                results[mode.value] = [
                    {
                        "id": r.document_id,
                        "heading": r.heading_path,
                        "section": r.section_index,
                        "score": r.score,
                        "passages": r.matched_passage_count,
                        "sections": r.matched_chunk_count,
                        "title_only": r.is_document_surface,
                        "excerpt": _excerpt(r.content),
                    }
                    for r in rows
                ]
            else:
                hits = await mode.served(services, query_text, limit, filters or None)
                results[mode.value] = [
                    {
                        "id": r.document.id,
                        "heading": r.heading_path,
                        "score": r.relevance_score,
                        "passages": r.matched_passage_count,
                        "sections": r.matched_chunk_count,
                        # Fusion preserves section counts when it has no
                        # passage count. A metadata-only lift has zero passages.
                        "title_only": r.matched_passage_count == 0
                        or (r.matched_passage_count is None and r.matched_chunk_count == 0),
                        "excerpt": _excerpt(r.chunk_content),
                    }
                    for r in hits
                ]
    return results


def changes(stored, rebuilt, documents):
    """Compare attributes of common hits independently of membership and rank."""
    left, right = ({r["id"]: r for r in rows} for rows in (stored, rebuilt))
    common = left.keys() & right.keys()

    def differs(*keys):
        return any(left[i].get(k) != right[i].get(k) for i in common for k in keys)

    flags = {
        "ids": left.keys() != right.keys(),
        "order": [i for i in left if i in common] != [i for i in right if i in common],
        "scores": differs("score"),
        "counts": differs("sections", "passages"),
        "headings": differs("heading", "section"),
        "excerpts": differs("excerpt"),
        "title_only": differs("title_only"),
    }
    inside = left.keys() | right.keys()
    changed = {key: doc["differences"] for key, doc in documents.items() if doc["differences"]}
    outside = len(changed.keys() - inside)
    return flags | {
        "differences": {k: v for k, v in changed.items() if k in inside},
        "outside_count": outside,
        "through_rank": bool(outside and any(flags.values())),
    }


async def _configuration(context, folder):
    vault = sql.Identifier(context.settings.vault)
    [row] = await context.source.fetch(
        sql.SQL(
            "SELECT config,(SELECT count(*) FROM {}.documents) AS total FROM {}.vault_config"
        ).format(vault, vault)
    )
    config = row["config"]
    for name in ("storage_root", "brain_root"):
        path = folder / "tmp" / name
        path.mkdir(mode=0o700)
        config["vault"][name] = str(path)
    return VaultConfig.model_validate(config, context=STORED_CONFIG_CONTEXT), row["total"]


def request_filters(query, row, ids, total, log):
    population = set(ids)
    filters = dict(row.get("filters", {}))
    absent = [key for key in query.targets if key not in population]
    if "document_ids" in filters:
        filters["document_ids"] = [i for i in filters["document_ids"] if i in population]
    elif len(ids) != total:
        filters["document_ids"] = ids
    if absent or filters.get("document_ids") == []:
        log.excluded(query.id, "target_outside_population", {"absent": absent})
        return None
    return filters


async def search(service, query, opts, filters, now, **selection):
    try:
        modes = await run_modes(service, query.text, opts["limit"], filters, now, **selection)
    except SAGEError as exc:
        if exc.status_code not in (400, 422):
            raise
        raise Refused(Reason.EXPERIMENT_INPUT) from exc
    return modes, {
        name: None if hits is None else score([h["id"] for h in hits], query, opts["cutoffs"])
        for name, hits in modes.items()
    }


async def retrieval_baseline(context: RunContext):
    settings = context.settings
    opts = settings.parameters
    approved = validate(settings, context.queries)
    folder = context.log._path.parent
    config, total = await _configuration(context, folder)
    ids = [d["id"] for d in context.population.documents]
    provider = make_provider(settings.model)
    locale = await source_locale(context.source)
    copies = {}
    pools = {}
    async with AsyncExitStack() as stack:
        for name in ["stored", "rebuilt"] if opts["rebuild"] else ["stored"]:
            server = await context.server.create_database(name, locale)
            copies[name] = await copy_population(
                context.source, settings.vault, context.population, server, settings.vault
            )
            pools[name] = await stack.enter_async_context(server.pool(settings.vault))
        documents = {}
        if opts["rebuild"]:
            marks = await rebuild(pools["rebuilt"], provider, ids)
            documents = await compare_copies(pools["stored"], pools["rebuilt"], ids)
            for key in ids:
                documents[key]["marks"] = marks[key]
            copies["documents"] = documents
        write_new(folder / "copies.json", encode(copies))
        services = {k: open_services(pool, provider, config) for k, pool in pools.items()}
        now = datetime.now(UTC)
        for query, row in zip(approved, context.queries, strict=True):
            filters = request_filters(query, row, ids, total, context.log)
            if filters is None:
                continue
            result = {"now": now.isoformat(), "scores": {}}
            for side, service in services.items():
                result[side], result["scores"][side] = await search(
                    service, query, opts, filters, now
                )
            if opts["rebuild"]:
                result["changes"] = {
                    name: None
                    if hits is None
                    else changes(hits, result["rebuilt"][name], documents)
                    for name, hits in result["stored"].items()
                }
            context.log.scored(query.id, result)
