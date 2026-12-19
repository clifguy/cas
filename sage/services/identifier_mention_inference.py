"""Identifier-mention edge inference.

Scans a document's projected body text for vault-config-declared identifier
patterns and writes or stages edges of the configured types and tiers.
Invoked by ``IngestionService`` after Stage 2 (indexing) completes so all
ingest pathways -- bulk ingest and per-document ``ingest_document`` -- honor
the same vault behavior.

Two public entry points:

* ``plan_identifier_mention_edges`` -- resolves identifiers in body text to
  a list of ``PlannedIdentifierMention`` records. Side-effect free. Used
  by the backfill script's dry-run mode and by tests that want to inspect
  the planner output.
* ``infer_identifier_mentions_for_document`` -- runs the planner and
  uses the ordinary edge writer at tier 1. At tier 2 it stages a
  candidate only if no edge with the same source, target and type
  exists, including edges created by hand.
  This is what ``IngestionService._infer_identifier_mention_edges``
  invokes after Stage 2.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from sage.adapters.interfaces import GraphStore
from sage.config import (
    assigned_method,
    enabled_patterns,
    pattern_is_discriminating,
)
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType, RationaleKind
from sage.models.schemas import EdgeWarning, LinkRequest, StagingEdge
from sage.services.edge_inference_rules import (
    effective_rules,
    inference_write_warning,
)
from sage.services.graph_ops import GraphOpsService, endpoint_anchors

logger = logging.getLogger(__name__)

# Rationale prefix stamped on each auto-inferred edge's rationale text.
# The typed ``rationale_kind`` column (RationaleKind.REFERENCES_MENTION) is
# the authoritative provenance marker; the prefix is retained so legacy
# code paths that inspect rationale text continue to classify correctly.
IDENTIFIER_MENTION_RATIONALE_PREFIX = "[references_mention]"


@dataclass
class PlannedIdentifierMention:
    """One identifier resolved to one target document id."""

    source_doc_id: str
    target_doc_id: str
    identifier: str
    evidence: str
    edge_type: str
    tier: int


@dataclass
class IdentifierMentionResult:
    """Per-document outcome of one identifier_mention inference pass."""

    edges_created: int = 0
    edges_existing: int = 0
    unresolved: list[str] = field(default_factory=list)
    failures: int = 0
    edges_staged: int = 0
    warnings: list[EdgeWarning] = field(default_factory=list)


def plan_reference_reconcile(
    existing_edges: object,
    planned_target_ids: object,
) -> tuple[set[str], set[str]]:
    """Reconcile a source's existing ``references`` edges against a freshly
    planned target set.

    Pure decision helper for the repair sweep: the live inference path is
    create-only (re-running it leaves a stale wrong-target edge in place),
    so repairing a mis-targeted graph needs an explicit delete step. Given
    the source's current ``references`` edges and the set of targets the
    fixed config now resolves the source's body to, return
    ``(targets_to_delete, targets_to_create)`` where:

    * ``targets_to_delete`` -- targets carried by an *inferred*
      (``RationaleKind.REFERENCES_MENTION``) edge that the plan no longer
      includes. Hand-curated (``MANUAL``) edges are never deleted, honoring
      the CAS-ADR-019 provenance gate.
    * ``targets_to_create`` -- planned targets not already linked by *any*
      existing edge (manual or inferred), so a target already covered by a
      manual edge is not duplicated.

    ``existing_edges`` is any iterable of objects exposing ``target_id`` and
    ``rationale_kind``; ``planned_target_ids`` is any iterable of target ids.
    """
    planned = set(planned_target_ids)
    inferred_targets = {
        e.target_id for e in existing_edges if e.rationale_kind == RationaleKind.REFERENCES_MENTION
    }
    all_targets = {e.target_id for e in existing_edges}
    targets_to_delete = inferred_targets - planned
    targets_to_create = planned - all_targets
    return targets_to_delete, targets_to_create


def _format_tag(template: str, *, identifier: str) -> str:
    """Substitute identifier-derived placeholders in tag and tier3 templates.

    Supported placeholders:

    * ``{id}`` — the full identifier literal that the regex matched
      (e.g., ``CAS-ADR-042`` or ``F12``).
    * ``{adr_num}`` — the trailing numeric run of the identifier
      (e.g., ``042`` for ``CAS-ADR-042``). Empty when the identifier
      has no trailing digits. Equivalent to ``{id}`` when the identifier
      is purely numeric.

    Templates that lack these placeholders pass through unchanged.
    """
    expanded = template.replace("{id}", identifier)
    if "{adr_num}" in expanded:
        m = re.search(r"(\d+)\s*$", identifier)
        adr_num = m.group(1) if m else ""
        expanded = expanded.replace("{adr_num}", adr_num)
    return expanded


async def _resolve_identifier(
    *,
    identifier: str,
    pattern: dict,
    graph_store: GraphStore,
    resolution_states: frozenset[str],
) -> str | None:
    """Resolve an identifier literal to a vault document id.

    Single-pass catalog query against the graph store with tag, tier3,
    and (optional) doc_type filters. Tag and tier3-value templates may
    contain ``{id}`` or ``{adr_num}`` placeholders substituted from the
    matched identifier via :func:`_format_tag`.

    Among multiple matches, a lifecycle status in ``resolution_states``
    wins; among multiple such matches, the most recently updated wins.
    That set is the vault's own -- the states a supersession does not
    leave a document in -- rather than a literal, so a vault landing
    ingest outside the base lifecycle's choice still prefers its fresh
    documents over the versions they replaced, and a chain whose head is
    not the base lifecycle's ``active`` does not empty the preference and
    fall through to whichever version was stamped most recently.

    That tiebreak is safe only when the filter discriminates on the
    identifier (via ``target_tier3`` or a placeholder-bearing
    ``target_tags`` entry) so the matches are versions of one logical
    document. A *non-discriminating*
    pattern -- only ``target_doc_type`` and/or static ``target_tags`` --
    would match every document of the type and the tiebreak would return an
    arbitrary one (e.g., the most-recently-updated ADR for any ``CAS-ADR-NNN``
    mention). Such a pattern cannot resolve a specific identifier, so it is
    refused here rather than allowed to emit a confident-but-wrong edge.
    """
    if not pattern_is_discriminating(pattern):
        logger.warning(
            "identifier_mention: pattern %r is non-discriminating "
            "(no target_tier3 and no placeholder-bearing target_tags); "
            "refusing to resolve %r to avoid an arbitrary match",
            pattern.get("regex"),
            identifier,
        )
        return None
    target_tags = [_format_tag(t, identifier=identifier) for t in pattern.get("target_tags", [])]
    filters: dict[str, object] = {"tags": target_tags} if target_tags else {}
    if pattern.get("target_tier3"):
        filters["tier3_metadata"] = {
            key: (_format_tag(value, identifier=identifier) if isinstance(value, str) else value)
            for key, value in pattern["target_tier3"].items()
        }
    if pattern.get("target_doc_type"):
        filters["doc_type"] = pattern["target_doc_type"]
    # Identifier-resolution filters (tags, tier3, doc_type) are
    # populated by adapters at ingest time, BEFORE abstraction runs. A
    # pipeline_status=failed target still carries valid identifier-resolution
    # metadata; opting out of BH-020 here keeps the Python active-lifecycle
    # gate below (the correct boundary) as the sole pipeline_status discriminator.
    docs, _ = await graph_store.query_documents(
        filters=filters, limit=50, default_exclude_failed=False
    )
    if not docs:
        return None

    live = [d for d in docs if d.lifecycle_status in resolution_states]
    pool = live or docs
    pool.sort(key=lambda d: d.updated_at, reverse=True)
    return pool[0].id


type MentionCacheKey = tuple[str, str, tuple[str, ...], tuple[tuple[str, str], ...], str | None]


def effective_mention_patterns(
    edge_inference_config: object,
    registry: EdgeTypeRegistry,
    warnings: list[EdgeWarning],
    *,
    source: str = "",
) -> list[tuple[str, int, dict]]:
    """Select patterns using the same rules as identifier-mention planning."""
    return [
        (edge_type, tier, pattern)
        for edge_type, tier, rule in effective_rules(
            edge_inference_config, "identifier_mention", registry, warnings, source=source
        )
        for pattern in enabled_patterns(rule)
    ]


async def plan_identifier_mention_edges(
    *,
    source_doc_id: str,
    body_text: str,
    edge_inference_config: object,
    graph_store: GraphStore,
    registry: EdgeTypeRegistry,
    resolution_states: frozenset[str],
    resolution_cache: dict[MentionCacheKey, str | None] | None = None,
    warnings: list[EdgeWarning] | None = None,
) -> list[PlannedIdentifierMention]:
    """Resolve configured identifier mentions without writing edges."""
    diagnostics: list[EdgeWarning] = []
    patterns = effective_mention_patterns(
        edge_inference_config, registry, diagnostics, source=source_doc_id
    )
    for warning in diagnostics:
        logger.warning(
            "Skipped %s in %s (%s): %s",
            warning.edge_type,
            source_doc_id,
            warning.reason,
            warning.detail,
        )
    if warnings is not None:
        warnings.extend(diagnostics)
    return await _resolve_patterns(
        source_doc_id,
        body_text,
        patterns,
        graph_store,
        resolution_states,
        resolution_cache,
    )


async def plan_reference_repair_targets(
    *,
    source_doc_id: str,
    body_text: str,
    edge_inference_config: object,
    graph_store: GraphStore,
    resolution_states: frozenset[str],
    resolution_cache: dict[MentionCacheKey, str | None],
) -> list[PlannedIdentifierMention]:
    """Resolve legacy references for backfill's existing repair sweep only.

    The targets let the sweep compare current and previously inferred
    references. Only the effective inference plan authorizes fresh writes.
    """
    patterns = [
        (EdgeType.REFERENCES, 1, pattern)
        for assignment, rule in assigned_method(edge_inference_config, "identifier_mention")
        if assignment.get("edge_type") == EdgeType.REFERENCES
        for pattern in enabled_patterns(rule)
    ]
    return await _resolve_patterns(
        source_doc_id,
        body_text,
        patterns,
        graph_store,
        resolution_states,
        resolution_cache,
    )


async def _resolve_patterns(
    source_doc_id: str,
    body_text: str,
    patterns: list[tuple[str, int, dict]],
    graph_store: GraphStore,
    resolution_states: frozenset[str],
    resolution_cache: dict[MentionCacheKey, str | None] | None,
) -> list[PlannedIdentifierMention]:
    plans: list[PlannedIdentifierMention] = []
    if not patterns or not body_text:
        return plans
    cache = resolution_cache if resolution_cache is not None else {}
    seen_targets: set[tuple[str, str]] = set()

    for edge_type, tier, pattern in patterns:
        regex = pattern.get("regex")
        if not regex:
            continue
        try:
            compiled = re.compile(regex)
        except re.error:
            logger.exception("Invalid identifier_mention regex %r; skipping", regex)
            continue
        tags = tuple(pattern.get("target_tags") or ())
        metadata = tuple(sorted((pattern.get("target_tier3") or {}).items()))
        doc_type = pattern.get("target_doc_type")
        matches = {m.group(0) for m in compiled.finditer(body_text)}
        for identifier in matches:
            cache_key = (regex, identifier, tags, metadata, doc_type)
            if cache_key in cache:
                target_id = cache[cache_key]
            else:
                target_id = await _resolve_identifier(
                    identifier=identifier,
                    pattern=pattern,
                    graph_store=graph_store,
                    resolution_states=resolution_states,
                )
                cache[cache_key] = target_id
            if target_id is None:
                logger.info(
                    "identifier_mention: unresolved %r in %s",
                    identifier,
                    source_doc_id,
                )
                continue
            natural_key = (edge_type, target_id)
            if target_id == source_doc_id or natural_key in seen_targets:
                continue
            seen_targets.add(natural_key)
            evidence = f"{IDENTIFIER_MENTION_RATIONALE_PREFIX} {identifier!r} mentioned in body"
            plans.append(
                PlannedIdentifierMention(
                    source_doc_id=source_doc_id,
                    target_doc_id=target_id,
                    identifier=identifier,
                    evidence=evidence,
                    edge_type=edge_type,
                    tier=tier,
                )
            )
    return plans


async def write_identifier_mention(
    plan: PlannedIdentifierMention,
    graph_store: GraphStore,
    graph_ops_service: GraphOpsService,
) -> bool:
    """Write an edge, or at tier 2 stage a candidate unless its edge exists."""
    if plan.tier == 2:
        existing = await graph_store.find_edge_by_natural_key(
            plan.source_doc_id, plan.target_doc_id, plan.edge_type
        )
        if existing is not None:
            return False
        _, created = await graph_store.insert_staging_edge(
            StagingEdge(
                id=str(uuid4()),
                source_id=plan.source_doc_id,
                target_id=plan.target_doc_id,
                edge_type=plan.edge_type,
                inference_evidence=plan.evidence,
                confidence_tier=2,
                created_at=datetime.now(timezone.utc),
            ),
            on_conflict="noop",
        )
        return created
    policy = graph_ops_service._edge_type_registry.policy_for(plan.edge_type)
    source_anchor, target_anchor = endpoint_anchors(policy, plan.source_doc_id, plan.target_doc_id)
    _, created = await graph_ops_service._create_edge(
        LinkRequest(
            source_id=plan.source_doc_id,
            target_id=plan.target_doc_id,
            edge_type=plan.edge_type,
            source_valid_from_version=source_anchor,
            target_valid_from_version=target_anchor,
            rationale=plan.evidence,
            rationale_kind=RationaleKind.REFERENCES_MENTION,
        )
    )
    return created


async def infer_identifier_mentions_for_document(
    *,
    source_doc_id: str,
    body_text: str,
    edge_inference_config: object,
    graph_store: GraphStore,
    graph_ops_service: GraphOpsService,
    resolution_states: frozenset[str],
    resolution_cache: dict[MentionCacheKey, str | None] | None = None,
) -> IdentifierMentionResult:
    """Plan and write identifier mentions, preserving existing natural keys."""
    result = IdentifierMentionResult()
    plans = await plan_identifier_mention_edges(
        source_doc_id=source_doc_id,
        body_text=body_text,
        edge_inference_config=edge_inference_config,
        graph_store=graph_store,
        registry=graph_ops_service._edge_type_registry,
        resolution_states=resolution_states,
        resolution_cache=resolution_cache,
        warnings=result.warnings,
    )
    for plan in plans:
        try:
            created = await write_identifier_mention(plan, graph_store, graph_ops_service)
            if not created:
                result.edges_existing += 1
            elif plan.tier == 2:
                result.edges_staged += 1
            else:
                result.edges_created += 1
        except Exception as error:
            result.failures += 1
            warning = inference_write_warning(
                plan.source_doc_id, plan.target_doc_id, plan.edge_type, error
            )
            result.warnings.append(warning)
            logger.exception(
                "Identifier mention write failed for %s -> %s (%s)",
                warning.source,
                warning.target,
                warning.reason,
            )
    return result
