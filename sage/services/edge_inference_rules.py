"""Interpret existing inference methods against the vault's writable types."""

import logging
from collections.abc import Iterator

from sage.config import inference_tier
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType, ResolutionPolicy

logger = logging.getLogger(__name__)


class InferenceRuleError(ValueError):
    """An inferred edge is incompatible with the effective vocabulary."""


class InferenceVocabulary:
    """Runtime seam for the effective registry and its write availability."""

    def __init__(
        self,
        registry: EdgeTypeRegistry | None = None,
        *,
        unavailable: frozenset[EdgeType] = frozenset(),
    ) -> None:
        self.registry = registry if registry is not None else EdgeTypeRegistry.default()
        self.legacy = registry is None
        self._unavailable = unavailable

    def policy_for(self, edge_type: EdgeType) -> ResolutionPolicy:
        try:
            policy = self.registry.policy_for(edge_type)
        except KeyError as exc:
            raise InferenceRuleError(
                f"{edge_type} is undeclared in the effective vault vocabulary"
            ) from exc
        if policy == ResolutionPolicy.TBD or edge_type in self._unavailable:
            raise InferenceRuleError(f"{edge_type} is unavailable for writes in this vault")
        return policy


def endpoint_anchors(
    policy: ResolutionPolicy, source_id: str, target_id: str
) -> tuple[str | None, str | None]:
    return (
        source_id
        if policy in (ResolutionPolicy.TRANSITIVE_SOURCE, ResolutionPolicy.TRANSITIVE_BOTH)
        else None,
        target_id
        if policy in (ResolutionPolicy.TRANSITIVE_TARGET, ResolutionPolicy.TRANSITIVE_BOTH)
        else None,
    )


_LINEAGE_TYPES = frozenset({EdgeType.SUPERSEDES, EdgeType.RETRACTS, EdgeType.MERGED_FROM})
_RESERVED_TYPES = frozenset({EdgeType.SYNC_TARGET, EdgeType.AUTHORITATIVE_FOR})


def inference_assignments(edge_inference: object) -> Iterator[dict]:
    if not isinstance(edge_inference, dict):
        return
    assignments = edge_inference.get("tier_assignments")
    if isinstance(assignments, list):
        yield from (assignment for assignment in assignments if isinstance(assignment, dict))


def assigned_method(edge_inference: object, method: str) -> Iterator[tuple[dict, dict]]:
    for assignment in inference_assignments(edge_inference):
        rules = assignment.get("inference_rules")
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if isinstance(rule, dict) and rule.get("method") == method:
                yield assignment, rule


def inference_rule_issue(
    method: str, edge_type: EdgeType, registry: InferenceVocabulary
) -> str | None:
    try:
        policy = registry.policy_for(edge_type)
    except InferenceRuleError as exc:
        return str(exc)
    if method == "version_chain":
        if edge_type != EdgeType.SUPERSEDES or policy != ResolutionPolicy.NONE:
            return "version_chain requires supersedes with resolution policy none"
    elif edge_type in _LINEAGE_TYPES or edge_type in _RESERVED_TYPES:
        return f"{method} cannot infer {edge_type}"
    return None


def legacy_default_tier(
    edge_inference: object, method: str, edge_type: EdgeType, default: int
) -> int | None:
    """Tier for a built-in filename rule when no registry has been supplied.

    The built-in rules predate tier assignments and never read them. An
    assignment without a usable rule must not turn one off silently, so only
    manual, invalid or conflicting tiers withhold it. An automatic assignment
    cannot raise a built-in suggestion to a direct write.
    """
    tiers = {
        inference_tier(assignment.get("tier"))
        for assignment in inference_assignments(edge_inference)
        if assignment.get("edge_type") == edge_type
    }
    if not tiers:
        # A vault that gave the method to another type has replaced the default.
        return None if any(assigned_method(edge_inference, method)) else default
    if len(tiers) > 1 or tiers & {None, 3}:
        return None
    tier = max(default, *tiers)
    logger.warning(
        "Keeping the built-in %s -> %s rule at tier %d: the assignment has no usable rule",
        method,
        edge_type,
        tier,
    )
    return tier


def effective_rules(
    edge_inference: object, method: str, registry: InferenceVocabulary
) -> list[tuple[EdgeType, int, dict]]:
    rules = []
    by_type: dict[EdgeType, set[int]] = {}
    # Tiers belong to edge types. A manual-only assignment has no rule,
    # and assignments for a different method still govern the same type.
    for assignment in inference_assignments(edge_inference):
        value = assignment.get("edge_type")
        tier = inference_tier(assignment.get("tier"))
        if isinstance(value, str) and value in EdgeType and tier is not None:
            by_type.setdefault(EdgeType(value), set()).add(tier)
    for assignment, rule in assigned_method(edge_inference, method):
        try:
            edge_type = EdgeType(assignment.get("edge_type"))
        except ValueError:
            logger.warning("Unknown edge type %r for %s", assignment.get("edge_type"), method)
            continue
        tier = inference_tier(assignment.get("tier"))
        if (
            "tier" not in assignment
            and registry.legacy
            and method == "identifier_mention"
            and edge_type == EdgeType.REFERENCES
        ):
            tier = 1
        if tier is None:
            logger.warning(
                "Skipping inference rule %s -> %s: invalid tier %r",
                method,
                edge_type,
                assignment.get("tier"),
            )
            continue
        by_type.setdefault(edge_type, set()).add(tier)
        if tier == 3:
            continue
        # The filename engine matches shared parsed codes or version identity.
        # It cannot honor narrower segment selectors or a caller regex.
        if method in ("filename_code_match", "version_chain"):
            unsupported = sorted(rule.keys() - {"method"})
            if unsupported:
                logger.warning(
                    "Skipping inference rule %s -> %s: unsupported settings %s",
                    method,
                    edge_type,
                    ", ".join(unsupported),
                )
                continue
        issue = inference_rule_issue(method, edge_type, registry)
        if issue:
            logger.warning("Skipping inference rule %s -> %s: %s", method, edge_type, issue)
            continue
        rules.append((edge_type, tier, rule))
    for edge_type in {item[0] for item in rules}:
        if len(by_type[edge_type]) > 1:
            logger.warning("Skipping inference rule %s -> %s: conflicting tiers", method, edge_type)
    return [rule for rule in rules if len(by_type[rule[0]]) == 1]
