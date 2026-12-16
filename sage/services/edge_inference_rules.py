"""Interpret configured inference rules against the serving edge registry."""

from sage.adapters.interfaces import EdgeTypeNotDefined, EdgeTypeNotWritable
from sage.api.errors import RetiredEdgeTypeError, UndeclaredEdgeTypeError
from sage.config import assigned_method, inference_assignments, inference_tier
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import EdgeType
from sage.models.schemas import EdgeWarning

_LINEAGE_TYPES = frozenset({EdgeType.SUPERSEDES, EdgeType.RETRACTS, EdgeType.MERGED_FROM})


def inference_rule_issue(
    edge_type: str,
    registry: EdgeTypeRegistry,
    method: str | None = None,
) -> tuple[str, str] | None:
    """Check a type against the registry and its optional inference method.

    Configuration checks the undefined-name result only. Planning also
    checks writability and method compatibility (CAS-ADR-063).
    """
    definition = registry.definition_for(edge_type)
    if definition is None:
        return "undeclared_edge_type", str(UndeclaredEdgeTypeError(edge_type))
    if (
        definition.origin == "reserved"
        or (method == "version_chain" and edge_type != EdgeType.SUPERSEDES)
        or (edge_type in _LINEAGE_TYPES and method != "version_chain")
    ):
        return "incompatible_inference_edge_type", f"{method} cannot infer {edge_type!r}"
    if not definition.writable:
        return "retired_edge_type", str(RetiredEdgeTypeError(edge_type))
    return None


def conflicting_inference_types(edge_inference: object) -> frozenset[str]:
    # A manual assignment can have no rule, and assignments for different
    # methods still belong to the same edge type.
    tiers: dict[str, set[int]] = {}
    for assignment in inference_assignments(edge_inference):
        edge_type = assignment.get("edge_type")
        tier = inference_tier(assignment.get("tier"))
        if isinstance(edge_type, str) and tier is not None:
            tiers.setdefault(edge_type, set()).add(tier)
    return frozenset(name for name, assigned in tiers.items() if len(assigned) > 1)


def unsupported_selectors(method: str, rule: dict) -> set[str]:
    allowed_keys = {"method", "patterns"} if method == "identifier_mention" else {"method"}
    return rule.keys() - allowed_keys


def effective_rules(
    edge_inference: object,
    method: str,
    registry: EdgeTypeRegistry,
    warnings: list[EdgeWarning],
    *,
    source: str = "",
) -> list[tuple[str, int, dict]]:
    """Collect usable rules and record one warning for each skipped rule."""
    rules = []
    conflicts = conflicting_inference_types(edge_inference)
    for assignment, rule in assigned_method(edge_inference, method):
        value = assignment.get("edge_type")
        edge_type = value if isinstance(value, str) else repr(value)
        tier = inference_tier(assignment.get("tier"))
        issue = inference_rule_issue(edge_type, registry, method)
        unsupported = unsupported_selectors(method, rule)
        if issue is None and unsupported:
            issue = (
                "unsupported_inference_selector",
                f"Unsupported keys: {', '.join(sorted(unsupported))}",
            )
        if issue is None and method != "version_chain":
            if edge_type in conflicts:
                issue = "conflicting_inference_tiers", "The type has conflicting inference tiers."
            elif tier is None:
                issue = (
                    "invalid_inference_tier",
                    f"Expected integer tier 1, 2, or 3; got {assignment.get('tier')!r}.",
                )
        if issue is not None:
            reason, detail = issue
            warnings.append(
                EdgeWarning(
                    source=source,
                    target="",
                    edge_type=edge_type,
                    reason=reason,
                    detail=f"{method}: {detail}",
                )
            )
        elif method != "version_chain" and tier in (1, 2):
            rules.append((edge_type, tier, rule))
    return rules


def inference_write_warning(
    source: str,
    target: str,
    edge_type: str,
    error: Exception,
) -> EdgeWarning:
    """Carry typed store refusals back to the caller without stopping the batch."""
    if isinstance(error, EdgeTypeNotDefined):
        error = UndeclaredEdgeTypeError(error.edge_type, policy_mismatch=error.policy_mismatch)
    elif isinstance(error, EdgeTypeNotWritable):
        error = RetiredEdgeTypeError(error.edge_type)
    return EdgeWarning(
        source=source,
        target=target,
        edge_type=edge_type,
        reason=error.code
        if isinstance(error, (UndeclaredEdgeTypeError, RetiredEdgeTypeError))
        else "edge_creation_failed",
        detail=str(error),
    )
