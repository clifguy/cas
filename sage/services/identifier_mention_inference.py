"""Identifier-mention edge inference.

Scans a document's projected body text for vault-config-declared identifier
patterns and writes or stages the configured edge types to the resolved targets.
Invoked by ``IngestionService`` after Stage 2 (indexing) completes so all
ingest pathways -- bulk ingest and per-document ``ingest_document`` -- honor
the same vault behavior.

Two public entry points:

* ``plan_identifier_mention_edges`` -- resolves identifiers in body text to
  a list of ``PlannedIdentifierMention`` records. Side-effect free. Used
  by the backfill script's dry-run mode and by tests that want to inspect
  the planner output.
* ``infer_identifier_mentions_for_document`` -- runs the planner and
  writes each resulting edge via ``GraphOpsService._create_edge`` so
  re-ingest does not duplicate edges. Manual edges with the same natural
  key are preserved by ``_create_edge``'s noop-on-conflict semantics.
  This is what ``IngestionService._infer_identifier_mention_edges``
  invokes after Stage 2.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from sage.adapters.interfaces import GraphStore
from sage.config import (
    enabled_identifier_mention_patterns,
    enabled_patterns,
    pattern_is_discriminating,
)
from sage.models.enums import EdgeType, RationaleKind
from sage.models.schemas import StagingEdge
from sage.services.edge_inference_rules import InferenceVocabulary, effective_rules
from sage.services.graph_ops import GraphOpsService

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
    edge_type: EdgeType = EdgeType.REFERENCES
    tier: int = 1


@dataclass
class IdentifierMentionResult:
    """Per-document outcome of one identifier_mention inference pass."""

    edges_created: int = 0
    edges_existing: int = 0
    edges_staged: int = 0
    unresolved: list[str] = field(default_factory=list)
    failures: int = 0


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


def _identifier_mention_rules(edge_inference_config: object) -> list[dict]:
    """Extract identifier-mention pattern dicts from vault config.

    Accepts either the parsed ``edge_inference`` block (dict) or the raw
    None/empty case. Returns a flat list of enabled patterns across the
    automatic and staged tier assignments whose ``inference_rules`` use the
    ``identifier_mention`` method. Empty list when the vault doesn't
    configure the rule.

    Delegates to ``sage.config``, which the config-load warning passes read
    through as well, so which patterns are live is decided in one place. The
    alias is retained because this is the name the ingest path and the suite
    already call.
    """
    return enabled_identifier_mention_patterns(edge_inference_config)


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


async def plan_identifier_mention_edges(
    *,
    source_doc_id: str,
    body_text: str,
    edge_inference_config: object,
    graph_store: GraphStore,
    resolution_states: frozenset[str],
    resolution_cache: dict[str, str | None] | None = None,
    inference_vocabulary: InferenceVocabulary | None = None,
) -> list[PlannedIdentifierMention]:
    """Resolve identifier mentions in body text without writing edges.

    Pure planner: returns the list of edges that *would* be written by
    ``infer_identifier_mentions_for_document``. Self-references and
    duplicate target resolutions within a single document are filtered
    out. Unresolved identifiers are logged at INFO level and omitted
    from the result.
    """
    plans: list[PlannedIdentifierMention] = []
    if not body_text:
        return plans
    rules = effective_rules(
        edge_inference_config, "identifier_mention", inference_vocabulary or InferenceVocabulary()
    )
    patterns = (
        (edge_type, tier, pattern)
        for edge_type, tier, rule in rules
        for pattern in enabled_patterns(rule)
    )
    cache: dict[str, str | None] = resolution_cache if resolution_cache is not None else {}
    seen_targets: set[tuple[EdgeType, str]] = set()

    for edge_type, tier, pattern in patterns:
        regex = pattern.get("regex")
        if not regex:
            continue
        try:
            compiled = re.compile(regex)
        except re.error:
            logger.exception("Invalid identifier_mention regex %r; skipping", regex)
            continue
        matches = dict.fromkeys(match.group(0) for match in compiled.finditer(body_text))
        pattern_key = json.dumps(pattern, sort_keys=True)
        for identifier in matches:
            cache_key = f"{pattern_key}::{identifier}"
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
            target_key = (edge_type, target_id)
            if target_id == source_doc_id or target_key in seen_targets:
                continue
            seen_targets.add(target_key)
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
    """Write a candidate through the current writable vocabulary; report creation."""
    request = graph_ops_service.inferred_link_request(
        plan.source_doc_id,
        plan.target_doc_id,
        plan.edge_type,
        rationale=plan.evidence,
        rationale_kind=RationaleKind.REFERENCES_MENTION,
    )
    if plan.tier == 2:
        _, created = await graph_store.insert_staging_edge(
            StagingEdge(
                id=str(uuid4()),
                source_id=plan.source_doc_id,
                target_id=plan.target_doc_id,
                edge_type=plan.edge_type,
                inference_evidence=plan.evidence,
                created_at=datetime.now(timezone.utc),
            ),
            on_conflict="noop",
        )
    else:
        _, created = await graph_ops_service._create_edge(request)
    return created


async def infer_identifier_mentions_for_document(
    *,
    source_doc_id: str,
    body_text: str,
    edge_inference_config: object,
    graph_store: GraphStore,
    graph_ops_service: GraphOpsService,
    resolution_states: frozenset[str],
    resolution_cache: dict[str, str | None] | None = None,
) -> IdentifierMentionResult:
    """Plan and write identifier mentions, preserving existing natural keys."""
    result = IdentifierMentionResult()
    plans = await plan_identifier_mention_edges(
        source_doc_id=source_doc_id,
        body_text=body_text,
        edge_inference_config=edge_inference_config,
        graph_store=graph_store,
        resolution_states=resolution_states,
        resolution_cache=resolution_cache,
        inference_vocabulary=graph_ops_service.inference_vocabulary,
    )
    # plan_identifier_mention_edges already logs unresolved identifiers;
    # we don't have visibility into which specific identifiers fell out
    # here, so the result's `unresolved` list stays empty in this path.
    # Callers needing the unresolved set should use plan_identifier_mention_edges
    # directly and inspect logs.
    for plan in plans:
        try:
            created = await write_identifier_mention(plan, graph_store, graph_ops_service)
            if created and plan.tier == 2:
                result.edges_staged += 1
            elif created:
                result.edges_created += 1
            else:
                result.edges_existing += 1
        except Exception:
            logger.exception(
                "identifier_mention: edge write failed for %s -> %s",
                plan.source_doc_id,
                plan.target_doc_id,
            )
            result.failures += 1
    return result
