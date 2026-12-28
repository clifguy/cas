"""Measurements on open, disposable search indexes."""

import json
from statistics import median, quantiles
from time import perf_counter

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.services.passage_division import fits_embedding_input
from sage.services.passage_split import embedding_input, group_sections, section_text

from .indexing import account


def _raw(filters):
    raw = dict(filters or {})
    if "document_ids" in raw:
        raw["document_id"] = raw.pop("document_ids")
    if raw.keys() - {"document_id", "doc_type", "project", "lifecycle_status"}:
        return None
    return raw


def _locations(chunks, text):
    cells = any(c.keyword_content is not None for c in chunks)
    for section in group_sections(chunks):
        offset = 0
        for part in [[c] for c in section] if cells else [section]:
            body = section_text(part)
            i = body.find(text)
            while i >= 0:
                yield part[0], offset + i
                i = body.find(text, i + 1)
            offset += len(body)


async def dilution(arms, provider, query, answer, filters, displacement):
    """Locate an exact answer on the control and follow its spans across arms.

    ``displacement`` is the vault's, as production search takes it. Those
    documents rank last whatever their similarity (CAS-ADR-062), so a rival and
    an answer that differ in it are ordered by that alone.
    """

    def missing(reason):
        return {name: dict(diluted=None, reason=reason) for name in arms}

    raw = _raw(filters)
    if raw is None:
        return missing("filters_not_applicable")
    key, text = answer["document_id"], answer["text"]
    chunks = await PostgresContentStore(arms["production"].pool).get_all_chunks(key)
    places = _locations(chunks, text)
    first = next(places, None)
    if first is None:
        return missing("answer_not_found")
    if next(places, None) is not None:
        return missing("answer_repeated")
    chunk, start = first
    if not fits_embedding_input(provider, chunk.heading_path)(text):
        return missing("answer_too_long")
    vector, quote = await provider.embed([query.text, embedding_input(chunk.heading_path, text)])
    where, params = PostgresContentStore._build_where(raw)
    displaced = displacement.covers(chunk.doc_type, chunk.lifecycle_status)
    results = {}
    for name, arm in arms.items():
        doc = arm.account["documents"][key]
        indices = [
            i
            for i, s, left, right, used in doc["units"]
            if used and s == chunk.section_key and left < start + len(text) and right > start
        ]
        rows = await PostgresContentStore(arm.pool).search_semantic(
            vector, len(query.targets) + 1, raw, displacement
        )
        rival = next((r for r in rows if r.document_id not in query.targets), None)
        async with arm.pool.connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT nullif(1-(%s::vector <=> %s::vector),'NaN'::float8),
                1-min(nullif(embedding <=> %s::vector,'NaN'::float8)),
                %s::text < %s::text, count(*), count(embedding)
                FROM chunks WHERE document_id=%s AND chunk_index=ANY(%s)
                AND ({where or "TRUE"})""",  # noqa: S608 - bound values, fixed column allowlist
                (
                    json.dumps(quote),
                    json.dumps(vector),
                    json.dumps(vector),
                    key,
                    rival.document_id if rival else None,
                    key,
                    indices,
                    *params,
                ),
            )
            alone, passage, first_id, eligible, embedded = await cursor.fetchone()
        result = dict(
            quote=alone, passage=passage, rival=rival.score if rival else None, diluted=None
        )
        if indices and not eligible:
            result["reason"] = "filters_not_applicable"
        elif not embedded:
            result["reason"] = "answer_not_embedded"
        elif passage is None or alone is None:
            result["reason"] = "undefined_similarity"
        elif rival is None:
            result["reason"] = "no_rival"
        else:

            def wins(score):
                if displaced != rival.is_displaced:
                    return rival.is_displaced
                return score > rival.score or (score == rival.score and first_id)

            result["diluted"] = wins(alone) and not wins(passage)
        results[name] = result
    return results


def _distribution(values):
    if not values:
        return dict(
            count=0, minimum=None, q1=None, median=None, q3=None, maximum=None, reason="empty"
        )
    a, b, c = quantiles(values, n=4, method="inclusive") if len(values) > 1 else values * 3
    return dict(count=len(values), minimum=min(values), q1=a, median=b, q3=c, maximum=max(values))


async def lengths(arm, provider):
    docs = arm.account["documents"]
    _, inputs = await account(arm.pool, provider, docs)
    return dict(
        characters=_distribution([doc["total"] for doc in docs.values()]),
        tokens=_distribution([provider.count_tokens(t) for t in inputs]),
    )


def coverage(arm):
    docs = arm.account["documents"].values()
    total = sum(doc["total"] for doc in docs)
    none = sum(doc["embedded"] == 0 for doc in docs)
    if not total:
        return dict(share=None, none=none, reason="no_characters")
    return dict(share=sum(doc["embedded"] for doc in docs) / total, none=none)


def cost(arm):
    return {key: arm.account[key] for key in ("inputs", "tokens")}


async def space(arm):
    async with arm.pool.connection() as conn:
        original = conn.autocommit
        await conn.set_autocommit(True)
        try:
            await conn.execute("VACUUM (FULL, ANALYZE) chunks, document_surface")
            cursor = await conn.execute("""SELECT relname,pg_relation_size(oid),
                pg_total_relation_size(reltoastrelid),pg_indexes_size(oid)
                FROM pg_class WHERE oid IN ('chunks'::regclass,'document_surface'::regclass)""")
            return {
                name: dict(rows=rows, toast=toast, indexes=indexes)
                for name, rows, toast, indexes in await cursor.fetchall()
            }
        finally:
            await conn.set_autocommit(original)


async def latency(arms, requests, limit, displacement):
    stores = [(name, PostgresContentStore(arm.pool)) for name, arm in arms.items()]
    times = {name: [] for name in arms}
    unavailable = []
    for index, (vector, filters) in enumerate(requests):
        raw = _raw(filters)
        if raw is None:
            unavailable.append(dict(index=index, seconds=None, reason="filters_not_applicable"))
            continue
        for run in range(6):
            for name, store in stores:
                if run:
                    start = perf_counter()
                await store.search_semantic(vector, limit, raw, displacement)
                if run:
                    times[name].append(perf_counter() - start)
            stores = stores[1:] + stores[:1]
    seconds = {
        name: dict(count=len(t), median=median(t), p95=quantiles(t, n=20, method="inclusive")[-1])
        if t
        else dict(
            count=0,
            median=None,
            p95=None,
            reason="filters_not_applicable" if unavailable else "empty",
        )
        for name, t in times.items()
    }
    return dict(seconds=seconds, unavailable=unavailable)
