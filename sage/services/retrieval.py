"""Retrieval service: semantic, keyword, and deterministic discover modes.

Covers behavioral tests BH-020, BH-027 through BH-030, BH-059 through BH-061,
BH-069, BH-070, BH-084 through BH-088.

Semantic mode:
  - Pure vector search (default) or hybrid vector+BM25 via RRF (BH-027, BH-028).
  - Filters by lifecycle_status != failed pipeline (BH-020).
  - Scope gating: all, authoritative, specific, filtered.

Keyword mode (BH-059, BH-060, BH-061):
  - BM25-only search. No query embedding required.
  - Same pipeline and scope gating as semantic mode.

Deterministic mode:
  - Exact heading path prefix match within a single document (BH-029).
  - Rejects documents with failed pipeline (BH-021, via pipeline gate).
  - Returns 404 for non-existent heading paths (BH-030).
"""

import difflib
import logging
import math
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final

import pydantic_core

from sage.adapters.interfaces import (
    ALL_FACET_FIELDS,
    DOCUMENT_FACET_FIELDS,
    HEADING_PATH_SEPARATOR,
    PRINCIPAL_FIELDS,
    TIER3_FIELD_PREFIX,
    ContentStore,
    EmbeddingProvider,
    FacetFieldCounts,
    GraphStore,
    SearchResult,
    StorageQueryError,
)
from sage.adapters.tokenization import TokenizerInputTooLargeError
from sage.api.errors import (
    DocumentNotFoundError,
    HeadingNotFoundError,
    MissingFieldError,
    PipelineIncompleteError,
    SemanticQueryTooLongError,
    StorageQueryFailedError,
    Tier3SchemaViolationError,
    UndeclaredEdgeTypeError,
)
from sage.config import VaultConfig, document_scope
from sage.instrumentation.performance import observe_operation
from sage.instrumentation.timing import (
    NULL_QUERY_TIMER,
    NullQueryTimer,
    PhaseCollector,
    QueryTimer,
    _NullPhaseCollector,
)
from sage.models.coverage import ProcessingCoverage
from sage.models.edge_registry import AuxiliaryRegistry
from sage.models.enums import (
    LIGHT_DEFAULT_THRESHOLD,
    FacetField,
    PipelineStatus,
    ResponseMode,
    RetrievalMode,
    RetrievalScope,
    RetrievalTarget,
)
from sage.models.graph_rows import EdgeQueryRow
from sage.models.schemas import (
    DiscoverHit,
    DiscoverRequest,
    DiscoverResponse,
    Document,
    DocumentSummary,
    DocumentSummaryLight,
    EdgeHit,
    FacetHit,
    RetrievalFilters,
)
from sage.models.wire import to_wire
from sage.services._tier3_query import (
    normalize_tier3_filter,
    resolve_tier3_facets,
    resolve_tier3_sort,
)
from sage.services.deprecations import (
    carried_components,
    response_field_warnings,
    warnings_for,
)
from sage.services.passage_split import group_sections, section_text
from sage.services.read_diagnostics import build_not_found_detail
from sage.utils.date_parsing import parse_document_date
from sage.utils.rrf import DEFAULT_RRF_K, rrf_fuse


def _provenance_constraints(
    filters: RetrievalFilters | None,
) -> dict[str, str | tuple[str, ...] | None]:
    """The write-provenance constraints storage executes, or an empty dict.

    A principal value that resolved to keys by display name is its key set.
    """
    if filters is None or filters.provenance is None:
        return {}
    return filters.provenance.store_constraints()


# How many display names a principal value that matched nothing is answered with.
_NEAREST_NAME_COUNT: Final = 3


def _nearest_names(value: str, names: dict[str, str | None]) -> list[str]:
    """The display names closest to ``value``, most similar first."""
    folded = value.casefold()
    distinct = sorted({name for name in names.values() if name is not None})
    ranked = sorted(
        distinct,
        key=lambda name: (
            -difflib.SequenceMatcher(None, folded, name.casefold()).ratio(),
            name,
        ),
    )
    return ranked[:_NEAREST_NAME_COUNT]


logger = logging.getLogger(__name__)

# Filter keys the content store can pre-filter on as chunk-row columns. Pure
# pushdown sets (every active key in this set) bypass the graph-store
# document_id IN-clause resolution entirely. Keep in sync with
# ``_FILTERABLE_COLUMNS`` in sage/adapters/content_store_postgres.py.
_CHUNK_PUSHDOWN_KEYS = frozenset({"doc_type", "lifecycle_status", "project"})

# Over-fetch multipliers applied to ``DiscoverRequest.limit`` when
# computing how many candidate chunks the content store returns before
# post-search dedup, RRF re-rank, and min_relevance culls. See
# ``RetrievalService._fetch_limit`` for the tier semantics.
_FETCH_MULTIPLIER_NONE = 5
_FETCH_MULTIPLIER_PUSHDOWN = 3
_FETCH_MULTIPLIER_MIXED = 10

# How many matching documents each relevance boost asks the graph store for.
# The boosts score by position and prepend what the result does not already
# hold, so an uncapped search would push every match ahead of the content hits
# the caller searched for and count them all into ``total_available``. What the
# cap costs is bounded by the store ranking the cut it takes and drawing it
# from the documents the caller's filters admit; see the call sites.
_BOOST_CUT_LIMIT: Final[int] = 100

# Size of a tool result at which the reference client stops delivering it
# inline and falls back to the disk round-trip. Measured 2026-09-06 against
# Claude Code by bisecting catalog responses on a live MCP surface: 49,977
# delivered bytes arrived inline and 50,193 did not, which brackets a round
# 50,000 to within 23 bytes. The bound is on the tool result's own text, not
# on the JSON-escaped envelope the client wraps it in -- that envelope
# measured 55,341 and 55,583 at the same two points, landing on nothing
# round. So the ceiling and the budget below are denominated in the same
# unit ``_serialized_response_bytes`` reports.
#
# The client counts characters where this counts bytes. The two coincide for
# ASCII and diverge upward for anything multibyte, so a byte budget is on the
# conservative side of that difference and needs no allowance for it.
#
# This is a property of the caller, not of SAGE, and another client may bound
# something else entirely. See docs/process/mcp-inline-budget-calibration.md
# for the procedure, which is worth re-running when the client changes.
_MEASURED_INLINE_CEILING_BYTES = 50000

# Default budget below which a tool result is delivered inline. Ten percent
# under the measured ceiling, and that margin is a margin rather than a
# measurement: it absorbs the hint's own bytes, which are merged after the
# size is taken and so are absent from it (155 bytes on the catalog shape),
# and it leaves room for a client whose ceiling sits somewhat below the one
# above. Override per-process via ``SAGE_MCP_INLINE_BUDGET_BYTES``. Catalog
# mode attaches a ``recommended_limit`` hint when the serialized response
# exceeds this budget.
DEFAULT_MCP_INLINE_BUDGET_BYTES = 45000

# Coverage scopes under which a dimension leaves no unmatched content behind:
# everything was represented, or there was nothing to represent. Any other
# scope (limited, unknown, pending) may hide source content a search did not
# match (CAS-ADR-059, CAS-ADR-061).
_DISCOVERY_SETTLED_SCOPES = frozenset({"complete", "not_applicable"})


def coverage_limits_discovery(coverage: ProcessingCoverage, *, semantic: bool) -> bool:
    """Whether a hit's coverage leaves unmatched source content possible.

    Keyword indexing counts in every mode; passage embeddings count only for a
    semantic search. A ``not_applicable`` dimension is a declared absence, not
    a limitation, so it never raises the coverage advisory.
    """
    if coverage.keyword_indexing.scope not in _DISCOVERY_SETTLED_SCOPES:
        return True
    return semantic and coverage.passage_embeddings.scope not in _DISCOVERY_SETTLED_SCOPES


# Per-field value cap applied to facet aggregation when the request
# carries no explicit ``facet_value_limit``. Declared vocabularies sit
# far below this, so the cap only ever bites free-text tags -- the one
# facet whose vocabulary grows with the corpus. The default keeps the
# no-options orientation call bounded at any corpus size; each row's
# ``total_distinct`` makes the truncation visible and names the limit
# that reaches the full vocabulary.
DEFAULT_FACET_VALUE_LIMIT = 50

# Shortest excerpt a scored response is cut to in order to fit the inline
# budget. A policy margin rather than a measurement: enough for a heading line
# and a sentence or two of the matched passage. Below it an excerpt stops
# answering the search, and re-paging to fewer whole passages serves the
# caller better, so the response falls back to the ``recommended_limit`` hint.
_EXCERPT_FLOOR_CHARS: Final[int] = 200


def _resolve_mcp_inline_budget_bytes() -> int:
    """Resolve the MCP inline budget per call (not at import).

    Mirrors the pattern from ``sage/services/documents.py``'s
    ``SAGE_MAX_INLINE_CONTENT_BYTES`` resolver: read the env var each
    call so tests (and operators) can override without restarting the
    process. Invalid or non-positive values fall back to the default.
    """
    raw = os.environ.get("SAGE_MCP_INLINE_BUDGET_BYTES")
    if not raw:
        return DEFAULT_MCP_INLINE_BUDGET_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MCP_INLINE_BUDGET_BYTES
    return value if value > 0 else DEFAULT_MCP_INLINE_BUDGET_BYTES


def _serialized_response_bytes(response: DiscoverResponse) -> int:
    """Size of the response in the encoding the MCP runtime delivers.

    The tool layer hands the runtime a plain dict -- the wire rendering
    in ``sage.models.wire`` -- and the runtime encodes it with
    ``pydantic_core.to_json(..., indent=2)``. Both halves are reproduced
    here through that same function, so this is the delivered byte count
    rather than an approximation of it, and it cannot drift from the
    delivered shape by restating the rule differently.

    Indentation is not a rounding error at this scale. It costs bytes
    per element rather than per byte of content, so the delta grows
    with value count: about 1% on fifty thousand-character tags, and
    17% on the high-cardinality short-value vocabularies the per-field
    count cap exists for. A compact measurement therefore understates
    the delivered size most in exactly the shape the budget hint is
    for, and the facets recommendation is fitted to this number with no
    margin to absorb the difference.

    One thing it does not include: a hint is merged into the response
    after its size is taken, so a response that ends up carrying a
    budget hint is delivered that many bytes larger than this reports
    -- 155 on the catalog shape. That reaches nothing. The response it
    understates is the over-budget one, which is not delivered inline
    on any reading of the number, and a re-call at the recommendation
    fits and so carries no hint to account for.
    """
    dumped = to_wire(response)
    return len(pydantic_core.to_json(dumped, fallback=str, indent=2))


def _largest_fitting_prefix(
    response: DiscoverResponse,
    budget: int,
    ceiling: int,
    truncate: Callable[[DiscoverResponse, int], DiscoverResponse],
) -> int | None:
    """Largest ``n`` in ``[1, ceiling]`` whose truncated response fits.

    Measured rather than modelled, and shared by both budget hints
    because both were modelled the same wrong way. Scaling a count by
    ``budget / size`` treats the response's fixed part -- the envelope,
    and anything else that does not shrink with the count -- as though
    it shrank too, so it names more than fits and the re-call lands
    above budget by that fixed part times the fraction the response was
    over.

    Size is monotone in ``n``, so the search is a binary one, and the
    responses these hints annotate are small enough that a logarithmic
    number of serializations is not worth modelling around. For the row
    and value truncations that is because raising ``n`` never removes a
    row or a value. For the passage excerpt it holds less directly: the
    excerpt hint's count of cut passages falls as the cap rises, but each
    passage that stops being cut gains at least one byte, which is at
    least what the count's digits can lose, so size never decreases.
    Returns None when nothing in range fits; what that means is the
    caller's to decide.
    """
    low, high = 1, ceiling
    best: int | None = None
    while low <= high:
        mid = (low + high) // 2
        if _serialized_response_bytes(truncate(response, mid)) <= budget:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


def _response_at_row_count(response: DiscoverResponse, count: int) -> DiscoverResponse:
    """The response a re-page at ``limit=count`` would produce.

    A lower limit returns the same rows in the same order, truncated,
    and leaves ``total_available`` alone -- it counts what matched, not
    what was returned.

    The first half of that is a premise, not an observation, and it is
    supplied by the catalog ordering being total: the store appends the
    document's primary key to every ORDER BY it builds, so no two rows
    tie and two calls with the same filters cannot disagree about which
    rows a prefix holds. Without it the simulation measures a prefix the
    re-page would not return, and recommends a limit fitted to the wrong
    rows.
    """
    return response.model_copy(update={"results": response.results[:count]})


def _apply_catalog_budget_hint(
    response: DiscoverResponse, *, size: int | None = None, budget: int | None = None
) -> None:
    """Annotate the response with a budget hint when it exceeds the inline ceiling.

    Measures the serialized response in bytes via
    ``_serialized_response_bytes``. When the size is over budget,
    computes the largest ``recommended_limit`` whose re-page fits, and
    merges the hint into ``response.hints``. No-op when there are no
    results — empty responses are trivially inline.

    ``recommended_limit`` is always present, unlike its facets sibling,
    because callers have been able to rely on that since it shipped.
    Where no limit fits -- a single record wider than the whole budget
    -- it falls back to 1, which is the smallest re-page there is and
    the same answer the previous proportional model gave in that case.

    Advisory only — the response is not truncated.

    The recommendation is exact only where a re-page returns a prefix of
    the same rows, which ``_response_at_row_count`` states as a premise and
    the caller must supply. Catalog and edge enumeration supply it through a
    total order. Semantic and keyword modes do not, since their candidate
    fetch scales with the limit, so there the recommendation is an estimate.

    ``size`` and ``budget`` accept measurements the caller already holds of
    this same response, and default to taking them here. The budget policy's
    fallback branch has both, and the responses it hands over are by
    definition the largest ones -- over budget even in the light shape -- so
    re-serializing to re-derive a number already in hand spends the most
    exactly where it costs the most. This is the same measurement, not a
    cheaper one.
    """
    if not response.results:
        return
    if size is None:
        size = _serialized_response_bytes(response)
    if budget is None:
        budget = _resolve_mcp_inline_budget_bytes()
    if size <= budget:
        return
    fitting = _largest_fitting_prefix(
        response, budget, len(response.results) - 1, _response_at_row_count
    )
    recommended = fitting if fitting is not None else 1
    budget_hint: dict[str, object] = {
        "reason": "response_exceeds_inline_budget",
        "response_size_bytes": size,
        "budget_bytes": budget,
        "recommended_limit": recommended,
    }
    if response.hints is None:
        response.hints = budget_hint
    else:
        response.hints = {**response.hints, **budget_hint}


def _degraded_catalog_candidate(
    response: DiscoverResponse, *, full_size: int, budget: int
) -> DiscoverResponse:
    """The response a degrade to the light shape would deliver.

    Built in full, hint included, so the caller can measure the delivered
    bytes rather than estimate them. The sibling budget hint is merged after
    its own measurement is taken and leans on the budget's margin to absorb
    its bytes; that is sound where the hint annotates a response already over
    budget, and unsound here, where the measurement decides whether this
    response is under it.

    Rows are re-projected from ``DocumentSummary`` rather than from the
    ``Document`` they came from: the decision is made on the assembled
    response, after the abstract null-out and the vocabulary warnings have
    both moved the byte count. Anything that is not a full document summary
    passes through untouched.
    """
    rows = [
        hit.model_copy(update={"document": DocumentSummaryLight.from_summary(hit.document)})
        if isinstance(hit, DiscoverHit) and isinstance(hit.document, DocumentSummary)
        else hit
        for hit in response.results
    ]
    degrade_hint: dict[str, object] = {
        "reason": "catalog_response_degraded_to_light",
        "full_response_size_bytes": full_size,
        "budget_bytes": budget,
        "response_mode": ResponseMode.LIGHT.value,
        "carried_shape": DocumentSummaryLight.__name__,
    }
    merged = degrade_hint if response.hints is None else {**response.hints, **degrade_hint}
    # The light rows' deprecation warning is part of what the degrade delivers,
    # so it is measured with the candidate rather than added after the decision.
    merged = _with_light_row_warnings({**merged}, rows)
    return response.model_copy(update={"results": rows, "hints": merged})


def _with_light_row_warnings(hints: dict[str, object] | None, rows: list) -> dict | None:
    """``hints`` with the warnings owed by the rows' shapes and coverage, each once."""
    carried = {
        type(hit.document).__name__ for hit in rows if isinstance(hit, DiscoverHit)
    } | carried_components(rows)
    owed = response_field_warnings("search", carried)
    if not owed:
        return hints
    hints = {} if hints is None else hints
    existing = list(hints.get("warnings") or [])
    missing = [warning for warning in owed if warning not in existing]
    if missing:
        hints["warnings"] = [*existing, *missing]
    return hints


def _apply_catalog_budget_policy(response: DiscoverResponse, request: DiscoverRequest) -> None:
    """Fit an over-budget catalog response inline, or hint at how to.

    Three outcomes, and a response reaches exactly one of them:

    - Under budget: delivered as it was built, with no hint.
    - Over budget, and the light shape fits: delivered in the light shape,
      saying so. Identity columns plus ``doc_type`` and ``tier3_metadata``
      survive; the rest is dropped. The alternative is not a full response --
      it is a response the client stops delivering inline and writes to disk,
      which costs the caller every field rather than the eight this drops.
    - Over budget and the light shape does not fit either: delivered
      unchanged with the ``recommended_limit`` hint, exactly as before.
      Degrading a response that will not be delivered inline anyway would
      spend fields for nothing.

    ``recommended_limit`` is absent from the degrade outcome by construction:
    the response fits, so there is no re-page to recommend. A caller
    switching on ``hints["reason"]`` therefore sees one outcome, never two
    merged into an unreadable state.

    Eligibility for the second outcome is one condition here, and the other
    two are the dispatcher's. An explicit ``response_mode`` is a caller's
    instruction about payload depth, so ``full`` is honored even when
    honoring it costs the inline delivery, and ``light`` has nothing left to
    degrade and must not be reported as though it had. Retrieval mode and
    result target are not re-checked: the dispatcher reaches this only in
    catalog mode, and only after the edges and facets targets have taken
    their own routes, so a check for either would be a branch no test could
    reach -- and an unreachable branch reads as the guarantee while
    something else is providing it.
    """
    if not response.results:
        return
    size = _serialized_response_bytes(response)
    budget = _resolve_mcp_inline_budget_bytes()
    if size <= budget:
        return
    if request.response_mode is None:
        candidate = _degraded_catalog_candidate(response, full_size=size, budget=budget)
        if _serialized_response_bytes(candidate) <= budget:
            response.results = candidate.results
            response.hints = candidate.hints
            return
    _apply_catalog_budget_hint(response, size=size, budget=budget)


def _scored_excerpt_candidate(
    response: DiscoverResponse, cap: int, *, full_size: int, budget: int
) -> DiscoverResponse:
    """The scored response with every passage longer than ``cap`` cut to it.

    Built in full, hint included, for the reason ``_degraded_catalog_candidate``
    gives: the measurement decides whether this response is under the budget,
    so the hint's own bytes have to be in it. A passage is cut to its first
    ``cap`` characters and nothing else on the hit moves -- not the score, not
    the heading path, not the document summary. Passages at or under the cap
    are left whole, so a response whose weight sits in one long passage keeps
    every other passage intact.
    """
    excerpted = 0
    rows: list[DiscoverHit | FacetHit] = []
    for hit in response.results:
        content = hit.chunk_content if isinstance(hit, DiscoverHit) else None
        if content is not None and len(content) > cap:
            rows.append(hit.model_copy(update={"chunk_content": content[:cap]}))
            excerpted += 1
        else:
            rows.append(hit)
    excerpt_hint: dict[str, object] = {
        "reason": "scored_response_excerpted",
        "full_response_size_bytes": full_size,
        "budget_bytes": budget,
        "excerpt_chars": cap,
        "excerpted_count": excerpted,
    }
    merged = excerpt_hint if response.hints is None else {**response.hints, **excerpt_hint}
    return response.model_copy(update={"results": rows, "hints": merged})


def _apply_scored_budget_policy(response: DiscoverResponse, request: DiscoverRequest) -> None:
    """Fit an over-budget semantic or keyword response inline, or hint at how to.

    Three outcomes, and a response reaches exactly one of them:

    - Under budget: delivered as it was built, with no hint.
    - Over budget, and cutting the longest passages fits: every passage longer
      than one shared cap is cut to its first ``cap`` characters, where the
      cap is the largest whose delivered response fits and is never below
      ``_EXCERPT_FLOOR_CHARS``. The hint names the cap and how many passages
      it cut. A passage is what a scored caller searched for, so the remedy
      shortens passages rather than removing any, and leaves every other
      field -- abstracts a caller asked for included -- where it was.
    - Over budget and no such cap fits: delivered unchanged with the
      ``recommended_limit`` hint. Cutting passages from a response that will
      not be delivered inline anyway would spend them for nothing.

    The recommendation is advisory in a way the catalog one is not. A catalog
    re-page returns a prefix of the same rows, which the store's total order
    guarantees; a scored re-page fetches candidates in proportion to the
    limit, so a smaller page can rank a different set. The largest fitting
    prefix of this response is the best estimate available, not a promise.

    An explicit ``response_mode`` suppresses the excerpt, as it suppresses the
    catalog degrade: ``full`` asks for whole passages at any size, and
    ``light`` has none to cut.
    """
    if not response.results:
        return
    size = _serialized_response_bytes(response)
    budget = _resolve_mcp_inline_budget_bytes()
    if size <= budget:
        return
    if request.response_mode is None:
        longest = max(
            (
                len(hit.chunk_content)
                for hit in response.results
                if isinstance(hit, DiscoverHit) and hit.chunk_content is not None
            ),
            default=0,
        )

        def candidate_at(resp: DiscoverResponse, cap: int) -> DiscoverResponse:
            return _scored_excerpt_candidate(resp, cap, full_size=size, budget=budget)

        # No passage longer than the floor means no cap the floor admits can
        # cut anything, so the search could only return a result discarded
        # below.
        if longest > _EXCERPT_FLOOR_CHARS:
            cap = _largest_fitting_prefix(response, budget, longest - 1, candidate_at)
            if cap is not None and cap >= _EXCERPT_FLOOR_CHARS:
                candidate = candidate_at(response, cap)
                response.results = candidate.results
                response.hints = candidate.hints
                return
    _apply_catalog_budget_hint(response, size=size, budget=budget)


def _facets_response_at_cap(response: DiscoverResponse, cap: int) -> DiscoverResponse:
    """The facets response a re-call at ``cap`` would produce.

    Faithful because a lower cap changes exactly one thing: each row
    keeps the first ``cap`` of its values. They arrive ordered by
    descending count then value, and the re-call's own rows would be
    ordered the same way, so the prefix is the same prefix. Each row's
    ``total_distinct`` is computed before any cap and is unchanged.

    That the two orders agree rests on this one being total, and it is:
    the counts come from a GROUP BY on the field, so a value appears
    once per row and ``value ASC`` has no tie left to break. The sibling
    ``_response_at_row_count`` needs the same property and does not get
    it for free -- documents tie on every sortable column, so the store
    supplies it with a primary-key tiebreak.
    """
    rows = [
        row.model_copy(update={"values": dict(list(row.values.items())[:cap])})
        if isinstance(row, FacetHit)
        else row
        for row in response.results
    ]
    return response.model_copy(update={"results": rows})


def _facets_recommended_value_limit(response: DiscoverResponse, budget: int) -> int | None:
    """Largest cap below the one in force whose re-call fits the budget.

    The search is ``_largest_fitting_prefix``; what this adds is the
    range. Beyond the fixed part that helper's docstring describes, a
    proportional model has a second error here: it would scale the
    widest row, which need not be the heaviest. A wide row of short
    vocabulary values and a narrow row of long tags put the bytes and
    the entry count in different rows, and only the entry count is what
    such a model reads. Simulation truncates every row and measures the
    result, so both errors fall out together.

    Returns None when no cap below the one in force fits, which is the
    caller's signal to omit the recommendation rather than name a
    re-call that would not help. That covers both the degenerate cap of
    one and the case where a single value is wider than the whole
    budget. The facets hint can omit the key where the catalog hint
    cannot: it is new here, so nothing has been able to rely on it.
    """
    cap_in_force = max(
        (len(row.values) for row in response.results if isinstance(row, FacetHit)),
        default=0,
    )
    return _largest_fitting_prefix(response, budget, cap_in_force - 1, _facets_response_at_cap)


def _apply_facets_budget_hint(response: DiscoverResponse) -> None:
    """Annotate a facets response that exceeds the inline ceiling.

    The per-field value cap bounds a facets response by *count*, which
    makes its size independent of corpus size and tagging density but
    says nothing about bytes: fifty long tag strings clear the cap and
    still bust the ceiling. This is the byte-denominated companion to
    that count bound, not a replacement for it -- nothing is truncated
    here, and the cap's own semantics are untouched.

    Separate from the catalog hint because the re-call differs. The
    catalog hint names ``limit``, which this target rejects; the
    parameter that shrinks a facets response is ``facet_value_limit``,
    so the hint carries ``recommended_facet_value_limit`` under its own
    ``reason``. A caller switching on the catalog reason is never handed
    a payload whose ``recommended_limit`` is silently absent.

    The recommendation is measured rather than modelled: it is the
    largest cap below the one in force whose simulated re-call fits.
    See ``_facets_recommended_value_limit`` for why the proportional
    model the catalog hint uses does not transfer to this target. It is
    omitted when no such cap exists, so the hint never names a re-call
    that would not help.
    """
    if not response.results:
        return
    size = _serialized_response_bytes(response)
    budget = _resolve_mcp_inline_budget_bytes()
    if size <= budget:
        return
    budget_hint: dict[str, object] = {
        "reason": "facets_response_exceeds_inline_budget",
        "response_size_bytes": size,
        "budget_bytes": budget,
    }
    # Computed before the hint is attached, so the simulated re-call
    # carries what the real one would: the vocabulary warnings, and no
    # budget hint of its own.
    recommended = _facets_recommended_value_limit(response, budget)
    if recommended is not None:
        budget_hint["recommended_facet_value_limit"] = recommended
    if response.hints is None:
        response.hints = budget_hint
    else:
        response.hints = {**response.hints, **budget_hint}


@dataclass(frozen=True)
class RankingSettings:
    """What decides the order of a semantic search. The defaults are what callers are served.

    ``arm_depth`` is how many documents each list gives the fusion, and ``pool``
    how many fused documents the boosts see. ``None`` derives each from the request.
    """

    arm_depth: int | None = None
    pool: int | None = None
    fusion_constant: int = DEFAULT_RRF_K
    keyword_weight: float = 1.0
    # The most a very recent document's score is raised by, as a fraction.
    recency_boost: float = 0.10
    title_boost: bool = True
    abstract_boost: bool = True


class RetrievalService:
    def __init__(
        self,
        graph_store: GraphStore,
        content_store: ContentStore,
        embedding_provider: EmbeddingProvider,
        config: VaultConfig,
        *,
        query_timer: QueryTimer | NullQueryTimer = NULL_QUERY_TIMER,
        ranking: RankingSettings = RankingSettings(),
    ) -> None:
        self._graph = graph_store
        self._content = content_store
        if content_store is not None:
            content_store.bind_processing_store(graph_store)
        self._embedding = embedding_provider
        self._config = config
        self._query_timer = query_timer
        self._ranking = ranking

    @staticmethod
    def _fetch_limit(request: DiscoverRequest) -> int:
        """Compute content store fetch limit.

        Over-fetch headroom compensates for post-search culls: the
        failed-pipeline and scope exclusions applied to each hit, the inner
        RRF re-rank fetch multiplier, and the optional ``min_relevance``
        threshold. Document-level dedup no longer draws on it: both scored
        arms count their ``limit`` in documents, so a fetch of N rows is
        already N distinct documents. The size of the headroom depends on
        what kind of filtering the candidate set has already been through:

        * No filters → 5x.
        * All pushdownable (``doc_type``, ``lifecycle_status``,
          ``project``) → 3x. The content store has already filtered at the
          column level, so less remains to cull.
        * Mixed (any of ``tags``, ``pipeline_status``, ``document_ids``,
          ``tier3_metadata``) → 10x. Graph-resolved ``document_id`` IN
          clause may
          bloat the candidate set when the resolved doc set is large;
          conservative backstop keeps recall high.
        """
        if not request.filters:
            return request.limit * _FETCH_MULTIPLIER_NONE
        f = request.filters
        has_any_filter = bool(
            f.doc_type
            or f.lifecycle_status
            or f.exclude_terminal_lifecycle
            or f.project
            or f.tags
            or f.pipeline_status
            or f.document_ids
            or f.source_type
            or f.tier3_metadata
            or _provenance_constraints(f)
        )
        if not has_any_filter:
            return request.limit * _FETCH_MULTIPLIER_NONE
        is_mixed = bool(
            f.tags
            or f.pipeline_status
            or f.document_ids
            or f.source_type
            or f.tier3_metadata
            or _provenance_constraints(f)
            or f.exclude_terminal_lifecycle
        )
        return request.limit * (_FETCH_MULTIPLIER_MIXED if is_mixed else _FETCH_MULTIPLIER_PUSHDOWN)

    async def _content_filters(
        self,
        request: DiscoverRequest,
    ) -> tuple[dict[str, str | list[str]] | None, bool]:
        """Build the pre-search filter dict for the content store.

        Resolves all metadata filters into a content-store pre-filter so
        the content-store top-K cutoff operates on the correct corpus. Two
        kinds of filters merge here:

        * Chunk-level (``_CHUNK_PUSHDOWN_KEYS``): ``doc_type``,
          ``lifecycle_status``, and ``project`` are stored on each chunk
          row. Passed through directly to the content store as column
          predicates (for ``doc_type``, for the other two).
        * Document-level: ``tags``, ``pipeline_status``,
          ``document_ids``, ``tier3_metadata``. Resolved against the
          graph store into a list of matching ``document_id`` values
          which is then attached to the chunk filter as an IN clause.

        Returns ``(filters, has_doc_constraints)``. ``has_doc_constraints``
        is True when a graph-store resolution ran and might have produced
        an empty ``document_id`` list. When True and the resolved
        ``document_id`` list is empty, callers short-circuit to an empty
        result rather than running an unfiltered chunk search. Pure
        pushdown filter sets do not need the short-circuit because
        the content store returns zero rows naturally when no chunk matches.
        """
        if not request.filters:
            return None, False

        f = request.filters
        result: dict[str, str | list[str]] = {}
        if f.doc_type:
            result["doc_type"] = f.doc_type
        if f.lifecycle_status:
            result["lifecycle_status"] = f.lifecycle_status
        if f.project:
            result["project"] = f.project

        # Validate tier3 filter keys against the resolved doc_type's
        # metadata_schema even on the pure-pushdown path (defense in
        # depth — a tier3 filter is non-pushdownable today, so this
        # branch is unreachable, but the validation belongs with the
        # tier3 presence check rather than with the SQL path).
        if f.tier3_metadata:
            self._validate_tier3_filter_keys(f.tier3_metadata, f.doc_type)

        # Non-pushdownable filters still need a graph-store SQL
        # resolution into a document_id IN clause.
        # ``exclude_terminal_lifecycle`` joins this set rather than the
        # pushdown one above: it is a negation, and the chunk-row
        # pre-filter renders equality and set membership only. Pushing
        # the complement instead would agree with the SQL predicate on
        # every declared state and disagree on an undeclared one, which
        # is the case a negation exists to survive.
        has_non_pushdown = bool(
            f.tags
            or f.pipeline_status
            or f.document_ids
            or f.source_type
            or f.tier3_metadata
            or _provenance_constraints(f)
            or f.exclude_terminal_lifecycle
        )
        if has_non_pushdown:
            # Filter resolution wants the full match set, not a page;
            # use an unbounded limit. The SQL ceiling is the documents
            # table size pre-filter, which is bounded at vault scale.
            matching_docs, _ = await self._graph.query_documents(
                filters=self._graph_filters(f),
                limit=10_000_000,
                offset=0,
            )
            result["document_id"] = [doc.id for doc in matching_docs]

        return (result or None, has_non_pushdown)

    def _graph_filters(self, filters: RetrievalFilters | None) -> dict[str, object] | None:
        """A request's filters in the shape the graph store's SQL expects.

        Six calls in this service hand a caller's own filters to the graph
        store, and all six read this one translation: the document-id
        resolution above, the wildcard drill-down, catalog enumeration and its
        facet sibling, and both relevance boosts -- which must narrow the set
        they rank rather than the cut they receive. A hand-rolled second copy
        is how one of them comes to omit a key, and an omitted key is silent,
        because the SQL that results is a valid query for a wider set of
        documents than the caller asked for. The count is of caller-filter
        paths, not of every filtered read: a query assembled from a stored
        pattern rather than from a request is a different translation with
        different defaults, and does not belong here.

        Reads the vault config, which is why this is no longer a static
        method: ``exclude_terminal_lifecycle`` names a rule, and the set
        of states it excludes is the vault's to declare. Resolving it
        here rather than at the caller is what keeps a listing and the
        count that opens it reading one derivation -- the alternative,
        a client enumerating the states it believes are terminal, is a
        second copy of a vocabulary it does not own.
        """
        if not filters:
            return None
        out: dict[str, object] = {}
        if filters.doc_type:
            out["doc_type"] = filters.doc_type
        if filters.lifecycle_status:
            out["lifecycle_status"] = filters.lifecycle_status
        if filters.exclude_terminal_lifecycle:
            terminal = tuple(sorted(self._config.lifecycle.terminal_states()))
            if terminal:
                out["exclude_lifecycle_statuses"] = terminal
        if filters.project:
            out["project"] = filters.project
        if filters.pipeline_status:
            out["pipeline_status"] = filters.pipeline_status
        if filters.tags:
            out["tags"] = filters.tags
        if filters.document_ids:
            out["document_ids"] = filters.document_ids
        if filters.source_type:
            out["source_type"] = filters.source_type.value
        if filters.tier3_metadata:
            out["tier3_metadata"] = normalize_tier3_filter(
                self._config, filters.tier3_metadata, filters.doc_type
            )
        if _provenance_constraints(filters):
            out["provenance"] = _provenance_constraints(filters)
        return out or None

    def _boost_filters(self, request: DiscoverRequest) -> dict[str, object] | None:
        """Everything constraining a boost's cut, filters and scope together.

        Scope reaches a request outside ``RetrievalFilters`` and so is not part
        of the translation above, which the content path also reads. Only
        AUTHORITATIVE adds anything here: it is a rule about a row, and a
        capped search that ranks over rows the caller cannot use starves it the
        way an unfiltered cut starves a filtered caller. SPECIFIC is a rule
        about the *request* -- it admits nothing at all unless the request
        named document ids, which are already a filter -- so it has nothing to
        push down and loses nothing by staying at the gate.
        """
        out = self._graph_filters(request.filters) or {}
        if request.scope == RetrievalScope.AUTHORITATIVE:
            out["has_authority_scope"] = True
        return out or None

    @staticmethod
    def _active_filters(request: DiscoverRequest) -> dict[str, object]:
        """The filter fields actually constraining this request.

        A ``RetrievalFilters`` instance is truthy whatever its fields hold, so
        presence of the object says nothing about whether anything was
        constrained. Everything reporting on active filters reads this, rather
        than the object, so a response cannot both name a filter scope and list
        no filters.
        """
        if not request.filters:
            return {}
        f = request.filters
        active: dict[str, object] = {}
        if f.doc_type:
            active["doc_type"] = f.doc_type
        if f.project:
            active["project"] = f.project
        if f.lifecycle_status:
            active["lifecycle_status"] = f.lifecycle_status
        if f.exclude_terminal_lifecycle:
            # Reported as the caller set it rather than as the states it
            # resolved to: this dict answers "what did you ask for",
            # and a vault's terminal set is not something the caller
            # named or can be held to.
            active["exclude_terminal_lifecycle"] = True
        if f.tags:
            active["tags"] = f.tags
        if f.document_ids:
            active["document_ids"] = f.document_ids
        if f.pipeline_status:
            active["pipeline_status"] = f.pipeline_status
        if f.source_type:
            active["source_type"] = f.source_type.value
        if f.tier3_metadata:
            active["tier3_metadata"] = f.tier3_metadata
        if f.provenance is not None and f.provenance.constraints():
            active["provenance"] = f.provenance.constraints()
        return active

    @staticmethod
    def _build_hints(
        raw_count: int,
        request: DiscoverRequest,
    ) -> dict[str, object] | None:
        """Build hints dict when results are empty.

        Two scenarios:
        * ``raw_count > 0``: chunks were fetched but post-filtering culled
          them. Hints surface ``total_before_filtering`` so callers see
          the gap.
        * ``raw_count == 0`` AND filters were active: pre-resolution
          found zero matching documents, so no chunks were even searched.
          Hints surface the active filters with ``total_before_filtering=0``
          so callers see what filtered out.
        * ``raw_count == 0`` and no filters: no useful hints — return None.
        """
        if raw_count == 0 and not request.filters:
            return None
        hints: dict[str, object] = {"total_before_filtering": raw_count}
        active = RetrievalService._active_filters(request)
        if active:
            hints["active_filters"] = active
        if request.scope and request.scope != RetrievalScope.ALL:
            hints["scope"] = request.scope.value
        return hints

    def _vocabulary_warnings(self, request: DiscoverRequest) -> list[str]:
        """Advisories for filter values outside this vault's vocabularies.

        doc_type and lifecycle_status draw their accepted values from
        vault config, not from a Python enum, so an unrecognized value
        cannot be refused at validation time the way an enum-typed
        filter is. Left unremarked it returns a successful empty
        response that a caller cannot tell apart from a defined value
        with no matches -- so the negative is only trustworthy if they
        first build their own positive control.

        Keyed on vocabulary membership, never on the result count: a
        recognized value that simply matches nothing is a true zero and
        must stay silent.
        """
        if not request.filters:
            return []
        warnings: list[str] = []
        checks = (
            ("doc_type", request.filters.doc_type, self._config.valid_doc_type_values()),
            (
                "lifecycle_status",
                request.filters.lifecycle_status,
                self._config.valid_lifecycle_status_values(),
            ),
        )
        for field, value, vocabulary in checks:
            if value and value not in vocabulary:
                warnings.append(
                    f"Filter {field}={value!r} is not among this vault's "
                    f"configured values: {sorted(vocabulary)!r}. No document "
                    f"can carry it, so the empty result reflects the filter "
                    f"rather than the vault's contents."
                )
        return warnings

    @staticmethod
    def _merge_hints(response: DiscoverResponse, addition: dict[str, object]) -> None:
        """Fold extra keys into a response's hints without discarding it."""
        if response.hints is None:
            response.hints = dict(addition)
            return
        merged = {**response.hints, **addition}
        # Advisories accumulate. Several can apply to one response and they are
        # attached from different points -- the mode handler knows what its own
        # search did, the dispatcher knows the request's filter vocabulary --
        # so a plain key overwrite would keep only whichever ran last.
        existing_warnings = response.hints.get("warnings")
        added_warnings = addition.get("warnings")
        if existing_warnings and added_warnings:
            merged["warnings"] = [*existing_warnings, *added_warnings]
        response.hints = merged

    # A single term carries no conjunction to explain; below this the empty
    # result is a plain miss and an advisory would misdirect.
    _MIN_CONJUNCTION_TERMS = 2

    async def _keyword_search_warnings(self, request: DiscoverRequest, raw_count: int) -> list[str]:
        """Advisory for a keyword term search that ran and matched nothing.

        Keyword mode is conjunctive: a document matches only if its text
        carries every term. An empty result therefore reads two ways -- the
        vault holds nothing on the subject, or the query asked for too many
        terms at once -- and nothing in the response distinguishes them, so a
        caller who did not build a positive control reads it as the former.

        Called only from the term-search path, with the row count that search
        returned, and only for a response that came back empty. All three
        conditions are load-bearing. A caller-supplied filter that resolves to
        no documents short-circuits before any search runs, and post-filtering
        (``min_relevance``) can empty a result the search did fill; in either
        case the response is empty while documents carrying the terms may well
        exist, so an advisory keyed on the response alone would assert a fact
        about the corpus that nothing established. The count alone is no more
        sufficient in the other direction: a response can carry documents the
        search never counted, and a sentence explaining an empty result has
        nothing to explain beside them. The third is applied by the caller
        rather than here, because the response is the one thing this helper
        cannot see.

        The terms come from the backend's own parse, because the words typed
        are not the terms required -- stopwords are dropped and the rest
        stemmed. Three shapes get their own treatment: a query the backend read
        as admitting alternatives is not conjunctive and gets no conjunction
        advisory; a query whose every word was discarded gets an advisory of
        its own, since nothing was searched for at all; and a query the backend
        answered within a single passage is described at that scope rather than
        at the document's, since the two make different sentences true of the
        same empty result.

        The scope comes from the parse for the same reason the terms do. It
        cannot be inferred from the query text without re-deriving the
        backend's own dispatch, and it cannot be read off ``all_required``,
        which says every term is required and nothing about where.
        """
        if raw_count:
            return []
        query = (request.query or "").strip()
        # "*" is the filter-only listing form; it never reaches the term search.
        if not query or query == "*":
            return []
        parse = await self._content.parse_keyword_query(query)

        # Under an active constraint the miss is established only within the
        # slice it selected, so the sentence must not claim more than that.
        scope = " within the active filters" if self._active_filters(request) else ""

        if not parse.terms:
            # A query that rendered only exclusions did search -- for chunks
            # lacking those terms -- so it is not the discarded-input case.
            if parse.excluded:
                rendered = ", ".join(repr(t) for t in parse.excluded)
                return [
                    f"This query asked only for absences ({rendered}) and matched "
                    f"nothing{scope}, which means the terms it asked to avoid are "
                    "everywhere. Add a term to search for, rather than only terms "
                    "to avoid."
                ]
            return [
                "This query carried no searchable terms: every word in it was discarded "
                "by the vault's text-search configuration as a stopword or punctuation, "
                'so nothing was searched for. Use a distinctive term, or mode="semantic", '
                "which does not drop words."
            ]

        if not parse.all_required or len(parse.terms) < self._MIN_CONJUNCTION_TERMS:
            return []

        rendered = ", ".join(repr(t) for t in parse.terms)
        if parse.adjacent:
            # The chunk is named here and nowhere else: a phrase is the one
            # predicate still scoped to a single passage, because adjacency
            # across a passage boundary is not meaningful. It is also stricter
            # than a conjunction -- a passage can carry every term and still
            # miss -- so telling such a caller to quote a phrase would name
            # the thing they already did.
            return [
                f"This query parsed to {len(parse.terms)} terms ({rendered}) that a single "
                f"passage must carry adjacently, in that order, because the query "
                f"contains a phrase. No passage does{scope} -- terms held apart, or "
                "split across two passages of one document, do not match. Try "
                'unquoting the phrase, using fewer terms, or mode="semantic".'
            ]
        if not parse.document_scoped:
            # Ordered after adjacency because a phrase already names the
            # passage and names the stricter condition; leading with the scope
            # would replace a precise sentence with a vaguer one.
            #
            # The sentence below the ordering is the whole point of the branch.
            # Describing this query at document scope tells a caller that no
            # document carries their terms, when one may carry every one of
            # them across its passages -- and that is exactly why the result is
            # empty.
            #
            # An exclusion gets its own sentence because it does two things and
            # a sentence naming one of them is false about the other. It
            # narrows the unit, which is what the scope claim covers; it also
            # *removes* units that carry an excluded term, and a passage
            # carrying every required term beside one of those satisfies the
            # conjunction and is dropped anyway. Saying "no passage carries all
            # of them" is false for exactly that corpus, so the condition is
            # stated whole rather than split. The remedy names dropping the
            # exclusion without claiming the exclusion is what set the scope:
            # the port lets a binding narrow for a reason of its own, and this
            # sentence is read wherever it did.
            if parse.excluded:
                excluded = ", ".join(repr(t) for t in parse.excluded)
                return [
                    f"This query was evaluated within a single passage: it parsed to "
                    f"{len(parse.terms)} terms ({rendered}) that one passage must carry "
                    f"together while carrying none of the terms it excludes ({excluded}). "
                    f"No passage does{scope} -- a document holding the terms in separate "
                    "passages does not match, and neither does a passage carrying them all "
                    "beside an excluded term. Try dropping the exclusion, using fewer "
                    'terms, or mode="semantic".'
                ]
            return [
                f"This query was evaluated within a single passage: it parsed to "
                f"{len(parse.terms)} terms ({rendered}) and matches only a passage carrying "
                f"all of them together. No passage does{scope} -- a document holding them "
                'in separate passages does not match. Try fewer terms, or use mode="semantic".'
            ]
        # No remedy here may make the query stricter. The match is already
        # over the whole document, so quoting a phrase -- which adds an
        # adjacency requirement inside a single chunk -- can only narrow a
        # result that is already empty.
        return [
            f"Keyword mode is conjunctive: this query parsed to {len(parse.terms)} terms "
            f"({rendered}) and matches only a document carrying all of them, though "
            f"not necessarily together in one passage. No document{scope} does, so "
            "the empty result may reflect the query rather than the vault's "
            'contents. Try fewer or more distinctive terms, or use mode="semantic".'
        ]

    def _apply_warnings(self, response: DiscoverResponse, request: DiscoverRequest) -> None:
        """Attach the request-scoped advisories, accumulating onto any already present.

        Search-scoped advisories are attached by the mode handler that ran the
        search, which is the only place that knows what it did; ``_merge_hints``
        accumulates the ``warnings`` key so the two do not displace each other.
        """
        warnings = self._vocabulary_warnings(request)
        if warnings:
            self._merge_hints(response, {"warnings": warnings})

    async def _resolve_principal_names(
        self, request: DiscoverRequest
    ) -> tuple[DiscoverRequest, dict[str, object] | None, dict[str, str | None] | None]:
        """Resolve display names on the principal filter fields to keys (CAS-ADR-056).

        A ``created_by`` or ``last_modified_by`` value matches its key
        exactly, and also every key whose latest display name in the vault
        equals it ignoring case. The name only selects keys: the filter
        executes on keys, and a name is never stored or matched as one.

        Returns the request with its resolved filter, the hints reporting the
        resolution, and the vault's latest names when they were read. A value
        that matched no name leaves the request as it was, and reports
        nothing unless it is not a key either, in which case the nearest
        display names are named so an empty result is not read as a fact
        about the vault.
        """
        f = request.filters
        if f is None or f.provenance is None:
            return request, None, None
        asked = {
            field: value
            for field, value in f.provenance.constraints().items()
            if field in PRINCIPAL_FIELDS and value is not None
        }
        if not asked:
            return request, None, None

        names = await self._graph.latest_principal_names()
        resolved: dict[str, tuple[str, ...]] = {}
        report: dict[str, dict[str, object]] = {}
        warnings: list[str] = []
        for field, value in asked.items():
            folded = value.casefold()
            by_name = sorted(
                key for key, name in names.items() if name is not None and name.casefold() == folded
            )
            if by_name:
                keys = sorted({*by_name, *([value] if value in names else [])})
                resolved[field] = tuple(keys)
                entry: dict[str, object] = {"value": value, "keys": keys}
                if len(keys) > 1:
                    entry["ambiguous"] = True
                    if value in names:
                        # Already a key: no narrower filter exists to advise.
                        warnings.append(
                            f"Filter provenance.{field}={value!r} is a principal key, and is "
                            f"also the latest display name of {', '.join(by_name)}, so the "
                            "key's own writes are joined by theirs."
                        )
                    else:
                        warnings.append(
                            f"Filter provenance.{field}={value!r} is the latest display name "
                            f"of {len(keys)} principals ({', '.join(keys)}), so it matches "
                            "the writes of all of them. Filter by one key to narrow it."
                        )
                report[field] = entry
            elif value not in names:
                nearest = _nearest_names(value, names)
                report[field] = {"value": value, "keys": [], "nearest_names": nearest}
                closest = (
                    f"The nearest display names are {nearest!r}."
                    if nearest
                    else "This vault records no display names."
                )
                warnings.append(
                    f"Filter provenance.{field}={value!r} is neither a principal key nor "
                    "the latest display name of one in this vault, so it matches nothing. "
                    + closest
                )

        if resolved:
            provenance = f.provenance.resolved(resolved)
            request = request.model_copy(
                update={"filters": f.model_copy(update={"provenance": provenance})}
            )
        if not report:
            return request, None, names
        hints: dict[str, object] = {"provenance_resolution": report}
        if warnings:
            hints["warnings"] = warnings
        return request, hints, names

    @observe_operation("retrieval")
    async def discover(self, request: DiscoverRequest) -> DiscoverResponse:
        """Dispatch to the appropriate retrieval mode handler.

        Every graph-store query this service issues is reachable only from
        here, so this is where a backend query refusal is translated into
        the public envelope. The driver's message names the failing
        statement and is logged rather than returned; see
        ``StorageQueryFailedError``.
        """
        try:
            response = await self._dispatch(request)
        except StorageQueryError as exc:
            logger.error(
                "storage query %s failed during %s retrieval: %s",
                exc.operation,
                request.mode.value,
                exc.driver_message,
            )
            raise StorageQueryFailedError(exc.operation) from exc
        deprecated = warnings_for("search", request)
        if deprecated:
            self._merge_hints(response, {"warnings": deprecated})
        hints = response.hints if response.hints is None else {**response.hints}
        response.hints = _with_light_row_warnings(hints, response.results)
        return response

    async def _dispatch(self, request: DiscoverRequest) -> DiscoverResponse:
        """Route a request to its mode handler and apply shared post-processing."""
        request_id = uuid.uuid4().hex[:12]
        with self._query_timer.request(request.mode.value, request_id) as phases:
            # Edge enumeration bypasses the document-target post-
            # processing pipeline. The DiscoverRequest validator already
            # enforces target=edges <=> mode=catalog and rejects all
            # document-only knobs, so we can route directly.
            if request.target == RetrievalTarget.EDGES:
                response = await self._catalog_edges(request, phases)
                self._apply_warnings(response, request)
                _apply_catalog_budget_hint(response)
                return response

            # Facet aggregation likewise bypasses the document-target
            # post-processing pipeline. Its own budget hint rather than
            # the catalog one: the row count is bounded by construction
            # -- vocabulary fields by vocabulary size, tags by the
            # per-field value cap -- but that bound is denominated in
            # values, not bytes, and the catalog hint's recommended_limit
            # would name a parameter this target rejects.
            with phases.phase("resolve_principal_names"):
                request, resolution, names = await self._resolve_principal_names(request)

            if request.target == RetrievalTarget.FACETS:
                response = await self._catalog_facets(request, phases, principal_names=names)
                if resolution:
                    self._merge_hints(response, resolution)
                self._apply_warnings(response, request)
                self._stamp(response)
                _apply_facets_budget_hint(response)
                return response

            if request.mode == RetrievalMode.SEMANTIC:
                response = await self._semantic(request, phases)
            elif request.mode == RetrievalMode.KEYWORD:
                response = await self._keyword(request, phases)
            elif request.mode == RetrievalMode.DETERMINISTIC:
                response = await self._deterministic(request, phases)
            elif request.mode == RetrievalMode.CATALOG:
                response = await self._catalog(request, phases)

            # Relevance threshold: drop scored results below min_relevance.
            # Unscored results (catalog, deterministic) are always kept, so
            # catalog's total stays the filtered count rather than the page.
            with phases.phase("post_filter_min_relevance"):
                if request.min_relevance is not None:
                    response.results = [
                        h
                        for h in response.results
                        if h.relevance_score is None or h.relevance_score >= request.min_relevance
                    ]
                    if request.mode != RetrievalMode.CATALOG:
                        response.total_available = len(response.results)

                if not request.include_abstracts:
                    for hit in response.results:
                        # DocumentSummaryLight has no
                        # semantic_abstract field by design; skip the
                        # null-out so the assignment doesn't raise.
                        if isinstance(hit.document, DocumentSummary):
                            hit.document.semantic_abstract = None

            if request.mode in (RetrievalMode.SEMANTIC, RetrievalMode.KEYWORD):
                limited = any(
                    coverage_limits_discovery(
                        hit.document.processing_coverage,
                        semantic=request.mode == RetrievalMode.SEMANTIC,
                    )
                    for hit in response.results
                )
                if limited:
                    self._merge_hints(
                        response,
                        {
                            "coverage_advisory": "Returned documents have unknown or limited "
                            "discovery "
                            "coverage; unmatched source content may exist."
                        },
                    )
                elif not response.results:
                    self._merge_hints(
                        response,
                        {
                            "coverage_advisory": "No matches were returned. Full-source discovery "
                            "coverage "
                            "for this query scope is not established; this is not evidence "
                            "of source "
                            "absence."
                        },
                    )

            # Applied here rather than in _build_hints: that helper runs
            # only in semantic and keyword mode and only when the result
            # set is empty, whereas a filter value the vault does not
            # recognize is worth reporting in every mode.
            if resolution:
                self._merge_hints(response, resolution)
            self._apply_warnings(response, request)
            self._stamp(response)

            # Fit a response that would bust the Claude Code MCP inline
            # ceiling, or hint at how the caller can. Applied here
            # (post-projection) so the byte measurement reflects what the
            # wire actually carries -- which is why it runs last, after
            # every other hint is attached, and why neither the degrade nor
            # the excerpt can be decided back in the mode handler.
            # Deterministic mode is an explicit single-section fetch and is
            # left alone.
            if request.mode in (
                RetrievalMode.CATALOG,
                RetrievalMode.SEMANTIC,
                RetrievalMode.KEYWORD,
            ):
                # The deprecation warnings the rows owe are part of what the
                # response delivers, so they are attached before the
                # measurement. A scored fit cuts passages but keeps every row,
                # so what the rows owe does not change with the fit.
                hints = None if response.hints is None else {**response.hints}
                response.hints = _with_light_row_warnings(hints, response.results)
            if request.mode == RetrievalMode.CATALOG:
                _apply_catalog_budget_policy(response, request)
            elif request.mode in (RetrievalMode.SEMANTIC, RetrievalMode.KEYWORD):
                _apply_scored_budget_policy(response, request)

            return response

    def _stamp(self, response: DiscoverResponse) -> None:
        """Name the vault configuration this answer was computed under (CAS-ADR-055).

        Applied before any budget measurement, so a response fitted to the
        inline budget is measured with the stamp it will be delivered with.
        """
        response.read_meta = response.read_meta.stamped(self._config.fingerprint())

    def _validate_tier3_filter_keys(
        self,
        tier3_metadata: dict,
        doc_type: str | None,
    ) -> None:
        """Reject tier3 filter keys that are not declared by the resolved
        doc_type's metadata_schema.

        Runs only when ``doc_type`` is supplied AND that doc_type has a
        metadata_schema declared. When the caller filters by tier3
        without a doc_type, this check is skipped -- the storage-layer
        format-regex check at ``_TIER3_KEY_FORMAT`` is the only fence.
        """
        if not doc_type:
            return
        validator = self._config.tier3_validator(doc_type)
        if validator is None:
            return
        declared = set(validator.schema.get("properties", {}).keys())
        for key in tier3_metadata:
            if key not in declared:
                raise Tier3SchemaViolationError(
                    doc_type=doc_type,
                    path=f"$.{key}",
                    message=(
                        f"tier3 filter key '{key}' is not declared in the "
                        f"metadata_schema for doc_type '{doc_type}'. "
                        f"Declared keys: {sorted(declared)!r}"
                    ),
                )

    # ------------------------------------------------------------------
    # Catalog mode (BH-072 through BH-079)
    # ------------------------------------------------------------------

    async def _catalog(
        self,
        request: DiscoverRequest,
        phases: PhaseCollector | _NullPhaseCollector,
    ) -> DiscoverResponse:
        """Filter-only document enumeration via SQL. No vector search.

        Queries the graph store directly with filter predicates. Returns
        document-level metadata only (no chunk content or relevance scores).
        Supports pagination via limit + offset.

        ``RetrievalFilters.tier3_metadata`` is pushed into SQL, with the
        predicate chosen per value so that every JSON type a
        ``metadata_schema`` can declare is filterable. A string compares
        through the ``tier3_metadata->>'<key>' = %s`` text accessor, which
        is what the expression indexes on the high-frequency canonical
        keys (``ticket_id``, ``failure_id``, ``tool_name``) are built on.
        Any other value compares as jsonb through the ``->`` accessor,
        since the text accessor cannot be compared against a natively
        typed parameter and rendering the value to text would not survive
        numeric formatting. ``None`` matches a stored null or an absent
        key. A ``date-time`` literal on a field declared one compares by
        instant.

        When the request also names a ``doc_type`` that declares a
        ``metadata_schema``, tier3 keys are validated against that
        schema's declared properties before the query runs -- a typo'd
        key raises ``Tier3SchemaViolationError`` instead of silently
        matching zero rows.
        """
        sql_filters = self._build_catalog_sql_filters(request)
        sort_format = None
        if isinstance(request.sort_by, str) and request.sort_by.startswith(TIER3_FIELD_PREFIX):
            sort_format = resolve_tier3_sort(
                self._config,
                request.sort_by,
                request.filters.doc_type if request.filters else None,
            )

        with phases.phase("query_documents"):
            # Catalog is filter-only enumeration; failed-pipeline
            # documents are visible unless the caller explicitly filters
            # them out via ``pipeline_status``.
            docs, total_count = await self._graph.query_documents(
                filters=sql_filters or None,
                limit=request.limit,
                offset=request.offset,
                sort_by=request.sort_by,
                sort_order=request.sort_order,
                sort_format=sort_format,
                default_exclude_failed=False,
            )

        hits = [
            DiscoverHit.from_summary(
                self._project_doc_summary(doc, request.response_mode),
                chunk_content=None,
                heading_path=None,
                relevance_score=None,
            )
            for doc in docs
        ]

        return DiscoverResponse(
            mode=RetrievalMode.CATALOG,
            results=hits,
            total_available=total_count,
        )

    def _build_catalog_sql_filters(self, request: DiscoverRequest) -> dict[str, object] | None:
        """Translate ``RetrievalFilters`` into the graph-store filter dict.

        Shared by document catalog enumeration and facet aggregation so both
        resolve identical filter semantics. The translation itself is
        ``_graph_filters``; what this adds is the tier3 filter-key validation
        against the resolved doc_type's metadata_schema, which these two
        surfaces owe their callers and which the retrieval paths perform at
        their own entry points instead. Returns None when no filter is active.
        """
        if request.filters and request.filters.tier3_metadata:
            self._validate_tier3_filter_keys(
                request.filters.tier3_metadata, request.filters.doc_type
            )
        return self._graph_filters(request.filters)

    async def _catalog_facets(
        self,
        request: DiscoverRequest,
        phases: PhaseCollector | _NullPhaseCollector,
        *,
        principal_names: dict[str, str | None] | None = None,
    ) -> DiscoverResponse:
        """Vocabulary aggregation via GROUP BY on the graph store.

        Builds the same filter dict as document catalog enumeration,
        calls ``GraphStore.query_document_facets``, and wraps each
        requested facet field's counts in a ``FacetHit`` row --
        ``facet_fields`` selects a subset (all fields when unset), in
        the fixed field order regardless of the order requested. Each
        row's values are capped to ``facet_value_limit`` entries
        (``DEFAULT_FACET_VALUE_LIMIT`` when unset) and carry the true
        distinct total, so the number of values returned is bounded
        regardless of vault size or tagging density. That bound is
        denominated in values rather than bytes; the byte-denominated
        companion is ``_apply_facets_budget_hint``, applied by the
        dispatcher. ``total_available`` is the count of documents
        matching the filters (the facet denominator).

        A principal row labels each key it returns with the key's latest
        display name in the whole vault, not the slice, so a key reads the
        same whatever filter produced it. ``principal_names`` reuses the
        names the dispatcher already read to resolve a filter.
        """
        sql_filters = self._build_catalog_sql_filters(request)
        requested = (
            DOCUMENT_FACET_FIELDS
            if request.facet_fields is None
            else tuple(f for f in ALL_FACET_FIELDS if f in set(request.facet_fields))
        )
        tier3_specs = resolve_tier3_facets(
            self._config,
            [
                f
                for f in request.facet_fields or ()
                if not isinstance(f, FacetField) and f.startswith(TIER3_FIELD_PREFIX)
            ],
            request.filters.doc_type if request.filters else None,
        )
        value_limit = request.facet_value_limit or DEFAULT_FACET_VALUE_LIMIT

        with phases.phase("query_document_facets"):
            facets, total_count = await self._graph.query_document_facets(
                sql_filters,
                fields=requested,
                value_limit=value_limit,
                tier3_fields=tier3_specs,
            )

        if principal_names is None and any(f in PRINCIPAL_FIELDS for f in requested):
            principal_names = await self._graph.latest_principal_names()

        hits = []
        for f in requested:
            counts = facets.get(f, FacetFieldCounts({}, 0))
            labels = (
                {key: principal_names.get(key) or key for key in counts.values}
                if f in PRINCIPAL_FIELDS and principal_names is not None
                else None
            )
            hits.append(
                FacetHit(
                    field=f,
                    values=counts.values,
                    total_distinct=counts.total_distinct,
                    labels=labels,
                )
            )
        for spec in tier3_specs:
            counts = facets.get(spec.name, FacetFieldCounts({}, 0, 0))
            hits.append(
                FacetHit(
                    field=spec.name,
                    values=counts.values,
                    total_distinct=counts.total_distinct,
                    absent_count=counts.absent_count,
                )
            )

        return DiscoverResponse(
            mode=RetrievalMode.CATALOG,
            target=RetrievalTarget.FACETS,
            results=hits,
            total_available=total_count,
        )

    @staticmethod
    def _project_doc_summary(
        doc: Document, response_mode: ResponseMode | None
    ) -> DocumentSummary | DocumentSummaryLight:
        """Project a Document to DocumentSummary or DocumentSummaryLight.

        ``response_mode="light"`` returns the stripped variant carrying
        only id, title, lifecycle_status, version_token, doc_type,
        tier3_metadata and processing_coverage; every other value
        (including unset) returns the full DocumentSummary. The
        default-threshold rule that applies to edges (>5 results ->
        light) is intentionally NOT applied here:
        document-target callers retain full-equivalent defaults unless
        they explicitly pass ``response_mode="light"``.
        """
        if response_mode == ResponseMode.LIGHT:
            return DocumentSummaryLight.from_document(doc)
        return DocumentSummary.from_document(doc)

    # ------------------------------------------------------------------
    # Edge enumeration
    # ------------------------------------------------------------------

    async def _catalog_edges(
        self,
        request: DiscoverRequest,
        phases: PhaseCollector | _NullPhaseCollector,
    ) -> DiscoverResponse:
        """Edge enumeration via SQL filter on the edges table.

        Builds an edge-only filter dict from
        ``RetrievalFilters.{source_id, target_id, edge_type}``, calls
        ``GraphStore.query_edges``, hydrates the rows into ``EdgeHit``
        models, and applies the light/full payload selector.

        ``response_mode`` resolution: explicit value wins; if unset, falls
        back to the default-threshold rule (>5 results -> light, else
        full). Light strips every field except the identity columns
        (``edge_id``, ``source_id``, ``target_id``, ``edge_type``); full
        carries the complete envelope including anchor versions,
        rationale, native ``retracted_edge_id``, and the computed
        ``retracted_at`` / ``retracted_by_edge_id`` retraction state.
        """
        edge_filters: dict[str, object] = {}
        effective_config = self._config
        if request.filters is not None:
            if request.filters.source_id:
                edge_filters["source_id"] = request.filters.source_id
            if request.filters.target_id:
                edge_filters["target_id"] = request.filters.target_id
            name = request.filters.edge_type
            if name is not None:
                definitions = await self._graph.list_edge_type_definitions()
                if all(definition.edge_type != name for definition in definitions):
                    raise UndeclaredEdgeTypeError(name)
                edge_filters["edge_type"] = name
                effective_config = self._config.model_copy(
                    update={"edge_type_registry": AuxiliaryRegistry.from_definitions(definitions)}
                )

        with phases.phase("query_edges"):
            rows, total_count = await self._graph.query_edges(
                filters=edge_filters or None,
                limit=request.limit,
                offset=request.offset,
            )

        effective_mode = request.response_mode
        if effective_mode is None:
            effective_mode = (
                ResponseMode.LIGHT if total_count > LIGHT_DEFAULT_THRESHOLD else ResponseMode.FULL
            )

        hits: list[EdgeHit] = [self._hydrate_edge_hit(row, effective_mode) for row in rows]

        response = DiscoverResponse(
            mode=RetrievalMode.CATALOG,
            target=RetrievalTarget.EDGES,
            results=hits,
            total_available=total_count,
        )
        response.read_meta = response.read_meta.stamped(effective_config.fingerprint())
        return response

    @staticmethod
    def _hydrate_edge_hit(row: EdgeQueryRow, mode: ResponseMode) -> EdgeHit:
        """Project an EdgeQueryRow into an EdgeHit honoring the response mode.

        Light mode strips every field except the identity columns so the
        wire payload stays compact for bulk enumeration. Full mode
        carries every field defined on EdgeHit.
        """
        edge = row.edge
        if mode == ResponseMode.LIGHT:
            return EdgeHit(
                edge_id=edge.id,
                source_id=edge.source_id,
                target_id=edge.target_id,
                edge_type=edge.edge_type,
            )
        return EdgeHit(
            edge_id=edge.id,
            source_id=edge.source_id,
            target_id=edge.target_id,
            edge_type=edge.edge_type,
            source_valid_from_version=edge.source_valid_from_version,
            target_valid_from_version=edge.target_valid_from_version,
            rationale=edge.rationale,
            rationale_kind=(edge.rationale_kind.value if edge.rationale_kind is not None else None),
            retracted_edge_id=edge.retracted_edge_id,
            retracted_at=row.retracted_at,
            retracted_by_edge_id=row.retracted_by_edge_id,
            created_by=edge.created_by,
            created_by_name=edge.created_by_name,
            created_client=edge.created_client,
            created_agent=edge.created_agent,
            created_at=edge.created_at,
        )

    # ------------------------------------------------------------------
    # Keyword retrieval (BH-059, BH-060, BH-061)
    # ------------------------------------------------------------------

    async def _keyword(
        self,
        request: DiscoverRequest,
        phases: PhaseCollector | _NullPhaseCollector,
    ) -> DiscoverResponse:
        """BM25-only search. No embedding required.

        A query of "*" returns all documents (useful for filter-only
        drill-downs from the dashboard).
        """
        if not request.query:
            raise MissingFieldError("query", "query is required for keyword mode")

        raw_count = 0
        searched = False
        if request.query.strip() == "*":
            with phases.phase("list_filtered"):
                hits = await self._list_filtered(request)
        else:
            fetch_limit = self._fetch_limit(request)
            with phases.phase("filter_resolution"):
                content_filters, has_doc_constraints = await self._content_filters(request)
            # Short-circuit when document-level filters resolved to zero
            # matching docs — skip the search entirely. Surface hints so
            # the caller sees the active filters that culled the result.
            if has_doc_constraints and not (content_filters and content_filters.get("document_id")):
                return DiscoverResponse(
                    mode=RetrievalMode.KEYWORD,
                    results=[],
                    total_available=0,
                    hints=self._build_hints(0, request),
                )
            with phases.phase("bm25_search"):
                results = await self._content.search_bm25(
                    request.query,
                    fetch_limit,
                    filters=content_filters,
                    displacement=self._config.lifecycle.displacement(),
                )
            raw_count = len(results)
            searched = True
            with phases.phase("results_to_hits"):
                hits = await self._results_to_hits(results, request)
            with phases.phase("metadata_boost"):
                hits = await self._boost_metadata_matches(hits, request)
            with phases.phase("abstract_boost"):
                hits = await self._boost_abstract_matches(hits, request)
            with phases.phase("salience_rerank"):
                hits = await self._rerank_salience(hits)

        final = hits[: request.limit]
        response = DiscoverResponse(
            mode=RetrievalMode.KEYWORD,
            results=final,
            total_available=len(hits),
            hints=self._build_hints(raw_count, request) if not final else None,
        )
        # Attached here rather than in the dispatcher: only this scope knows
        # whether a term search ran, what it returned before post-filtering,
        # and whether anything reached the response -- three facts that gate
        # the advisory.
        #
        # The third is what keeps the advisory from contradicting the results
        # beside it. Every sentence it can attach explains an empty result, and
        # the metadata boost admits documents the term search never counted --
        # it matches a title or a tag by substring in the graph store, where
        # the search matched by lexeme in the content store, and the two
        # disagree wherever a substring cuts a word. Without this the caller is
        # handed those documents together with an assertion that there are
        # none. Keyed on what the response carries rather than on the boost
        # having run, so a boosted document that scope or pipeline filtering
        # then dropped leaves an empty response still explained.
        if searched and not final:
            with phases.phase("keyword_search_warnings"):
                warnings = await self._keyword_search_warnings(request, raw_count)
            if warnings:
                self._merge_hints(response, {"warnings": warnings})
        return response

    async def _list_filtered(self, request: DiscoverRequest) -> list[DiscoverHit]:
        """Return all documents matching scope and filter criteria.

        Used for dashboard drill-downs where no content search is needed.

        Filters that map to SQL column predicates (doc_type, project,
        lifecycle_status, pipeline_status, tags, document_ids,
        tier3_metadata) are pushed into ``query_documents()``.
        ``scope=AUTHORITATIVE`` stays a Python post-pass, though a predicate
        for it exists: this query takes no meaningful limit, so nothing is cut
        before the pass runs and pushing it down would buy a second place to
        be wrong rather than a different answer. The other scope values
        (SPECIFIC, FILTERED, ALL) reduce to filter or short-circuit conditions
        that the SQL predicates already cover.
        """
        filters = request.filters

        # Scope-based short-circuits before any SQL is issued.
        if request.scope == RetrievalScope.SPECIFIC:
            if not filters or not filters.document_ids:
                return []
        elif request.scope == RetrievalScope.FILTERED:
            if not filters:
                return []

        if filters and filters.tier3_metadata:
            self._validate_tier3_filter_keys(filters.tier3_metadata, filters.doc_type)

        docs, _ = await self._graph.query_documents(
            filters=self._graph_filters(filters),
            limit=10_000_000,
            offset=0,
        )

        hits: list[DiscoverHit] = []
        for doc in docs:
            # The Python failed-pipeline skip is redundant when
            # pipeline_status is unset (query_documents excludes failed
            # by default) and kept as defense-in-depth so a future change
            # to the SQL default cannot silently leak failed rows into
            # the response. The explicit-filter carve-out mirrors
            # the storage-layer pattern: when the caller passes an
            # explicit pipeline_status filter (e.g., asking for failed
            # docs), the gate steps aside and honors the override.
            if (
                doc.pipeline_status == PipelineStatus.FAILED
                and doc.processing_coverage.projection.scope not in ("limited", "complete")
            ) and (request.filters is None or request.filters.pipeline_status is None):
                continue
            # AUTHORITATIVE is applied here rather than pushed down, for the
            # reason the docstring gives: the query above is unbounded, so this
            # pass sees every matching document and cannot starve. Other scope
            # rules are already satisfied by the SQL filters and the
            # short-circuits above.
            if request.scope == RetrievalScope.AUTHORITATIVE and not doc.authority_scope:
                continue

            summary = DocumentSummary.from_document(doc)
            hits.append(
                DiscoverHit.from_summary(
                    summary,
                    chunk_content=None,
                    heading_path=None,
                    relevance_score=None,
                )
            )

        return hits

    # ------------------------------------------------------------------
    # Semantic retrieval (BH-020, BH-027, BH-028)
    # ------------------------------------------------------------------

    async def _semantic(
        self,
        request: DiscoverRequest,
        phases: PhaseCollector | _NullPhaseCollector,
    ) -> DiscoverResponse:
        if not request.query:
            raise MissingFieldError("query", "query is required for semantic mode")

        # Over-fetch when filters are active so post-filter results
        # aren't depleted by non-matching documents.
        fetch_limit = self._ranking.pool or self._fetch_limit(request)

        with phases.phase("embed"):
            try:
                embeddings = await self._embedding.embed([request.query])
            except TokenizerInputTooLargeError as exc:
                raise SemanticQueryTooLongError(exc.max_characters, exc.actual_characters) from exc
            query_embedding = embeddings[0]

        with phases.phase("filter_resolution"):
            content_filters, has_doc_constraints = await self._content_filters(request)
        # Short-circuit when document-level filters resolved to zero
        # matching docs — skip the search entirely. Surface hints so the
        # caller sees the active filters that culled the result.
        if has_doc_constraints and not (content_filters and content_filters.get("document_id")):
            return DiscoverResponse(
                mode=RetrievalMode.SEMANTIC,
                results=[],
                total_available=0,
                hints=self._build_hints(0, request),
            )

        if request.use_hybrid:
            with phases.phase("hybrid_rrf"):
                results = await self._hybrid_rrf(
                    query_embedding,
                    request.query,
                    fetch_limit,
                    filters=content_filters,
                )
        else:
            with phases.phase("vector_search"):
                results = await self._content.search_semantic(
                    query_embedding,
                    fetch_limit,
                    filters=content_filters,
                    displacement=self._config.lifecycle.displacement(),
                )

        # Filter results: exclude failed-pipeline documents (BH-020)
        raw_count = len(results)
        with phases.phase("results_to_hits"):
            hits = await self._results_to_hits(results, request)
        with phases.phase("metadata_boost"):
            hits = await self._boost_metadata_matches(hits, request)
        with phases.phase("abstract_boost"):
            hits = await self._boost_abstract_matches(hits, request)
        with phases.phase("salience_rerank"):
            hits = await self._rerank_salience(hits)

        final = hits[: request.limit]
        return DiscoverResponse(
            mode=RetrievalMode.SEMANTIC,
            results=final,
            total_available=len(hits),
            hints=self._build_hints(raw_count, request) if not final else None,
        )

    async def _hybrid_rrf(
        self,
        query_embedding: list[float],
        query_text: str,
        limit: int,
        filters: dict[str, str | list[str]] | None = None,
    ) -> list[SearchResult]:
        """Reciprocal Rank Fusion of vector and BM25 results (BH-027).

        RRF score = sum(1 / (k + rank)) across result lists. The fusion math
        lives in ``sage.utils.rrf.rrf_fuse`` so the keyword-backend fidelity
        harness can fuse alternative keyword arms through the identical formula.
        Each arm and the fusion cut displaced documents last, so neither drops a
        document the final ordering would have kept (CAS-ADR-062).
        """
        # Fetch more candidates than needed so RRF can re-rank
        fetch_limit = self._ranking.arm_depth or limit * 3
        displacement = self._config.lifecycle.displacement()

        async with self._content.processing_snapshot():
            vector_results = await self._content.search_semantic(
                query_embedding,
                fetch_limit,
                filters=filters,
                displacement=displacement,
            )
            bm25_results = await self._content.search_bm25(
                query_text,
                fetch_limit,
                filters=filters,
                displacement=displacement,
            )

        return rrf_fuse(
            vector_results,
            bm25_results,
            limit,
            k=self._ranking.fusion_constant,
            secondary_weight=self._ranking.keyword_weight,
        )

    async def _results_to_hits(
        self,
        results: list[SearchResult],
        request: DiscoverRequest,
    ) -> list[DiscoverHit]:
        """Convert SearchResults to DiscoverHits, applying pipeline and scope filters.

        Deduplicates by document ID, keeping only the highest-scoring chunk
        per document, so a document contributes one hit however many of its
        chunks the arm returned. That does not keep one document from crowding
        out another: this runs over the rows the search already chose, and a
        budget spent per row inside one document leaves every other document
        unfetched, where no dedup here can reach them. Whether the budget can
        be spent that way is the arm's own property, and each scored arm
        settles it at its own verb, ``search_bm25`` and ``search_semantic``.

        ``matched_chunk_count`` (a useful reranking signal) is the larger of
        the rows tallied here and the count the row itself carries. An arm that
        reports one row per chunk leaves the carried count at 1, so the tally
        is the answer. An arm that reports one row per document -- both scored
        arms, whose ``limit`` counts documents -- cannot be tallied, so it
        counts its own sections and the carried value is the answer. Taking
        the larger reads both without asking which is which.

        Only passages are tallied. A document-level row is not a passage
        (CAS-ADR-049 Decision 5), so it contributes nothing to the tally and a
        document reached through nothing else answers zero -- which is what the
        field's published description promises. Tallying it would floor every
        such document at one, including on the arm whose binding already
        reported zero correctly.
        """
        seen_docs: dict[str, DiscoverHit] = {}
        # The sections each document's passage rows belong to. A row from a
        # binding that does not report its section counts as a section of its
        # own, which is what a tally of rows gave before sections were numbered.
        sections: dict[str, set[object]] = {}
        carried_counts: dict[str, int] = {}
        carried_passages: dict[str, int | None] = {}
        surface_sourced: dict[str, bool] = {}
        doc_cache: dict[str, object | None] = {}
        include_content = request.response_mode != ResponseMode.LIGHT

        for ordinal, result in enumerate(results):
            section: object = (
                result.section_index if result.section_index is not None else ("row", ordinal)
            )
            # Count additional chunks for already-seen documents. A row can
            # arrive after the one that won the excerpt -- a document's surface
            # ranks above its own passages for a title-shaped query -- so the
            # passage test belongs on both branches, not only the first.
            if result.document_id in seen_docs:
                if result.matched_passage_count is not None:
                    carried_passages[result.document_id] = max(
                        carried_passages[result.document_id] or 0, result.matched_passage_count
                    )
                if not result.is_document_surface:
                    sections[result.document_id].add(section)
                    # The excerpt belongs to a passage. Where the surface
                    # outranked them the held hit has none, so the document's
                    # best-ranking passage supplies it -- leaving the score
                    # alone, which is the document's best across both surfaces.
                    if surface_sourced[result.document_id]:
                        held = seen_docs[result.document_id]
                        held.chunk_content = result.content if include_content else None
                        held.heading_path = result.heading_path or None
                        surface_sourced[result.document_id] = False
                continue

            # Cache document lookups
            if result.document_id not in doc_cache:
                doc_cache[result.document_id] = await self._graph.get_document(result.document_id)
            doc = doc_cache[result.document_id]
            if doc is None:
                continue
            if result.processing_coverage is not None:
                doc = doc.model_copy(
                    update={
                        "processing_coverage": result.processing_coverage,
                        "semantic_abstract": result.semantic_abstract,
                    }
                )

            # BH-020: failed pipeline = excluded from all retrieval, EXCEPT when
            # the caller passes an explicit pipeline_status filter. The
            # gate mirrors the storage-layer default_exclude_failed: skip the
            # post-filter when the request asks for failed docs (or any non-default
            # pipeline_status), otherwise apply it as a service-layer mirror.
            if (
                doc.pipeline_status == PipelineStatus.FAILED
                and doc.processing_coverage.projection.scope not in ("limited", "complete")
            ) and (request.filters is None or request.filters.pipeline_status is None):
                continue

            # Scope gating
            if not self._passes_scope(doc, request):
                continue

            summary = DocumentSummary.from_document(doc)

            # BH-084/085 + + Suppress chunk_content when
            # response_mode=light; heading_path preserved as cheap "why
            # this matched" context. When response_mode is unset, default
            # is full-equivalent (chunk content included).
            #
            # A document matched only through its document surface carries no
            # excerpt, so its heading path is empty rather than a sentinel
            # needing masking (CAS-ADR-049).
            visible_heading_path = result.heading_path or None
            hit = DiscoverHit.from_summary(
                summary,
                chunk_content=result.content if include_content else None,
                heading_path=visible_heading_path,
                relevance_score=result.score,
                matched_passage_count=result.matched_passage_count,
            )
            seen_docs[result.document_id] = hit
            sections[result.document_id] = set() if result.is_document_surface else {section}
            carried_counts[result.document_id] = result.matched_chunk_count
            carried_passages[result.document_id] = result.matched_passage_count
            surface_sourced[result.document_id] = result.is_document_surface

        # Stamp matched_chunk_count on each hit
        for doc_id, hit in seen_docs.items():
            hit.matched_chunk_count = max(len(sections[doc_id]), carried_counts[doc_id])
            hit.matched_passage_count = carried_passages[doc_id]

        return list(seen_docs.values())

    async def _boost_metadata_matches(
        self,
        hits: list[DiscoverHit],
        request: DiscoverRequest,
    ) -> list[DiscoverHit]:
        """Boost documents matching the query by authored metadata.

        Searches the title and the tags in the graph store. Documents found by
        metadata receive a synthetic score above the highest content-search
        score. Documents already in hits have their score promoted; documents
        not yet in hits are prepended as new entries. This ensures documents
        whose identity (name, codes, tags) matches the query surface at the
        top, regardless of their content-level relevance score.

        This is a path into a caller's result set, so it is bound by the same
        provenance rule the retrieval surfaces are: derived text ranks and
        orients and never admits (CAS-ADR-049 Decision 4). What the store
        admits here is authored, which is why a filename no longer reaches a
        document by this route.
        """
        if not self._ranking.title_boost or not request.query:
            return hits

        # The cap stays, and two properties of the store's search are what
        # make it safe to keep. This loop scores by *position* and prepends
        # what it does not already hold, so an uncapped search would push every
        # metadata match ahead of the content hits the caller actually searched
        # for and count them all into ``total_available``. What a cap needs in
        # exchange is that the documents it keeps are the same ones twice and
        # the best ones to keep -- the store orders by match quality, then by
        # the same salience this pipeline reranks on below, then by the primary
        # key -- and that they are drawn from the documents this caller can
        # use, which is why its filters are supplied to the search rather than
        # applied to what the search returns. Ranking the cut over the whole
        # corpus starves a caller constrained to a lifecycle the ordering sorts
        # last: the cut comes back holding none of the displaced documents that
        # caller asked for, and the gate below discards all of it.
        #
        # That gate stays as the mirror it is: what is supplied to the search
        # decides which documents are ranked, and what is applied below decides
        # nothing the search has not already decided.
        metadata_docs = await self._graph.search_metadata(
            request.query,
            limit=_BOOST_CUT_LIMIT,
            filters=self._boost_filters(request),
            demoted_lifecycle_statuses=self._config.lifecycle.displaced_states(),
        )
        if not metadata_docs:
            return hits

        # Determine boost score: above the highest existing score
        max_score = max((h.relevance_score or 0.0 for h in hits), default=0.0)
        boost_base = max_score + 0.1 if max_score > 0 else 1.0

        existing_hits = {h.document.id: h for h in hits}
        boosted: list[DiscoverHit] = []

        for i, doc in enumerate(metadata_docs):
            # Service-layer mirror of the storage-layer default-exclude:
            # drop failed docs from the metadata-boost path only when the caller
            # has not asked for them. Explicit pipeline_status filters bypass.
            if (
                doc.pipeline_status == PipelineStatus.FAILED
                and doc.processing_coverage.projection.scope not in ("limited", "complete")
            ) and (request.filters is None or request.filters.pipeline_status is None):
                continue
            if not self._passes_scope(doc, request):
                continue

            boost_score = boost_base - (i * 0.001)

            if doc.id in existing_hits:
                # Promote existing hit's score to boost level
                existing_hits[doc.id].relevance_score = boost_score
            else:
                summary = DocumentSummary.from_document(doc)
                boosted.append(
                    DiscoverHit.from_summary(
                        summary,
                        chunk_content=None,
                        heading_path=None,
                        relevance_score=boost_score,
                        matched_passage_count=0,
                    )
                )

        # Re-sort existing hits so promoted ones float to the top
        hits.sort(key=lambda h: h.relevance_score or 0.0, reverse=True)
        return boosted + hits

    # ------------------------------------------------------------------
    # Abstract prefilter boost (BH-105 through BH-111, CAS-ADR-011)
    # ------------------------------------------------------------------

    # Multiplicative boost for documents whose abstract matches the query.
    _ABSTRACT_MATCH_BOOST = 1.30

    async def _boost_abstract_matches(
        self,
        hits: list[DiscoverHit],
        request: DiscoverRequest,
    ) -> list[DiscoverHit]:
        """Boost documents whose semantic_abstract matches the query.

        Implements the two-pass retrieval pattern from CAS-ADR-011:
        abstract search identifies relevant documents, then their chunk-level
        scores receive a multiplicative boost. Documents without abstracts
        or whose abstracts don't match are unaffected (not excluded).

        Disabled when use_abstract_prefilter=False on the request.
        """
        if not self._ranking.abstract_boost or not request.use_abstract_prefilter:
            return hits
        if not request.query:
            return hits
        if not hits:
            return hits

        # Query the graph store for documents whose abstract matches. Only
        # membership is read below, so the store's ordering is invisible here
        # in every respect but the one that matters: on a corpus with more
        # matches than the cap, the order is what decides which of them the
        # cap keeps. The store ranks that cut by salience and breaks the
        # remaining ties on the primary key, so the same query boosts the same
        # documents twice, and the ones it keeps are the ones the rerank below
        # would have raised anyway.
        #
        # The request's filters go with it for the reason they do at the
        # sibling boost above, and the consequence here is quieter: what is
        # intersected below has already been filtered, so a cut drawn from the
        # whole corpus does not admit anything wrong -- it simply spends the
        # cap on documents that cannot intersect, and the boost silently does
        # nothing for the caller it was meant to serve.
        abstract_docs = await self._graph.search_abstracts(
            request.query,
            limit=_BOOST_CUT_LIMIT,
            filters=self._boost_filters(request),
            demoted_lifecycle_statuses=self._config.lifecycle.displaced_states(),
        )
        abstract_doc_ids = {doc.id for doc in abstract_docs}

        if not abstract_doc_ids:
            return hits

        # Apply multiplicative boost to matching documents
        for hit in hits:
            if hit.document.id in abstract_doc_ids and hit.relevance_score is not None:
                hit.relevance_score *= self._ABSTRACT_MATCH_BOOST

        # Re-sort by boosted score descending
        hits.sort(key=lambda h: h.relevance_score or 0.0, reverse=True)
        return hits

    # ------------------------------------------------------------------
    # Salience reranking (BH-069, BH-070)
    # ------------------------------------------------------------------

    # The recency boost decays exponentially with a half-life of 365 days.
    _RECENCY_HALF_LIFE_DAYS = 365.0

    async def _rerank_salience(
        self,
        hits: list[DiscoverHit],
    ) -> list[DiscoverHit]:
        """Apply lifecycle tier sort and recency boost.

        BH-069: Displaced documents rank below every other document.
        Sorting is by (lifecycle_tier, score) where a document whose state
        the vault declares displacing for its doc_type -- or, with no
        doc_type, for every doc_type alike -- is tier 1 and every
        other document is tier 0 (see
        ``LifecycleConfig.displaced_states``). This keeps the head of a
        supersedes chain above the versions it replaced on code-based
        lookups, while a completed document -- finished, not displaced --
        competes with active ones on score.

        BH-070: Within each tier, documents with recent dates receive an
        additional decaying multiplicative boost.

        Uses fields already present on DocumentSummary (document_date,
        source_modified_at, lifecycle_status) -- no extra graph queries.
        """
        if not hits:
            return hits

        now = datetime.now(timezone.utc)

        for hit in hits:
            if hit.relevance_score is None:
                continue

            score = hit.relevance_score

            # BH-070: Recency boost from summary fields
            ref_date = self._resolve_document_date(hit.document, now)
            if ref_date is not None:
                age_days = max((now - ref_date).total_seconds() / 86400.0, 0.0)
                decay = math.exp(-age_days * math.log(2) / self._RECENCY_HALF_LIFE_DAYS)
                score *= 1.0 + self._ranking.recency_boost * decay

            hit.relevance_score = score

        # BH-069: Sort by (lifecycle_tier, score desc). Displaced documents
        # (tier 1) rank below every other document (tier 0). The displaced
        # set is read once per scope for this call; a document with no
        # doc_type is held to the transitions every doc_type shares.
        displaced: dict[str, frozenset[str]] = {}

        def tier(hit: DiscoverHit) -> int:
            scope = document_scope(hit.document.doc_type)
            if scope not in displaced:
                displaced[scope] = self._config.lifecycle.displaced_states(scope)
            return 1 if hit.document.lifecycle_status in displaced[scope] else 0

        hits.sort(key=lambda h: (tier(h), -(h.relevance_score or 0.0)))
        return hits

    @staticmethod
    def _resolve_document_date(
        summary: DocumentSummary,
        now: datetime,
    ) -> datetime | None:
        """Pick the best available date for recency scoring.

        Priority: document_date > source_modified_at.
        Returns None if neither is available.

        ``document_date`` is a bare YYYY-MM-DD calendar-date string on
        DocumentSummary; parse it to a UTC-anchored datetime here, at
        the consumer, since the caller does date math
        (``(now - ref_date).total_seconds()``). Calendar-to-instant
        conversion belongs at the use site where the instant is needed,
        not at the projection boundary where it would re-promote a
        calendar date to a UTC instant and shift the wire-side calendar
        for non-UTC consumers.
        """
        if summary.document_date:
            return parse_document_date(summary.document_date)

        if summary.source_modified_at:
            return summary.source_modified_at

        return None

    def _passes_scope(self, doc: Document, request: DiscoverRequest) -> bool:
        """Check whether a document passes scope and filter criteria."""
        filters = request.filters

        # Scope gating
        if request.scope == RetrievalScope.AUTHORITATIVE:
            if not doc.authority_scope:
                return False
        elif request.scope == RetrievalScope.SPECIFIC:
            if filters and filters.document_ids:
                if doc.id not in filters.document_ids:
                    return False
            else:
                return False
        elif request.scope == RetrievalScope.FILTERED:
            if not filters:
                return False

        # Apply filters (for FILTERED and ALL scopes)
        if filters:
            if filters.doc_type and doc.doc_type != filters.doc_type:
                return False
            if filters.project and doc.project != filters.project:
                return False
            if filters.lifecycle_status and doc.lifecycle_status != filters.lifecycle_status:
                return False
            if (
                filters.exclude_terminal_lifecycle
                and doc.lifecycle_status in self._config.lifecycle.terminal_states()
            ):
                return False
            if filters.tags:
                if not set(filters.tags).issubset(set(doc.tags)):
                    return False
            if filters.pipeline_status:
                if doc.pipeline_status.value != filters.pipeline_status:
                    return False
            if filters.document_ids:
                if doc.id not in filters.document_ids:
                    return False
            if filters.source_type and doc.source_type != filters.source_type:
                return False

        return True

    # ------------------------------------------------------------------
    # Deterministic retrieval (BH-029, BH-030)
    # ------------------------------------------------------------------

    async def _deterministic(
        self,
        request: DiscoverRequest,
        phases: PhaseCollector | _NullPhaseCollector,
    ) -> DiscoverResponse:
        if not request.document_id:
            raise MissingFieldError("document_id", "document_id is required for deterministic mode")
        # The empty path is an address, not an omission: it names the text
        # under no heading.
        if request.heading_path is None:
            raise MissingFieldError(
                "heading_path", "heading_path is required for deterministic mode"
            )

        # Validate document exists
        with phases.phase("get_document"):
            doc = await self._graph.get_document(request.document_id)
        if doc is None:
            raise DocumentNotFoundError(
                request.document_id,
                await build_not_found_detail(self._graph, request.document_id),
            )

        # Pipeline gate (BH-021)
        if (
            doc.pipeline_status == PipelineStatus.FAILED
            and doc.processing_coverage.projection.scope not in ("limited", "complete")
        ):
            raise PipelineIncompleteError(request.document_id)

        # Prefix match on heading_path (BH-029)
        with phases.phase("get_chunks_by_heading_prefix"):
            coverage, served, abstract = await self._content.read_processing_artifacts(
                request.document_id
            )
            doc = doc.model_copy(
                update={"processing_coverage": coverage, "semantic_abstract": abstract}
            )
            chunks = [
                c
                for c in served
                if c.heading_path == request.heading_path
                or c.heading_path.startswith(request.heading_path + HEADING_PATH_SEPARATOR)
            ]

        # BH-030: no matching headings = 404, with available headings for guidance
        if not chunks:
            with phases.phase("get_heading_paths"):
                available = await self._content.get_heading_paths(request.document_id)
            raise HeadingNotFoundError(request.heading_path, request.document_id, available)

        summary = DocumentSummary.from_document(doc)

        # One hit per section: a section divided to fit the embedder is
        # returned as the one section it is, never as its fragments. Text
        # under no heading carries a null path, as it does on a scored hit.
        hits = [
            DiscoverHit.from_summary(
                summary,
                chunk_content=section_text(section),
                heading_path=section[0].heading_path or None,
                relevance_score=None,  # Deterministic mode: no relevance score
            )
            for section in group_sections(chunks)
        ]

        return DiscoverResponse(
            mode=RetrievalMode.DETERMINISTIC,
            results=hits,
            total_available=len(hits),
        )
