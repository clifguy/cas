"""Build and audit comparison indexes on disposable copies."""

import json
from collections import defaultdict
from dataclasses import dataclass

from psycopg.rows import dict_row

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.services.document_surface import compose_document_surface
from sage.services.passage_split import embedding_input
from sage.storage.postgres.graph_store import PostgresGraphStore

from .refusals import Reason, Refused
from .treatments import Treatment, divide, select


@dataclass
class Built:
    account: dict
    vectors: dict


async def _rows(pool, key):
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """SELECT document_id,heading_path,indexed_structure,content,chunk_index,
            section_index,keyword_indexed,keyword_content,doc_type,lifecycle_status,project,
            embedding::text AS vector FROM chunks WHERE document_id=%s ORDER BY chunk_index""",
            (key,),
        )
        return await cur.fetchall()


async def _titles(pool, keys):
    async with pool.connection() as conn:
        rows = await (
            await conn.execute(
                """SELECT matchable,embedding::text FROM document_surface
            WHERE document_id=ANY(%s) AND embedding IS NOT NULL ORDER BY document_id""",
                (list(keys),),
            )
        ).fetchall()
        return dict(rows)


def _summary(units, chosen, indices, omitted, marks, passages):
    spans = []
    covered = 0
    ends = {}
    for i, (unit, index) in enumerate(zip(units, indices, strict=True)):
        key = unit.section_key
        spans.append([index, key, unit.start, unit.end, i in chosen])
        if i in chosen:
            last = ends.get(key, 0)
            covered += max(0, unit.end - max(unit.start, last))
            ends[key] = max(last, unit.end)
    return dict(
        units=spans,
        omitted=omitted,
        marks=marks,
        embedded=covered,
        total=sum(len(c.content) for c in passages),
        not_embedded=len(units) - len(chosen),
    )


def _account(provider, documents, inputs):
    return dict(
        documents=documents,
        inputs=len(inputs),
        tokens=sum(provider.count_tokens(t) for t in inputs),
    )


def _text(unit):
    return embedding_input(unit.heading_path, unit.embed_text)


async def account(control, provider, document_ids):
    store = PostgresContentStore(control)
    vectors = await _titles(control, document_ids)
    documents = {}
    for key in document_ids:
        passages = await store.get_all_chunks(key)
        rows = {row["chunk_index"]: row["vector"] for row in await _rows(control, key)}
        units, omitted, marks = divide(
            provider, Treatment("control", "production", "none"), passages
        )
        indices = [u.production_index for u in units]
        chosen = {i for i, index in enumerate(indices) if rows[index] is not None}
        for i in sorted(chosen):
            vectors.setdefault(_text(units[i]), rows[indices[i]])
        documents[key] = _summary(units, chosen, indices, omitted, marks, passages)
    return _account(provider, documents, vectors), vectors


async def _supply(provider, inputs, vectors):
    new = list(dict.fromkeys(t for t in inputs if t not in vectors))
    for start in range(0, len(new), 32):
        batch = new[start : start + 32]
        results = await provider.embed(batch)
        for text, vector in zip(batch, results, strict=True):
            vectors[text] = json.dumps(vector)


async def build(pool, provider, treatment, document_ids, vectors):
    store = PostgresContentStore(pool)
    graph = PostgresGraphStore(pool)
    store.bind_processing_store(graph)
    inputs = set(await _titles(pool, document_ids))
    documents = {}
    for key in document_ids:
        doc = await graph.get_document(key)
        passages = await store.get_all_chunks(key)
        evidence = await store.read_abstraction_evidence(key)
        config = json.loads(evidence.identity.configuration_json) if evidence else {}
        units, omitted, marks = divide(provider, treatment, passages)
        chosen = select(
            provider,
            units,
            source_hash=doc.source_content_hash,
            adapter_version=doc.adapter_version or "unknown",
            configuration=config,
            title=compose_document_surface(key, doc).matchable,
            allowance=treatment.allowance,
        )
        needed = {i: _text(units[i]) for i in sorted(chosen)}
        inputs.update(needed.values())
        await _supply(provider, needed.values(), vectors)
        following = max((p.chunk_index for p in passages), default=-1) + 1
        indices = []
        originals = {}
        extra = []
        first = {}
        for p in passages:
            first.setdefault(p.section_key, p)
        for i, u in enumerate(units):
            index = u.production_index
            if index is None:
                index = following
                following += 1
                p = first[u.section_key]
                extra.append(
                    (
                        key,
                        p.heading_path,
                        p.indexed_structure,
                        u.text,
                        index,
                        u.section_key,
                        p.doc_type,
                        p.lifecycle_status,
                        p.project,
                        vectors[needed[i]] if i in chosen else None,
                    )
                )
            elif i in chosen:
                originals[index] = vectors[needed[i]]
            indices.append(index)
        async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """UPDATE chunks SET embedding=NULL WHERE document_id=%s
                AND NOT (chunk_index=ANY(%s))""",
                (key, list(originals)),
            )
            await cur.executemany(
                """UPDATE chunks SET embedding=%s::vector WHERE document_id=%s
                AND chunk_index=%s AND embedding IS NULL""",
                [(v, key, k) for k, v in originals.items()],
            )
            await cur.executemany(
                """INSERT INTO chunks(document_id,heading_path,indexed_structure,
                content,chunk_index,section_index,doc_type,lifecycle_status,project,embedding,
                keyword_indexed) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector,false)""",
                extra,
            )
        documents[key] = _summary(units, chosen, indices, omitted, marks, passages)
    return Built(_account(provider, documents, inputs), vectors)


def _require(ok):
    if not ok:
        raise Refused(Reason.INDEX_DIFFERS)


def _expected(rows, report, vectors):
    sections = defaultdict(list)
    first = {}
    expected = {}
    positions = {}
    offsets = defaultdict(int)
    originals = {r["chunk_index"]: r for r in rows}
    for row in rows:
        index = row["chunk_index"]
        section = row["section_index"] if row["section_index"] is not None else index
        first.setdefault(section, row)
        sections[section].append(row["content"])
        start = offsets[section]
        offsets[section] += len(row["content"])
        positions[index] = (section, start, offsets[section])
        expected[index] = dict(row, vector=None)
    texts = {k: "".join(v) for k, v in sections.items()}
    seen = set()
    for index, section, start, end, chosen in report["units"]:
        _require(
            index not in seen and section in texts and 0 <= start <= end <= len(texts[section])
        )
        seen.add(index)
        body = texts[section][start:end]
        if index in positions:
            _require(positions[index] == (section, start, end))
            row = expected[index]
            if chosen and originals[index]["vector"] is not None:
                row["vector"] = originals[index]["vector"]
                continue
        else:
            row = dict(
                first[section],
                chunk_index=index,
                section_index=section,
                content=body,
                keyword_indexed=False,
                keyword_content=None,
                vector=None,
            )
            expected[index] = row
        if chosen:
            value = row["keyword_content"] if row["keyword_content"] is not None else body
            text = embedding_input(row["heading_path"], value)
            _require(text in vectors)
            row["vector"] = vectors[text]
    return expected


async def check(control, treated, built):
    """Reconstruct expected rows from the control and the recorded source spans."""
    for key, report in built.account["documents"].items():
        expected = _expected(await _rows(control, key), report, built.vectors)
        actual = await _rows(treated, key)
        _require(len(actual) == len(expected))
        pairs = []
        for row in actual:
            index = row["chunk_index"]
            _require(index in expected)
            wanted = expected.pop(index)
            pairs.append((row.pop("vector"), wanted.pop("vector")))
            _require(row == wanted)
        if pairs:
            left, right = zip(*pairs, strict=True)
            async with treated.connection() as conn:
                result = await conn.execute(
                    """SELECT bool_and(a::vector IS NOT DISTINCT FROM b::vector)
                    FROM unnest(%s::text[],%s::text[]) AS pairs(a,b)""",
                    (list(left), list(right)),
                )
                _require((await result.fetchone())[0])
