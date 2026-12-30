"""Compare ways of ranking one stored copy with production's defaults."""

import re
from dataclasses import asdict, dataclass, replace
from itertools import combinations
from time import perf_counter

from sage.adapters.interfaces import LEGACY_DOCUMENT_HEADER_CHUNK_INDEX
from sage.models.schemas import DocumentSummary
from sage.services.retrieval import RankingSettings, RetrievalService
from sage.utils.date_parsing import parse_document_date
from scripts.retrieval_evaluation.experiment import Mode, score

from . import analysis, baseline, reranking
from .copying import copy_population
from .custody import encode, write_new
from .experiments import RunContext
from .refusals import Reason, Refused
from .storage import source_locale

CONTROL = "control"
#: The depths production derives for an unfiltered request for ten results,
#: held still so that recording more of them does not deepen the search.
DEFAULTS = RankingSettings(arm_depth=150, pool=50)

_WHOLE = {"arm_depth": (1, 1000), "pool": (1, 1000), "fusion_constant": (1, 1000)}
_REAL = {"keyword_weight": (0.1, 10)}
_SWITCHES = {"title_boost", "abstract_boost"}


@dataclass(frozen=True)
class NewestFirst:
    """How alike two documents, and how equal their matches, must be."""

    similarity: float
    match_gap: float


@dataclass(frozen=True)
class Variant:
    ranking: RankingSettings = DEFAULTS
    newest_first: NewestFirst | None = None


def _require(valid):
    if not valid:
        raise Refused(Reason.EXPERIMENT_INPUT)


def _number(value, low, high, kinds=(int, float)):
    return type(value) in kinds and low <= value <= high


def _rule(value):
    _require(isinstance(value, dict) and set(value) == {"similarity", "match_gap"})
    _require(_number(value["similarity"], 0, 1) and value["similarity"] > 0)
    _require(_number(value["match_gap"], 0, 1))
    return NewestFirst(**value)


def parse_variants(rows, limit, optional=False):
    """Every variant by name, the control first."""
    _require(isinstance(rows, list) and (rows or optional))
    variants = {CONTROL: Variant()}
    for row in rows:
        _require(isinstance(row, dict))
        changed = dict(row)
        name = changed.pop("name", None)
        _require(isinstance(name, str) and re.fullmatch("[a-z0-9-]{1,40}", name))
        _require(name not in variants and name != reranking.ARM)
        rule = _rule(changed.pop("newest_first")) if "newest_first" in changed else None
        for key, value in changed.items():
            _require(
                (key in _WHOLE and _number(value, *_WHOLE[key], kinds=(int,)))
                or (key in _REAL and _number(value, *_REAL[key]))
                or (key in _SWITCHES and type(value) is bool)
            )
        variants[name] = Variant(replace(DEFAULTS, **changed), rule)
        _require(variants[name] != variants[CONTROL])
    _require(all(v.ranking.pool >= limit for v in variants.values()))
    return variants


def validate(settings, rows):
    options = settings.parameters
    _require(set(options) - {"rerank"} == {"limit", "cutoffs", "variants"})
    stripped = [{k: v for k, v in row.items() if k != "newest_first"} for row in rows]
    approved = baseline.validate_requests(settings, stripped)
    _require(10 in options["cutoffs"])
    for query, row in zip(approved, rows, strict=True):
        if "newest_first" in row:
            group = row["newest_first"]
            _require(isinstance(group, list) and all(isinstance(i, str) for i in group))
            _require(len(set(group)) == len(group) >= 2 and set(group) <= set(query.targets))
    limit = options["limit"]
    if "rerank" not in options:
        return approved, parse_variants(options["variants"], limit), None
    variants = parse_variants(options["variants"], limit, optional=True)
    whole_vault = settings.population is None
    return approved, variants, reranking.parse(options["rerank"], variants, limit, whole_vault)


def dated(document):
    """The date a document is judged by: its own, or else when its source last changed."""
    if document.document_date:
        return parse_document_date(document.document_date)
    return document.source_modified_at


async def alike(pool, ids, similarity):
    """The pairs whose mean passage vectors are at least this similar."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            # A zero mean has a NaN distance, which PostgreSQL sorts above every number.
            """WITH means AS (
                SELECT document_id, avg(embedding) AS mean FROM chunks
                WHERE document_id=ANY(%s) AND chunk_index>%s AND embedding IS NOT NULL
                GROUP BY document_id)
            SELECT a.document_id, b.document_id
            FROM means a JOIN means b ON a.document_id<b.document_id
            WHERE 1-nullif(a.mean <=> b.mean,'NaN'::float8)>=%s""",
            (ids, LEGACY_DOCUMENT_HEADER_CHUNK_INDEX, similarity),
        )
        return {frozenset(row) for row in await cursor.fetchall()}


def reorder(ids, dates, matches, kinds, pairs, gap):
    """Put each group of like documents newest first, in the positions it holds.

    A document joins the first group whose every member is of its kind, is like
    it, and matches the query about as well. Undated ones, and ones with no
    vector to be alike by, stay where they are.
    """
    groups = []
    for key in ids:
        if dates[key] is None:
            continue
        for group in groups:
            if all(
                kinds[key] == kinds[other]
                and frozenset((key, other)) in pairs
                and abs(matches[key] - matches[other]) <= gap
                for other in group
            ):
                group.append(key)
                break
        else:
            groups.append([key])
    ordered = list(ids)
    for group in groups:
        places = [ids.index(key) for key in group]
        # A reversed sort is still stable, so equal dates keep their order.
        newest = sorted(group, key=dates.__getitem__, reverse=True)
        for place, key in zip(places, newest, strict=True):
            ordered[place] = key
    return ordered


class NewestFirstService(RetrievalService):
    """Production's ranking, then the newest-first rule over everything it ranked.

    It remembers the current request between steps, so it serves one at a time.
    """

    def __init__(self, *stores, rule, pool, **options):
        super().__init__(*stores, **options)
        self._rule = rule
        self._pool = pool

    async def _hybrid_rrf(self, query_embedding, query_text, limit, filters=None):
        self._asked = query_embedding, query_text
        return await super()._hybrid_rrf(query_embedding, query_text, limit, filters)

    async def _boost_metadata_matches(self, hits, request):
        before = {h.document.id: h.relevance_score for h in hits}
        boosted = await super()._boost_metadata_matches(hits, request)
        self._lifted = {
            h.document.id for h in boosted if before.get(h.document.id) != h.relevance_score
        }
        return boosted

    async def _rerank_salience(self, hits):
        ranked = await super()._rerank_salience(hits)
        documents = {h.document.id: h.document for h in ranked}
        ids = list(documents)
        vector, text = self._asked
        displacement = self._config.lifecycle.displacement()
        scope = {"filters": {"document_id": ids}, "displacement": displacement}
        near = await self._content.search_semantic(vector, len(ids), **scope)
        worded = {r.document_id for r in await self._content.search_bm25(text, len(ids), **scope)}
        order = reorder(
            ids,
            {i: dated(d) for i, d in documents.items()},
            {r.document_id: r.score for r in near},
            {
                i: (
                    displacement.covers(d.doc_type, d.lifecycle_status),
                    i in worded,
                    i in self._lifted,
                )
                for i, d in documents.items()
            },
            await alike(self._pool, ids, self._rule.similarity),
            self._rule.match_gap,
        )
        hit = {h.document.id: h for h in ranked}
        return [hit[i] for i in order]


def _service(variant, pool, provider, config):
    if variant.newest_first is None:
        return baseline.open_services(pool, provider, config, ranking=variant.ranking)
    return baseline.open_services(
        pool,
        provider,
        config,
        kind=NewestFirstService,
        ranking=variant.ranking,
        rule=variant.newest_first,
        pool=pool,
    )


class _Kept:
    """A service that keeps its last results and how long they took."""

    def __init__(self, service):
        self._service = service

    async def discover(self, request):
        started = perf_counter()
        response = await self._service.discover(request)
        self.seconds = perf_counter() - started
        self.hits = response.results
        return response


async def _dates(service, ids):
    found = {}
    for key in ids:
        document = DocumentSummary.from_document(await service._graph.get_document(key))
        found[key] = dated(document)
    return found


def judge(ranked, dates):
    """How often the newer of two documents ranks higher, and where the newest does.

    A document that was not returned ranks below every one that was. Pairs with
    equal or missing dates, or with neither returned, say nothing and are not counted.
    """
    place = {key: ranked.index(key) + 1 for key in dates if key in ranked}
    dated = {key: date for key, date in dates.items() if date is not None}
    last = len(ranked) + 1
    correct = counted = 0
    for pair in combinations(dated, 2):
        older, newer = sorted(pair, key=dated.__getitem__)
        if dated[older] == dated[newer] or not place.keys() & set(pair):
            continue
        counted += 1
        correct += place.get(newer, last) < place.get(older, last)
    newest = [key for key, date in dated.items() if date == max(dated.values())]
    rank = min((place[key] for key in newest if key in place), default=None)
    return {
        "correct": correct,
        "counted": counted,
        "share": correct / counted if counted else None,
        "newest_rank": rank,
        "newest_rr": (1 / rank if rank else 0) if newest else None,
    }


def _values(evidence, name, cutoffs):
    score = evidence["scores"][name]
    values = {m: analysis.measure(score, m) for m in ["rr", *(f"success@{k}" for k in cutoffs)]}
    if "recency" in evidence:
        recency = evidence["recency"][name]
        values |= {"newer_first_share": recency["share"], "newest_rr": recency["newest_rr"]}
    return values


def compare(scored, variants, cutoffs, against=CONTROL):
    """Pair each variant with one of them, by query type. Nothing is chosen."""
    types = {}
    for kind, key, evidence in scored:
        types.setdefault(kind, {})[key] = {n: _values(evidence, n, cutoffs) for n in variants}
    result = {}
    for kind, queries in types.items():
        result[kind] = {}
        metrics = {m: None for q in queries.values() for m in q[against]}
        for name in variants:
            if name == against:
                continue
            result[kind][name] = {}
            for metric in metrics:
                asked = {k: q for k, q in queries.items() if metric in q[against]}
                both = {
                    k: (q[against][metric], q[name][metric])
                    for k, q in asked.items()
                    if None not in (q[against][metric], q[name][metric])
                }
                result[kind][name][metric] = analysis.compare(
                    {k: v[0] for k, v in both.items()}, {k: v[1] for k, v in both.items()}
                ) | {"left_out": sorted(asked.keys() - both.keys())}
    return result


async def ranking_variants(context: RunContext):
    settings = context.settings
    options = settings.parameters
    approved, variants, rerank = validate(settings, context.queries)
    folder = context.log._path.parent
    config, total = await baseline._configuration(context, folder)
    ids = [d["id"] for d in context.population.documents]
    if rerank:
        # A missing model should fail before the vault is copied.
        memory = {"before_loading": reranking.peak_mib()}
        reranker = reranking.load(rerank.model)
    provider = baseline.make_provider(settings.model)
    server = await context.server.create_database("stored", await source_locale(context.source))
    copy = await copy_population(
        context.source, settings.vault, context.population, server, settings.vault
    )
    record = {"copy": copy, "variants": {name: asdict(v) for name, v in variants.items()}}
    write_new(folder / "rankings.json", encode(record))
    scored = []
    async with server.pool(settings.vault) as pool:
        services = {name: _service(v, pool, provider, config) for name, v in variants.items()}
        searched = dict(services)
        if rerank:
            searched[rerank.start] = kept = _Kept(services[rerank.start])
        for query, row in zip(approved, context.queries, strict=True):
            filters = baseline.request_filters(query, row, ids, total, context.log)
            if filters is None:
                continue
            evidence = {"results": {}, "scores": {}}
            for name, service in searched.items():
                hits, scores = await baseline.search(
                    service, query, options, filters, modes=[Mode.SERVICE_HYBRID]
                )
                # Headings are vault text, so only ids and scores are kept.
                evidence["results"][name] = [
                    {"id": h["id"], "score": h["score"]} for h in hits[Mode.SERVICE_HYBRID]
                ]
                evidence["scores"][name] = scores[Mode.SERVICE_HYBRID]
            if rerank:
                started = perf_counter()
                rows, read = reranking.rerank(
                    reranker, query.text, kept.hits, rerank, config.lifecycle.displacement()
                )
                evidence["reranking"] = {
                    "search_seconds": kept.seconds,
                    "seconds": perf_counter() - started,
                    "read": read,
                }
                evidence["results"][reranking.ARM] = rows
                evidence["scores"][reranking.ARM] = score(
                    [r["id"] for r in rows], query, options["cutoffs"]
                )
            if "newest_first" in row:
                dates = await _dates(services[CONTROL], row["newest_first"])
                evidence["recency"] = {
                    name: judge([h["id"] for h in hits], dates)
                    for name, hits in evidence["results"].items()
                }
            context.log.scored(query.id, evidence)
            scored.append((query.type, query.id, evidence))
    cutoffs = options["cutoffs"]
    names = [*variants, reranking.ARM] if rerank else [*variants]
    write_new(folder / "comparisons.json", encode(compare(scored, names, cutoffs)))
    if rerank:
        memory["whole_run"] = reranking.peak_mib()
        record = {
            "settings": asdict(rerank),
            "token_limit": reranker.token_limit,
            "peak_memory_mib": memory,
            "comparisons": compare(
                scored, [rerank.start, reranking.ARM], cutoffs, against=rerank.start
            ),
        }
        write_new(folder / "reranking.json", encode(record))
