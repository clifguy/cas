"""Compare section, passage and two-level search. See docs/process/passage-resolution.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import psycopg
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sage.adapters.interfaces import Chunk, DocumentSurface, SearchResult  # noqa: E402
from sage.adapters.tokenization import MAX_TOKENIZATION_CHARACTERS, TokenizerInputTooLargeError  # noqa: E402
from sage.services.passage_split import (  # noqa: E402
    embedding_input,
    group_sections,
    split_passage,
)
from sage.storage.postgres.schema import (  # noqa: E402
    assert_disposable_target,
    bootstrap_schema,
    validate_schema_name,
)
from sage.utils.keyword_fidelity_eval import reciprocal_rank, success_at_k  # noqa: E402
from sage.utils.rrf import rrf_fuse  # noqa: E402

FIXTURE = Path(__file__).resolve().parent.parent / "tests/fixtures/passage_resolution.yaml"
TYPES = ("detail", "theme", "neighbour", "control")
ARMS = ("baseline", "small", "two_level")
# How deep a target may rank and still earn a reciprocal rank.
DEPTH = 50
RECALL_AT = 10
# The candidate depth the service gives each arm of a ten-result hybrid search.
FUSION_DEPTH = 150
# The loss, in mean reciprocal rank or in embedded coverage, treated as material.
MARGIN = 0.05
_BLANK_LINES = re.compile(r"(?:\r\n|\r(?!\n)|(?<!\r)\n)[ \t]*(?:\r\n|\r(?!\n)|(?<!\r)\n)\s*")


class ApprovalError(RuntimeError):
    """The held-out queries have no review that covers their current content."""


@dataclass(frozen=True)
class Section:
    """One heading's text, as the consecutive passages the index stores."""

    document_id: str
    section_index: int
    heading_path: str
    pieces: tuple[str, ...]

    @property
    def key(self) -> tuple[str, int]:
        return self.document_id, self.section_index

    @property
    def text(self) -> str:
        return "".join(self.pieces)


@dataclass(frozen=True)
class Unit:
    """One embedded text and the section it stands for."""

    document_id: str
    section_index: int
    heading_path: str
    text: str
    level: str
    start: int

    @property
    def section_key(self) -> tuple[str, int]:
        return self.document_id, self.section_index

    @property
    def input(self) -> str:
        return embedding_input(self.heading_path, self.text)


@dataclass(frozen=True)
class SmallSpec:
    """How a section is cut: to a token ``size``, or by paragraph with a ``size`` floor."""

    kind: str
    size: int

    @property
    def label(self) -> str:
        return f"{self.kind}{self.size}"


SPECS = (
    SmallSpec("tokens", 128),
    SmallSpec("tokens", 256),
    SmallSpec("tokens", 512),
    SmallSpec("paragraph", 24),
)


@dataclass(frozen=True)
class Query:
    id: str
    type: str
    split: str
    corpus: str
    query: str
    target: str
    target_section: int
    paragraphs: tuple[int, ...] = ()


@dataclass(frozen=True)
class Ranked:
    document_id: str
    score: float
    section_index: int | None
    heading_path: str
    content: str
    matched_text: str
    level: str


# ---------------------------------------------------------------------------
# Dividing sections
# ---------------------------------------------------------------------------


def paragraphs_of(text: str) -> list[str]:
    """Consecutive paragraphs, each keeping the blank lines that end it."""
    ends = [m.end() for m in _BLANK_LINES.finditer(text)]
    starts = [0, *ends]
    return [text[a:b] for a, b in zip(starts, [*ends, len(text)], strict=True) if a < b]


def divide_small(
    text: str, heading_path: str, spec: SmallSpec, count: Callable[[str], int], bound: int
) -> list[str]:
    """Cut a section into small passages that concatenate back to it exactly.

    Sizes are of the passage's own text. Whatever the size, a passage must also
    fit ``bound`` with its heading; a heading that leaves no room is embedded
    with the section as the index already divides it.
    """
    heading = embedding_input(heading_path, "")
    room = bound - count(heading)

    def fits(piece: str) -> bool:
        return (
            len(heading) + len(piece) <= MAX_TOKENIZATION_CHARACTERS
            and count(embedding_input(heading_path, piece)) <= bound
        )

    if room < bound // 4:
        return [text]
    if spec.kind == "tokens":
        limit = min(spec.size, room)
        return split_passage(text, lambda piece: fits(piece) and count(piece) <= limit)
    merged: list[str] = []
    pending = ""
    for paragraph in paragraphs_of(text):
        pending += paragraph
        # Text past the tokenizer's work bound is refused, and is no tiny paragraph.
        if len(pending) > MAX_TOKENIZATION_CHARACTERS or count(pending) >= spec.size:
            merged.append(pending)
            pending = ""
    if pending:
        merged[-1:] = [merged[-1] + pending] if merged else [pending]
    return [piece for part in merged for piece in split_passage(part, fits)]


def build_arm(
    arm: str, sections: Sequence[Section], spec: SmallSpec, count: Callable[[str], int], bound: int
) -> list[Unit]:
    """The units one arm embeds, in document order."""
    units: list[Unit] = []
    for section in sections:

        def locate(parts: Sequence[str], level: str, section: Section = section) -> list[Unit]:
            result = []
            start = 0
            for text in parts:
                result.append(
                    Unit(
                        section.document_id,
                        section.section_index,
                        section.heading_path,
                        text,
                        level,
                        start,
                    )
                )
                start += len(text)
            return result

        whole = locate(section.pieces, "section")
        if arm == "baseline":
            units += whole
            continue
        small = locate(
            divide_small(section.text, section.heading_path, spec, count, bound), "small"
        )
        if len(small) == 1:
            # Nothing smaller to add: the stored passages already are the section.
            units += whole
            continue
        if arm == "two_level":
            present = set(section.pieces)
            units += whole
            small = [piece for piece in small if piece.text not in present]
        units += small
    return units


def cap_small_units(units: Sequence[Unit], cap: int) -> list[int]:
    """Indexes to keep when each document may add at most ``cap`` small passages.

    The ones kept are spread evenly through the document, so the cap does not
    prefer its opening.
    """
    small: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(units):
        if item.level == "small":
            small[item.document_id].append(index)
    dropped: set[int] = set()
    for indexes in small.values():
        if len(indexes) > cap:
            keep = {indexes[i * len(indexes) // cap] for i in range(cap)}
            dropped |= set(indexes) - keep
    return [i for i in range(len(units)) if i not in dropped]


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def _cosines(rows: np.ndarray, query: np.ndarray) -> np.ndarray:
    """Keep stored rows unchanged. Zero vectors have no cosine in the store."""
    dots = np.einsum("ij,j->i", rows, query, dtype=np.float64)
    norms = np.sqrt(np.einsum("ij,ij->i", rows, rows, dtype=np.float64))
    denominator = norms * np.linalg.norm(query.astype(np.float64))
    scores = np.full(len(rows), -np.inf)
    np.divide(dots, denominator, out=scores, where=denominator > 0)
    valid = np.isfinite(scores)
    scores[valid] = np.clip(scores[valid], -1.0, 1.0)
    return scores


def _store_cosines(dsn: str, rows: np.ndarray, query: np.ndarray) -> np.ndarray:
    """Ask the disposable store for its own arithmetic, even during tuning."""
    scores = []
    with psycopg.connect(dsn, options="-c default_transaction_read_only=on") as conn:
        for start in range(0, len(rows), 256):
            batch = [str(v.tolist()) for v in rows[start : start + 256]]
            result = conn.execute(
                "SELECT 1 - (item::vector <=> %s::vector)"
                " FROM unnest(%s::text[]) WITH ORDINALITY AS t(item, position)"
                " ORDER BY position",
                (str(query.tolist()), batch),
            )
            scores.extend(value if np.isfinite(value) else -np.inf for (value,) in result)
    return np.asarray(scores, dtype=float)


Metric = Callable[[np.ndarray, np.ndarray], np.ndarray]


class Index:
    """Rank one arm using pgvector for private runs and NumPy for the public control.

    Each document takes its best cosine similarity across its units and, where
    given, its document-level vector. Ties fall to the document id and then to
    unit order, as the store breaks them.
    """

    def __init__(
        self,
        units: Sequence[Unit],
        vectors: np.ndarray,
        parents: dict[tuple[str, int], Section],
        surfaces: dict[str, np.ndarray] | None = None,
        metric: Metric = _cosines,
    ) -> None:
        self.metric = metric
        self.units = units
        self.parents = parents
        surfaces = surfaces or {}
        ids = [u.document_id for u in units] + list(surfaces)
        self.names, self.codes = np.unique(np.array(ids, dtype=object), return_inverse=True)
        self.vectors = np.vstack([vectors, *surfaces.values()]) if surfaces else vectors
        keys = {key: i for i, key in enumerate(dict.fromkeys(u.section_key for u in units))}
        self.section = np.array([keys[u.section_key] for u in units])
        self.is_small = np.array([u.level == "small" for u in units], dtype=bool)
        self.section_count = len(keys)

    def rank(
        self, query: np.ndarray, limit: int, section_weight: float | None = None
    ) -> list[Ranked]:
        scores = self.metric(self.vectors, query)
        if section_weight is not None:
            n = len(self.units)
            whole = np.full(self.section_count, -np.inf)
            large = ~self.is_small
            np.maximum.at(whole, self.section[large], scores[:n][large])
            scores = scores.astype(float)
            small = np.flatnonzero(self.is_small)
            scores[small] = (
                section_weight * whole[self.section[small]] + (1 - section_weight) * scores[small]
            )
            # A divided section is scored by the blend, not by its whole alone.
            divided = np.isin(self.section, self.section[small]) & large
            scores[:n][divided] = -np.inf
        order = np.lexsort((np.arange(len(scores)), self.codes, -scores))
        order = order[np.isfinite(scores[order])]
        _, first = np.unique(self.codes[order], return_index=True)
        best = order[np.sort(first)][:limit]
        return [self._row(int(i), float(scores[i])) for i in best]

    def _row(self, index: int, score: float) -> Ranked:
        name = self.names[self.codes[index]]
        if index >= len(self.units):
            return Ranked(name, score, None, "", "", "", "document")
        hit = self.units[index]
        section = self.parents[hit.section_key]
        return Ranked(
            name,
            score,
            hit.section_index,
            section.heading_path,
            section.text,
            hit.text,
            hit.level,
        )


def rank_documents(
    query: np.ndarray,
    units: Sequence[Unit],
    vectors: np.ndarray,
    parents: dict[tuple[str, int], Section],
    limit: int,
    section_weight: float | None = None,
) -> list[Ranked]:
    """Rank once, without keeping the index."""
    return Index(units, vectors, parents).rank(query, limit, section_weight)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def quality(
    queries: Sequence[Query], rankings: dict[str, list[str]], depth: int = DEPTH
) -> dict[str, dict[str, float]]:
    """Each query's reciprocal rank, top-1 and recall for its one approved target."""
    scores = {}
    for query in queries:
        ranked, relevant = rankings[query.id][:depth], {query.target}
        scores[query.id] = {
            "rr": reciprocal_rank(ranked, relevant),
            "top1": success_at_k(ranked, relevant, 1),
            "recall10": success_at_k(ranked, relevant, RECALL_AT),
        }
    return scores


def summarize(queries: Sequence[Query], scores: dict[str, dict[str, float]]) -> dict[str, dict]:
    """Means by query type, and over all queries."""
    summary = {}
    for name in (*TYPES, "all"):
        rows = [scores[q.id] for q in queries if name in (q.type, "all")]
        if rows:
            summary[name] = {
                "n": len(rows),
                "top1": float(np.mean([r["top1"] for r in rows])),
                "recall10": float(np.mean([r["recall10"] for r in rows])),
                "mrr": float(np.mean([r["rr"] for r in rows])),
            }
    return summary


def paired_bootstrap(
    before: Sequence[float], after: Sequence[float], samples: int = 10_000, seed: int = 869
) -> tuple[float, float, float]:
    """Mean per-query change with a 95% interval, resampling whole queries."""
    change = np.asarray(after, dtype=float) - np.asarray(before, dtype=float)
    draws = np.random.default_rng(seed).integers(0, len(change), (samples, len(change)))
    means = change[draws].mean(axis=1)
    low, high = np.percentile(means, [2.5, 97.5])
    return float(change.mean()), float(low), float(high)


def recommend(
    detail: tuple[float, float, float],
    others: Iterable[tuple[float, float, float]],
    coverage_change: float,
) -> str:
    """Apply the decision rule fixed before held-out scoring.

    Adopt when detail queries improve with an interval above zero, no other
    query type can plausibly lose more than the margin, and coverage under the
    embedding budget holds. Retain when a useful detail gain is ruled out or
    another type clearly loses more than the margin. Anything else is open.
    """
    others = list(others)
    if any(high < -MARGIN for _, _, high in others) or detail[2] < MARGIN:
        return "retain"
    if detail[1] > 0 and all(low >= -MARGIN for _, low, _ in others) and coverage_change >= -MARGIN:
        return "adopt"
    return "further_study"


# ---------------------------------------------------------------------------
# Queries, approval and the public boundary
# ---------------------------------------------------------------------------


def load_queries(path: Path, split: str | None = None) -> list[Query]:
    """Read a query file. Rows naming no split put every fourth one in tuning."""
    data = yaml.safe_load(path.read_text())
    for row in data["queries"]:
        if type(row.get("struck", False)) is not bool:
            raise ValueError("invalid query strike")
        if row.get("struck"):
            continue
        positions = row.get("paragraphs", [])
        if (
            not all(
                isinstance(row.get(key), str) and row[key].strip()
                for key in ("id", "type", "query", "target")
            )
            or row.get("split", "tuning") not in ("tuning", "held_out")
            or not isinstance(positions, list)
            or any(
                type(index) is not int or index < 0
                for index in [row.get("target_section", 0), *positions]
            )
        ):
            raise ValueError("invalid query fields")
    queries = [
        Query(
            id=row["id"],
            type=row["type"],
            split=row.get("split") or ("held_out" if i % 4 else "tuning"),
            corpus=data.get("corpus", "synthetic"),
            query=row["query"],
            target=row["target"],
            target_section=row.get("target_section", 0),
            paragraphs=tuple(row.get("paragraphs", ())),
        )
        for i, row in enumerate(data["queries"])
        if not row.get("struck")
    ]
    if len({q.id for q in queries}) != len(queries):
        raise ValueError("one population with unique query ids required")
    if unknown := {q.type for q in queries} - set(TYPES):
        raise ValueError(f"unknown query types: {sorted(unknown)}")
    return [q for q in queries if split in (None, q.split)]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def approve_queries(path: Path, approval: Path, approved_by: str) -> None:
    """Record that a reviewer accepted exactly these bytes."""
    record = {
        "sha256": _digest(path),
        "approved_by": approved_by,
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _write_new(approval, json.dumps(record, indent=2) + "\n")


def load_held_out(path: Path, approval: Path) -> list[Query]:
    """The held-out queries, only if their file is as the reviewer approved it."""
    if not approval.is_file():
        raise ApprovalError("the query file is not approved for held-out scoring")
    if json.loads(approval.read_text())["sha256"] != _digest(path):
        raise ApprovalError("the query file changed after it was approved")
    return load_queries(path, "held_out")


class VectorCache:
    """One model's embeddings, kept by content so a rerun embeds nothing twice."""

    def __init__(self, path: Path, provider, model: str) -> None:  # noqa: ANN001
        self.provider = provider
        self.model = model
        self._db = sqlite3.connect(path, timeout=120)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS vectors (key BLOB PRIMARY KEY, v BLOB)")
        self._db.execute("CREATE TABLE IF NOT EXISTS model (name TEXT)")
        named = self._db.execute("SELECT name FROM model").fetchone()
        if named is None and not self._db.execute("SELECT 1 FROM vectors LIMIT 1").fetchone():
            self._db.execute("INSERT INTO model VALUES (?)", (model,))
            self._db.commit()
        elif named != (model,):
            raise ValueError(f"{path} holds vectors of another model, not of {model}")
        self._counts: dict[str, int] = {}
        self.embedded = 0
        self.seconds = 0.0

    @property
    def bound(self) -> int:
        return self.provider.max_input_tokens

    def count(self, text: str) -> int:
        if text not in self._counts:
            self._counts[text] = self.provider.count_tokens(text)
        return self._counts[text]

    def fits(self, text: str) -> bool:
        return len(text) <= MAX_TOKENIZATION_CHARACTERS and self.count(text) <= self.bound

    def _read(self, keys: list[bytes]) -> dict[bytes, np.ndarray]:
        found = {}
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            marks = ",".join("?" * len(batch))
            rows = self._db.execute(f"SELECT key, v FROM vectors WHERE key IN ({marks})", batch)  # noqa: S608
            found.update((key, np.frombuffer(value, np.float32)) for key, value in rows)
        return found

    def _write(self, keys: list[bytes], vectors: Iterable[np.ndarray]) -> None:
        rows = [(k, np.asarray(v, np.float32).tobytes()) for k, v in zip(keys, vectors)]  # noqa: B905
        self._db.executemany("INSERT OR IGNORE INTO vectors VALUES (?, ?)", rows)
        self._db.commit()

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        """Unit-length vectors in order, embedding only what is missing."""
        if not texts:
            return np.zeros((0, self.provider.dimensions), np.float32)
        if not all(self.fits(t) for t in texts):
            raise ValueError("oversized embedding input")
        keys = [hashlib.sha256(t.encode()).digest() for t in texts]
        found = self._read(list(dict.fromkeys(keys)))
        missing = {k: t for k, t in zip(keys, texts, strict=True) if k not in found}
        ordered = sorted(missing.items(), key=lambda item: len(item[1]))
        started = time.perf_counter()
        for start in range(0, len(ordered), 256):
            batch = ordered[start : start + 256]
            encoded = self.provider._model.encode(
                [t for _, t in batch], normalize_embeddings=True, batch_size=16
            )
            self._write([k for k, _ in batch], encoded)
            found.update((k, v) for (k, _), v in zip(batch, encoded, strict=True))
            if len(ordered) > 2000 and start % 5120 == 0:
                print(f"  embedded {start}/{len(ordered)}", file=sys.stderr, flush=True)
        self.seconds += time.perf_counter() - started
        self.embedded += len(ordered)
        return np.vstack([found[k] for k in keys])


def open_cache(path: Path, threads: int) -> VectorCache:
    import torch

    from sage.adapters.embedding_nomic import (
        MODEL_REVISIONS,
        NOMIC_MODEL_NAME,
        NomicEmbeddingProvider,
    )

    torch.set_num_threads(threads)
    model = f"{NOMIC_MODEL_NAME}@{MODEL_REVISIONS[NOMIC_MODEL_NAME]}"
    return VectorCache(path, NomicEmbeddingProvider(), model)


# ---------------------------------------------------------------------------
# Corpora
# ---------------------------------------------------------------------------


@dataclass
class Corpus:
    name: str
    sections: list[Section]
    surfaces: dict[str, np.ndarray] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    doc_types: dict[str, str] = field(default_factory=dict)
    # Bounded passages the vault holds without a vector, which this run adds.
    unembedded: int = 0
    stored_agreement: float | None = None
    stored_checks: dict = field(default_factory=dict)
    retained: dict[tuple[str, int, int], np.ndarray] = field(default_factory=dict, repr=False)
    metric: Metric = field(default=_cosines, repr=False)

    @property
    def parents(self) -> dict[tuple[str, int], Section]:
        return {s.key: s for s in self.sections}


def live_connection(dsn: str):  # noqa: ANN201
    """Connect to a database this script must not change, held read-only by the server."""
    return psycopg.AsyncConnection.connect(
        dsn, autocommit=True, options="-c default_transaction_read_only=on"
    )


@asynccontextmanager
async def disposable_schema(dsn: str, schema: str) -> AsyncIterator:
    """A provisioned throwaway schema and its pool, dropped on the way out.

    Anything a killed run left under the same name is dropped first.
    """
    from sage.storage.postgres.pool import pool_from_conninfo

    drop = f'DROP SCHEMA IF EXISTS "{assert_disposable_target(schema)}" CASCADE'
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute(drop)
        await bootstrap_schema(conn, schema=schema, extensions=["vector"])
    pool = pool_from_conninfo(dsn, search_path=f"{schema},public")
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            await conn.execute(drop)


@asynccontextmanager
async def source_reader(
    source: str | psycopg.AsyncConnection,
) -> AsyncIterator[psycopg.AsyncConnection]:
    """All reads in a private run share one repeatable-read snapshot."""
    async with (
        await live_connection(source) if isinstance(source, str) else nullcontext(source)
    ) as conn:
        yield conn


def _vector(text: str) -> np.ndarray:
    return np.array(text[1:-1].split(","), np.float32)


async def read_vault(
    dsn: str | psycopg.AsyncConnection, vault: str, cache: VectorCache, states: list[str]
) -> Corpus:
    """Load a vault's current documents, reusing the vectors it already holds."""
    # The name is placed in SQL on the live connection, where quoting out of it
    # could lift the read-only setting.
    from sage.adapters.content_store_postgres import _passage_rows_only
    from sage.services.document_surface import embedding_text

    validate_schema_name(vault)
    if not states or vault == "synthetic":
        raise ValueError("explicit population required")
    async with source_reader(dsn) as conn:
        await conn.execute(f'SET search_path TO "{vault}", public')
        documents = await (
            await conn.execute(
                "SELECT id, title, coalesce(doc_type, '') FROM documents"
                " WHERE lifecycle_status = ANY(%s) ORDER BY id",
                (states,),
            )
        ).fetchall()
        ids = [row[0] for row in documents]
        rows = await (
            await conn.execute(
                "SELECT document_id, heading_path, content,"  # noqa: S608
                " chunk_index, section_index, embedding::text, keyword_content FROM chunks"
                f" WHERE document_id = ANY(%s) AND {_passage_rows_only()}"
                " ORDER BY document_id, chunk_index",
                (ids,),
            )
        ).fetchall()
        surfaces = await (
            await conn.execute(
                "SELECT document_id, embedding::text, matchable, orienting FROM document_surface"
                " WHERE authored_embedding AND embedding IS NOT NULL AND document_id = ANY(%s)",
                (ids,),
            )
        ).fetchall()
    by_document: dict[str, list[Chunk]] = defaultdict(list)
    held: dict[tuple[str, int, int], np.ndarray] = {}
    offsets: Counter = Counter()
    passages = []
    for document_id, heading, content, index, section, vector, authored in rows:
        if authored is not None and (authored != content or not authored):
            raise ValueError("unsupported non-contiguous projection")
        if not content:
            continue
        chunk = Chunk(document_id, heading, content, chunk_index=index, section_index=section)
        by_document[document_id].append(chunk)
        key = (document_id, chunk.section_key)
        if vector is not None:
            position = (*key, offsets[key])
            held[position] = _vector(vector)
            passages.append((embedding_input(heading, content), held[position]))
        offsets[key] += len(content)
    sections = [
        Section(document_id, group[0].section_key, group[0].heading_path, pieces)
        for document_id, chunks in by_document.items()
        for group in group_sections(chunks)
        if (pieces := tuple(c.content for c in group if c.content))
    ]
    if len({s.key for s in sections}) != len(sections):
        raise ValueError("non-contiguous section identity")
    corpus = Corpus(
        vault,
        sections,
        {doc: _vector(v) for doc, v, _, _ in surfaces},
        {row[0]: row[1] for row in documents},
        {row[0]: row[2] for row in documents},
        retained=held,
        unembedded=sum(1 for row in rows if row[2] and row[5] is None),
    )
    # Validate every row, including duplicate passage texts, before seeding.
    titles = [
        (embedding_text(DocumentSurface(doc, matchable, orienting)), corpus.surfaces[doc])
        for doc, _, matchable, orienting in surfaces
    ]
    minima = []
    for kind, population in (("passages", passages), ("surfaces", titles)):
        minimum = None
        for start in range(0, len(population), 128):
            batch = population[start : start + 128]
            inputs = [text for text, _ in batch]
            if not all(cache.fits(t) for t in inputs):
                raise ValueError("oversized stored embedding input")
            fresh = await cache.provider.embed(inputs)
            for (_, stored), current in zip(batch, fresh, strict=True):
                score = float(_cosines(stored[None, :], np.asarray(current))[0])
                if (
                    not np.isclose(np.linalg.norm(stored), 1, atol=1e-4)
                    or not 0.999 <= score <= 1.001
                ):
                    raise RuntimeError(f"stored vectors differ from the current model in {vault!r}")
                minimum = score if minimum is None else min(minimum, score)
        corpus.stored_checks[kind] = {"checked": len(population), "minimum": minimum}
        if minimum is not None:
            minima.append(minimum)
    corpus.stored_agreement = min(minima, default=None)
    return corpus


def synthetic_corpus(cache: VectorCache, path: Path = FIXTURE) -> Corpus:
    """The committed diary entries, divided as ingestion divides them."""
    data = yaml.safe_load(path.read_text())
    sections, titles = [], {}
    for document in data["documents"]:
        titles[document["id"]] = document["title"]
        text = "\n\n".join(document["paragraphs"])
        sections += ingestion_sections(document["id"], [(document["title"], text)], cache)
    return Corpus("synthetic", sections, titles=titles, doc_types=dict.fromkeys(titles, "diary"))


def ingestion_sections(
    document_id: str, sections: list[tuple[str, str]], cache: VectorCache
) -> list[Section]:
    """Divide sections with the ingestion service's own rule."""
    from sage.services.ingestion import IngestionService

    service = IngestionService.__new__(IngestionService)
    service._embedding = cache.provider
    chunks = service._passages_for_sections(document_id, sections)
    return [
        Section(document_id, g[0].section_key, g[0].heading_path, tuple(c.content for c in g))
        for g in group_sections(chunks)
    ]


async def load_corpus(name: str, args: argparse.Namespace, cache: VectorCache) -> Corpus:
    if name == "synthetic":
        return synthetic_corpus(cache)
    corpus = await read_vault(args.live_dsn, name, cache, args.states)
    corpus.metric = partial(_store_cosines, args.scratch_dsn)
    return corpus


def scoreable(queries: Sequence[Query], corpus: Corpus) -> tuple[list[Query], list[str]]:
    """Split off queries whose answering text the corpus does not hold.

    A reviewed query file is not edited when a document is later replaced or a
    row names a paragraph that is not there. Such a row has no right answer, so
    it is left out of every arm alike, and named in the results.
    """
    parents = corpus.parents
    kept, excluded = [], []
    for query in queries:
        section = parents.get((query.target, query.target_section))
        last = max(query.paragraphs, default=0)
        if section is not None and last < len(paragraphs_of(section.text)):
            kept.append(query)
        else:
            excluded.append(query.id)
    return kept, excluded


def index_for(corpus: Corpus, arm: str, spec: SmallSpec, cache: VectorCache) -> Index:
    units = build_arm(arm, corpus.sections, spec, cache.count, cache.bound)
    # A retained vector belongs to one source span. Only newly generated
    # evidence shares the text cache with other fresh embeddings.
    vectors = np.empty((len(units), cache.provider.dimensions), dtype=np.float32)
    missing = []
    for i, u in enumerate(units):
        stored = corpus.retained.get((*u.section_key, u.start)) if u.level == "section" else None
        if stored is None:
            missing.append(i)
        else:
            vectors[i] = stored
    if missing:
        vectors[missing] = cache.embed([units[i].input for i in missing])
    return Index(units, vectors, corpus.parents, corpus.surfaces, corpus.metric)


def subset(index: Index, keep: Sequence[int], corpus: Corpus) -> Index:
    keep = list(keep)
    return Index(
        [index.units[i] for i in keep],
        index.vectors[keep],
        corpus.parents,
        corpus.surfaces,
        index.metric,
    )


# ---------------------------------------------------------------------------
# The embedding budget
# ---------------------------------------------------------------------------


def budgeted(units: Sequence[Unit], cache: VectorCache) -> list[int]:
    """Indexes ingestion would embed, applying its own selector document by document.

    An arm's units share one document budget, as they would if ingestion wrote them.
    """
    from sage.services.selective_embedding import associated_indices, select_passages

    positions: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(units):
        positions[item.document_id].append(index)
    provider = SimpleNamespace(count_tokens=cache.count, max_input_tokens=cache.bound)
    projection = SimpleNamespace(discovery_evidence=None, adapter_version="evaluation")
    kept: list[int] = []
    for document_id, indexes in positions.items():
        chunks = [
            Chunk(
                document_id,
                units[i].heading_path,
                units[i].text,
                chunk_index=n,
                section_index=units[i].section_index,
            )
            for n, i in enumerate(indexes)
        ]
        selection = select_passages(chunks, projection, provider, "sha256:" + "0" * 64)
        for excerpt in selection.package.selected:
            kept += [indexes[n] for n in associated_indices(excerpt)]
    return sorted(set(kept))


def coverage(units: Sequence[Unit], kept: Sequence[int], sections: Sequence[Section]) -> float:
    """The share of section text that at least one embedded unit carries.

    Use the original span even when earlier duplicate pieces were omitted.
    """
    texts = {s.key: s.text for s in sections}
    reached = {key: np.zeros(len(text), dtype=bool) for key, text in texts.items()}
    for i in kept:
        item = units[i]
        reached[item.section_key][item.start : item.start + len(item.text)] = True
    return sum(int(r.sum()) for r in reached.values()) / sum(map(len, texts.values()))


# ---------------------------------------------------------------------------
# The stored path
# ---------------------------------------------------------------------------


_COPIED = ("documents", "document_tags", "chunks", "document_surface")


async def copy_vault(live_dsn: str | psycopg.AsyncConnection, pool, corpus: Corpus) -> None:  # noqa: ANN001
    """Copy a vault's current rows into the disposable schema, tables as they stand."""
    async with source_reader(live_dsn) as live, pool.connection() as conn:
        ids = sorted(corpus.titles)
        for table in _COPIED:
            columns = [
                f'"{row[0]}"'
                for row in await (
                    await conn.execute(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema = current_schema() AND table_name = %s"
                        " AND is_generated = 'NEVER' ORDER BY ordinal_position",
                        (table,),
                    )
                ).fetchall()
            ]
            names = ", ".join(columns)
            owner = "id" if table == "documents" else "document_id"
            source = f'COPY (SELECT {names} FROM "{corpus.name}".{table} WHERE {owner} = ANY(%s)) TO STDOUT'  # noqa: E501, S608
            async with live.cursor() as read, conn.cursor() as write:
                async with (
                    read.copy(source, (ids,)) as outgoing,
                    write.copy(f"COPY {table} ({names}) FROM STDIN") as incoming,
                ):
                    async for block in outgoing:
                        await incoming.write(block)


async def seed_synthetic(pool, corpus: Corpus) -> None:  # noqa: ANN001
    """Write the synthetic documents as ingestion leaves them, without derived text."""
    from sage.adapters.content_store_postgres import PostgresContentStore
    from sage.models.schemas import Document
    from sage.services.document_surface import compose_document_surface
    from sage.storage.postgres.graph_store import PostgresGraphStore

    graph, store = PostgresGraphStore(pool), PostgresContentStore(pool)
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for document_id, title in corpus.titles.items():
        document = Document(
            id=synthetic_id(document_id),
            title=title,
            source_type="markdown",
            source_path=f"imports/{document_id}.md",
            lifecycle_status="active",
            doc_type="diary",
            source_content_hash="sha256:" + hashlib.sha256(document_id.encode()).hexdigest(),
            adapter_version="evaluation",
            created_by="evaluation",
            created_at=stamp,
            last_modified_by="evaluation",
            updated_at=stamp,
        )
        await graph.insert_document(document)
        chunks = [
            Chunk(document.id, s.heading_path, piece, section_index=s.section_index)
            for s in corpus.sections
            if s.document_id == document_id
            for piece in s.pieces
        ]
        await store.index_chunks(
            document.id, [replace(c, chunk_index=i) for i, c in enumerate(chunks)]
        )
        await store.upsert_document_surface(compose_document_surface(document.id, document))


def synthetic_id(name: str) -> str:
    """The stored form of a fixture document's name."""
    return f"{hashlib.sha256(name.encode()).hexdigest()[:8]}_{name}"


async def write_arm(pool, base: str, arm: str, index: Index, stored: Callable[[str], str]) -> dict:  # noqa: ANN001
    """Store one arm's units in a ``chunks`` table of its own and report its cost."""
    schema = assert_disposable_target(f"{base}_{arm}")
    lines = []
    for n, item in enumerate(index.units):
        vector = "[" + ",".join(map(repr, index.vectors[n].tolist())) + "]"
        lines.append(
            (stored(item.document_id), item.heading_path, item.text, n, item.section_index, vector)
        )
    async with pool.connection() as conn:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'CREATE TABLE "{schema}".chunks (LIKE "{base}".chunks INCLUDING ALL)')
        started = time.perf_counter()
        async with (
            conn.cursor() as cur,
            cur.copy(
                f'COPY "{schema}".chunks (document_id, heading_path, content, chunk_index,'
                " section_index, embedding) FROM STDIN"
            ) as copy,
        ):
            for line in lines:
                await copy.write_row(line)
        elapsed = time.perf_counter() - started
        # Facets the baseline rows carry, so filters and structure act alike.
        await conn.execute(
            f'UPDATE "{schema}".chunks a SET doc_type = d.doc_type, project = d.project,'  # noqa: S608
            f' lifecycle_status = d.lifecycle_status FROM "{base}".documents d'
            " WHERE d.id = a.document_id"
        )
        await conn.execute(
            f'UPDATE "{schema}".chunks a SET indexed_structure = b.indexed_structure'  # noqa: S608
            f" FROM (SELECT DISTINCT ON (document_id, heading_path) document_id, heading_path,"
            f' indexed_structure FROM "{base}".chunks) b'
            " WHERE b.document_id = a.document_id AND b.heading_path = a.heading_path"
        )
    async with await psycopg.AsyncConnection.connect(pool.conninfo, autocommit=True) as conn:
        await conn.execute(f'VACUUM FULL ANALYZE "{schema}".chunks')
        size = await (
            await conn.execute(
                "SELECT pg_total_relation_size(c), pg_indexes_size(c)"
                " FROM (SELECT %s::regclass AS c) t",
                (f'"{schema}".chunks',),
            )
        ).fetchone()
    return {"total_bytes": size[0], "index_bytes": size[1], "load_seconds": elapsed}


class ArmContentStore:
    """The baseline store with one arm's vectors behind its semantic search.

    A hit on a small passage is returned with its whole section, so a caller
    sees the surrounding context whichever level matched.
    """

    def __init__(self, base, arm, parents: dict[tuple[str, int], Section]) -> None:  # noqa: ANN001
        self._base = base
        self._arm = arm
        self._parents = parents

    def __getattr__(self, name: str) -> object:
        return getattr(self._base, name)

    async def search_semantic(self, *args: object, **kwargs: object) -> list[SearchResult]:
        rows = await self._arm.search_semantic(*args, **kwargs)
        for row in rows:
            parent = self._parents.get((row.document_id, row.section_index))
            if parent is not None and not row.is_document_surface:
                row.content = parent.text
        return rows


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def paragraph_vectors(corpus: Corpus, queries: Sequence[Query], cache: VectorCache) -> dict:
    """Each query's answering paragraphs alone, under the heading they belong to."""
    parents, texts = corpus.parents, {}
    for query in queries:
        section = parents[(query.target, query.target_section)]
        parts = paragraphs_of(section.text)
        chosen = "".join(parts[i] for i in query.paragraphs) if query.paragraphs else section.text
        try:
            text = embedding_input(section.heading_path, chosen)
        except TokenizerInputTooLargeError:
            continue
        if cache.fits(text):
            texts[query.id] = text
    return dict(zip(texts, cache.embed(list(texts.values())), strict=True))


def prevalence(
    corpus: Corpus, queries: Sequence[Query], vectors: dict, index: Index, cache: VectorCache
) -> dict[str, dict]:
    """Per query: did a wrong document win, and would the answer alone have beaten it?"""
    alone = paragraph_vectors(corpus, queries, cache)
    rows = {}
    for query in queries:
        top = index.rank(vectors[query.id], 2)
        rival = next((r for r in top if r.document_id != query.target), None)
        wins = bool(top and top[0].document_id == query.target)
        mine = None
        if query.id in alone:
            value = index.metric(alone[query.id][None, :], vectors[query.id])[0]
            if np.isfinite(value):
                mine = float(value)
        diluted = None
        if mine is not None:
            diluted = bool(
                not wins
                and rival
                and (
                    mine > rival.score or (mine == rival.score and query.target < rival.document_id)
                )
            )
        rows[query.id] = {
            "target_first": wins,
            "answer_alone": mine,
            "rival": rival.score if rival else None,
            "diluted": diluted,
        }
    return rows


def semantic_rankings(
    index: Index, queries: Sequence[Query], vectors: dict, weight: float | None = None
) -> dict[str, list[Ranked]]:
    return {q.id: index.rank(vectors[q.id], FUSION_DEPTH, weight) for q in queries}


def ids_of(rows: Iterable) -> list[str]:
    return [r.document_id for r in rows]


def query_vectors(queries: Sequence[Query], cache: VectorCache) -> dict[str, np.ndarray]:
    return dict(zip([q.id for q in queries], cache.embed([q.query for q in queries]), strict=True))


async def stored_run(
    args: argparse.Namespace,
    corpus: Corpus,
    indexes: dict[str, Index],
    queries: Sequence[Query],
    cache: VectorCache,
    label: str,
) -> dict:
    """Rank through the real store and service in disposable schemas, and time it."""
    from sage.adapters.content_store_postgres import PostgresContentStore
    from sage.config import STORED_CONFIG_CONTEXT, VaultConfig
    from sage.models.schemas import DiscoverRequest
    from sage.services.retrieval import RetrievalService
    from sage.services.vault_registry import VaultRegistryService
    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage.postgres.pool import pool_from_conninfo

    synthetic = corpus.name == "synthetic"
    stored = synthetic_id if synthetic else str
    original = {stored(d): d for d in corpus.titles}
    base = f"sage_test_passres_{label}" if synthetic else "sage_test_passres_private"
    vectors = query_vectors(queries, cache)
    out: dict = {"rankings": {}, "cost": {}, "latency_ms": {}, "parity": {}, "sections": {}}
    async with disposable_schema(args.scratch_dsn, base) as pool:
        if synthetic:
            await seed_synthetic(pool, corpus)
            row = (VaultRegistryService.get_default_config("synthetic", "Synthetic", "evaluation"),)
        else:
            await copy_vault(args.live_dsn, pool, corpus)
            async with source_reader(args.live_dsn) as conn:
                row = await (
                    await conn.execute(f'SELECT config FROM "{corpus.name}".vault_config')  # noqa: S608
                ).fetchone()
        config = VaultConfig.model_validate(row[0], context=STORED_CONFIG_CONTEXT)
        async with await psycopg.AsyncConnection.connect(
            args.scratch_dsn, autocommit=True, options=f"-c search_path={base},public"
        ) as conn:
            await conn.execute("ANALYZE " + ", ".join(f'"{base}".{t}' for t in _COPIED))
        keyword = PostgresContentStore(pool)
        graph = PostgresGraphStore(pool)
        lexical = {q.id: await keyword.search_bm25(q.query, FUSION_DEPTH) for q in queries}
        parents = {(stored(d), n): s for (d, n), s in corpus.parents.items()}
        try:
            for arm, index in indexes.items():
                out["cost"][arm] = await write_arm(pool, base, arm, index, stored)
                arm_pool = pool_from_conninfo(
                    args.scratch_dsn, search_path=f"{base}_{arm},{base},public"
                )
                await arm_pool.open()
                try:
                    store = PostgresContentStore(arm_pool)
                    ranks: dict = defaultdict(dict)
                    timings, agree, right = [], 0, {}
                    service = RetrievalService(
                        graph, ArmContentStore(keyword, store, parents), cache.provider, config
                    )
                    for q in queries:
                        vector = vectors[q.id].tolist()
                        for _ in range(args.repeats):
                            started = time.perf_counter()
                            rows = await store.search_semantic(vector, FUSION_DEPTH)
                            timings.append(1000 * (time.perf_counter() - started))
                        expected = [
                            stored(r.document_id) for r in index.rank(vectors[q.id], RECALL_AT)
                        ]
                        agree += ids_of(rows)[: len(expected)] == expected
                        fused = rrf_fuse(rows, lexical[q.id], DEPTH)
                        ranks["semantic"][q.id] = ids_of(rows)
                        ranks["hybrid"][q.id] = ids_of(fused)
                        hit = next((r for r in rows if r.document_id == stored(q.target)), None)
                        right[q.id] = bool(hit and hit.section_index == q.target_section)
                        if arm == "small":
                            own = await store.search_bm25(q.query, FUSION_DEPTH)
                            ranks["hybrid_own_keywords"][q.id] = ids_of(rrf_fuse(rows, own, DEPTH))
                        for mode, hybrid in (("service_semantic", False), ("service_hybrid", True)):
                            response = await service.discover(
                                DiscoverRequest(query=q.query, mode="semantic", use_hybrid=hybrid)
                            )
                            ranks[mode][q.id] = [h.document.id for h in response.results]
                    out["rankings"][arm] = {
                        mode: {k: [original[d] for d in v] for k, v in by_query.items()}
                        for mode, by_query in ranks.items()
                    }
                    out["latency_ms"][arm] = {
                        "p50": float(np.percentile(timings, 50)),
                        "p95": float(np.percentile(timings, 95)),
                        "samples": len(timings),
                    }
                    out["parity"][arm] = agree / len(queries)
                    out["sections"][arm] = right
                finally:
                    await arm_pool.close()
            after = {q.id: await keyword.search_bm25(q.query, FUSION_DEPTH) for q in queries}
            out["keyword_unchanged"] = all(ids_of(after[k]) == ids_of(lexical[k]) for k in after)
        finally:
            async with pool.connection() as conn:
                for arm in indexes:
                    await conn.execute(f'DROP SCHEMA IF EXISTS "{base}_{arm}" CASCADE')
    return out


def embedding_time(corpus: Corpus, spec: SmallSpec, cache: VectorCache, count: int) -> dict:
    """Seconds to embed the same randomly drawn sections in each arm, uncached.

    Each arm runs twice, in opposite orders, and the faster run is kept. The
    corpus estimate scales by text, and covers embedding alone.
    """
    size = min(count, len(corpus.sections))
    places = np.random.default_rng(869).choice(len(corpus.sections), size, replace=False)
    drawn = [corpus.sections[i] for i in places]
    share = sum(len(s.text) for s in drawn) / sum(len(s.text) for s in corpus.sections)
    inputs = {}
    for arm in ARMS:
        units = build_arm(arm, drawn, spec, cache.count, cache.bound)
        inputs[arm] = sorted((u.input for u in units), key=len)

    def seconds(texts: list[str]) -> float:
        started = time.perf_counter()
        cache.provider._model.encode(texts, normalize_embeddings=True, batch_size=16)
        return time.perf_counter() - started

    seconds(inputs["baseline"][:20])
    taken: dict[str, list[float]] = defaultdict(list)
    for arm in (*ARMS, *reversed(ARMS)):
        taken[arm].append(seconds(inputs[arm]))
    return {
        arm: {
            "inputs": len(inputs[arm]),
            "seconds": min(taken[arm]),
            "corpus_minutes": min(taken[arm]) / share / 60,
        }
        for arm in ARMS
    }


def integrity(corpus: Corpus, indexes: dict[str, Index], cache: VectorCache) -> dict:
    """Whether the divided text rejoins, and today's division still holds."""
    texts: dict[tuple[str, int], list[str]] = defaultdict(list)
    for item in indexes["small"].units:
        texts[item.section_key].append(item.text)
    combined, original = indexes["two_level"], indexes["baseline"]
    rows = [i for i, u in enumerate(combined.units) if u.level == "section"]
    return {
        "sections": len(corpus.sections),
        "sections_rejoined": sum("".join(texts[s.key]) == s.text for s in corpus.sections),
        "baseline_vectors_kept": [combined.units[i] for i in rows] == list(original.units)
        and np.array_equal(combined.vectors[rows], original.vectors[: len(original.units)]),
        "over_input_bound": sum(
            cache.count(u.input) > cache.bound for u in indexes["small"].units if u.level == "small"
        ),
    }


async def run_tune(args: argparse.Namespace, cache: VectorCache) -> dict:
    """Choose the small-passage size and combination on tuning queries alone."""
    scores: dict[str, list[float]] = defaultdict(list)
    table: dict[str, dict] = {}
    excluded: list[str] = []
    for path in args.queries:
        queries = load_queries(path, "tuning")
        corpus = await load_corpus(queries[0].corpus, args, cache)
        queries, missing = scoreable(queries, corpus)
        if not queries:
            raise ValueError("no scoreable tuning queries")
        excluded += missing
        vectors = query_vectors(queries, cache)
        variants = {"baseline": (index_for(corpus, "baseline", SPECS[0], cache), None)}
        for spec in SPECS:
            variants[f"small/{spec.label}"] = (index_for(corpus, "small", spec, cache), None)
            both = index_for(corpus, "two_level", spec, cache)
            variants[f"two_level/{spec.label}"] = (both, None)
            for weight in (0.25, 0.5):
                variants[f"blend{weight}/{spec.label}"] = (both, weight)
        for name, (index, weight) in variants.items():
            ranked = semantic_rankings(index, queries, vectors, weight)
            per_query = quality(queries, {k: ids_of(v) for k, v in ranked.items()})
            scores[name] += [per_query[q.id]["rr"] for q in queries]
            table.setdefault(name, {})[corpus.name] = summarize(queries, per_query)
    means = {name: float(np.mean(values)) for name, values in scores.items()}
    # The primary comparison is the best-score combination; the blends inform
    # the report and are never what gets frozen.
    chosen = max(SPECS, key=lambda s: means[f"two_level/{s.label}"])
    return {
        "spec": asdict(chosen),
        "mean_rr": means,
        "by_corpus": table,
        "n": len(scores["baseline"]),
        "excluded": excluded,
        "query_files": [_digest(p) for p in args.queries],
    }


async def run_evaluate(args: argparse.Namespace, cache: VectorCache) -> dict:
    queries = (
        load_held_out(args.queries, args.approval)
        if args.split == "held_out"
        else load_queries(args.queries, "tuning")
    )
    frozen = json.loads(args.frozen.read_text())
    if _digest(args.queries) not in frozen["query_files"]:
        raise ApprovalError("the settings were not frozen on this query file")
    spec = SmallSpec(**frozen["spec"])
    corpus = await load_corpus(queries[0].corpus, args, cache)
    queries, excluded = scoreable(queries, corpus)
    if not queries:
        raise ValueError("no scoreable held-out queries")
    vectors = query_vectors(queries, cache)
    indexes = {arm: index_for(corpus, arm, spec, cache) for arm in ARMS}
    stored = await stored_run(args, corpus, indexes, queries, cache, corpus.name)

    rankings = stored.pop("rankings")
    lengths = Counter(dict.fromkeys(corpus.titles, 0))
    for section in corpus.sections:
        lengths[section.document_id] += len(section.text)
    kept = {arm: budgeted(index.units, cache) for arm, index in indexes.items()}
    extra = {}
    for arm, index in indexes.items():
        extra[arm] = {"budgeted": subset(index, kept[arm], corpus)}
        if arm != "baseline":
            extra[arm]["capped"] = subset(index, cap_small_units(index.units, 32), corpus)
    for arm, variants in extra.items():
        for name, index in variants.items():
            ranked = semantic_rankings(index, queries, vectors)
            rankings[arm][name] = {k: ids_of(v) for k, v in ranked.items()}

    result: dict = {
        "corpus": corpus.name,
        "split": args.split,
        "spec": asdict(spec),
        "documents": len(corpus.titles),
        "stored_agreement": corpus.stored_agreement,
        "stored_checks": corpus.stored_checks,
        "passages_without_stored_vector": corpus.unembedded,
        "queries": {q.id: asdict(q) for q in queries},
        "excluded": excluded,
        "prevalence": prevalence(corpus, queries, vectors, indexes["baseline"], cache),
        "integrity": integrity(corpus, indexes, cache),
        "rankings": rankings,
        "scores": {
            arm: {mode: quality(queries, by_query) for mode, by_query in modes.items()}
            for arm, modes in rankings.items()
        },
        "wrong_top_length_percentile": {
            arm: _length_bias(queries, modes["semantic"], lengths)
            for arm, modes in rankings.items()
        },
        "units": {
            arm: {
                "vectors": len(index.units),
                "tokens": sum(cache.count(u.input) for u in index.units),
                "budgeted_vectors": len(kept[arm]),
                "budget_coverage": coverage(index.units, kept[arm], corpus.sections),
            }
            for arm, index in indexes.items()
        },
        **stored,
    }
    return result


def _length_bias(
    queries: Sequence[Query], rankings: dict[str, list[str]], lengths: Counter
) -> dict[str, float | int | None]:
    """Where wrong first results sit in the corpus by document length, 0 to 1."""
    ordered = np.sort(np.array(list(lengths.values())))
    wrong = [rankings[q.id][0] for q in queries if rankings[q.id] and rankings[q.id][0] != q.target]
    places = [float(np.searchsorted(ordered, lengths[d], "right") / len(ordered)) for d in wrong]
    return {"n": len(wrong), "mean": float(np.mean(places)) if places else None}


# ---------------------------------------------------------------------------
# Private report
# ---------------------------------------------------------------------------


def _change(rows: list[tuple[dict, dict, str]], metric: str = "rr") -> tuple[float, float, float]:
    return paired_bootstrap([b[metric] for b, _, _ in rows], [a[metric] for _, a, _ in rows])


def render_report(results: list[dict]) -> str:
    """Aggregates and labels are identifying evidence. Keep this report private."""
    lines = [
        "# Passage resolution: held-out results",
        "",
        f"Reciprocal ranks count a target down to rank {DEPTH}. The service returns ten",
        "results, so in the service rows a target below tenth counts as missing.",
        "Compare arms within a search, not one search with another.",
        "",
    ]
    modes = ("semantic", "hybrid", "service_semantic", "service_hybrid", "budgeted")
    for result in (*results, None):
        name = result["corpus"] if result else "all corpora"
        group = [result] if result else results
        lines += [
            f"## {name}",
            "",
            "| search | arm | type | n | top-1 | recall@10 | MRR | MRR change (95%) | worse |",
            "|---|---|---|---:|---:|---:|---:|---|---:|",
        ]
        for mode in modes:
            for arm in ARMS:
                for kind in (*TYPES, "all"):
                    rows = [
                        (r["scores"]["baseline"][mode][qid], r["scores"][arm][mode][qid], qid)
                        for r in group
                        for qid, q in r["queries"].items()
                        if kind in (q["type"], "all")
                    ]
                    if not rows:
                        continue
                    after = [a for _, a, _ in rows]
                    cells = [
                        f"{np.mean([a[m] for a in after]):.3f}" for m in ("top1", "recall10", "rr")
                    ]  # noqa: E501
                    change = worse = "–"
                    if arm != "baseline":
                        mean, low, high = _change(rows)
                        change = f"{mean:+.3f} ({low:+.3f} to {high:+.3f})"
                        worse = str(sum(a["rr"] < b["rr"] for b, a, _ in rows))
                    lines.append(
                        f"| {mode} | {arm} | {kind} | {len(rows)} | "
                        + " | ".join([*cells, change, worse])
                        + " |"
                    )
        lines.append("")
    lines += ["## Cost and integrity", ""]
    for result in results:
        diluted = [
            result["prevalence"][qid]
            for qid, q in result["queries"].items()
            if q["type"] == "detail"
        ]
        lines += [
            f"### {result['corpus']}",
            "",
            f"- documents {result['documents']}; settings {result['spec']}",
            f"- queries scored {len(result['queries'])}; "
            f"left out because the corpus lacks their answer {len(result['excluded'])}",
            f"- detail queries lost to a wrong document "
            f"{sum(not d['target_first'] for d in diluted)}/{len(diluted)}, of which the answer "
            f"alone would have won {sum(d['diluted'] is True for d in diluted)}"
            f" (answer comparison unavailable for "
            f"{sum(d['diluted'] is None for d in diluted)} detail queries)",
            f"- integrity {json.dumps(result['integrity'])}; "
            f"keyword results unchanged {result['keyword_unchanged']}",
            f"- stored-vector agreement {result['stored_agreement']}; passages given a vector "
            f"for this run {result['passages_without_stored_vector']}",
            f"- stored rows verified {json.dumps(result.get('stored_checks', {}))}",
            "",
            "| arm | vectors | tokens | total MB | index MB | load s | p50 ms | p95 ms | "
            "budget coverage | store parity | right section | wrong-top length |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for arm in ARMS:
            units, cost, late = (result[k][arm] for k in ("units", "cost", "latency_ms"))
            bias = result["wrong_top_length_percentile"][arm]
            lines.append(
                f"| {arm} | {units['vectors']} | {units['tokens']} | "
                f"{cost['total_bytes'] / 1e6:.1f} | {cost['index_bytes'] / 1e6:.1f} | "
                f"{cost['load_seconds']:.1f} | "
                f"{late['p50']:.1f} | {late['p95']:.1f} | {units['budget_coverage']:.3f} | "
                f"{result['parity'][arm]:.2f} | "
                f"{np.mean(list(result['sections'][arm].values())):.3f} | "
                f"{'–' if bias['mean'] is None else format(bias['mean'], '.2f')} (n={bias['n']}) |"
            )
        lines.append("")
    lines += ["## Decision rule", ""]
    asked = {q["type"] for r in results for q in r["queries"].values()}
    if absent := [kind for kind in TYPES if kind not in asked]:
        lines.append(f"Not applied: no queries of type {', '.join(absent)}.")
        return "\n".join(lines) + "\n"
    for arm in ("small", "two_level"):
        for mode in ("semantic", "hybrid"):
            by_type = {
                kind: _change(
                    [
                        (r["scores"]["baseline"][mode][qid], r["scores"][arm][mode][qid], qid)
                        for r in results
                        for qid, q in r["queries"].items()
                        if q["type"] == kind
                    ]
                )
                for kind in TYPES
            }
            moved = min(
                r["units"][arm]["budget_coverage"] - r["units"]["baseline"]["budget_coverage"]
                for r in results
            )
            verdict = recommend(by_type["detail"], [by_type[k] for k in TYPES[1:]], moved)
            lines.append(f"- {arm}, {mode}: **{verdict}** (coverage change {moved:+.3f})")
    return "\n".join(lines) + "\n"


def _write_new(path: Path, text: str) -> None:
    """Refuse to replace an earlier run's output."""
    with path.open("x") as handle:
        handle.write(text)


class HashProvider:
    """A repeatable stand-in for the embedding model: equal text, equal vector."""

    dimensions = 768
    max_input_tokens = 2048
    model_id = "stand-in"

    def count_tokens(self, text: str) -> int:
        return max(len(text.split()), len(text) // 40)

    def vector(self, text: str) -> np.ndarray:
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8])
        drawn = np.random.default_rng(seed).normal(size=self.dimensions)
        return (drawn / np.linalg.norm(drawn)).astype(np.float32)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.vector(t).tolist() for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self.vector(text).tolist()


class VocabularyProvider(HashProvider):
    """Texts are as similar as the words they share, so dilution is expressible."""

    def __init__(self) -> None:
        self._model = SimpleNamespace(encode=self.encode)

    def vector(self, text: str) -> np.ndarray:
        total = np.zeros(self.dimensions)
        for word in re.findall(r"[a-z]+", text.lower()):
            total += super().vector(word)
        return (total / (np.linalg.norm(total) or 1)).astype(np.float32)

    def encode(self, texts: list[str], **_: object) -> np.ndarray:
        return np.array([self.vector(t) for t in texts])


def synthetic_scores() -> dict:
    """No database, downloads, user inputs or persistent caches."""
    cache = VectorCache(Path(":memory:"), VocabularyProvider(), "vocabulary")
    queries = load_queries(FIXTURE)
    corpus = synthetic_corpus(cache)
    vectors = query_vectors(queries, cache)
    scores = {}
    for arm in ARMS:
        index = index_for(corpus, arm, SmallSpec("paragraph", 24), cache)
        ranks = semantic_rankings(index, queries, vectors)
        scores[arm] = summarize(queries, quality(queries, {k: ids_of(v) for k, v in ranks.items()}))
    return scores


def main() -> int:
    args = sys.argv[1:]
    if args == ["synthetic"]:
        print(json.dumps(synthetic_scores(), sort_keys=True))
        return 0
    if len(args) == 3 and args[0] == "private":
        from scripts.passage_resolution_private import private_run

        return private_run(Path(args[1]), Path(args[2]))
    if args == ["export-method", "--owner-reviewed"]:
        # The only approved public vocabulary. No input derived from a run.
        print(json.dumps({"arms": ARMS, "metrics": ["mrr", "top1", "recall10"]}))
        return 0
    print(
        "Expected synthetic, private INPUT OUTPUT, or export-method --owner-reviewed.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
