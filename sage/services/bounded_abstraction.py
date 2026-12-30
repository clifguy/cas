"""Authored evidence and conservative source-scoped generation allowances (ADR-059)."""

import json
from dataclasses import dataclass

from sage.adapters.interfaces import BoundedEvidenceText, NonRetryableAbstractionError
from sage.config import VaultAbstractionConfig
from sage.models.coverage import CoverageDimension, ProcessingIdentity
from sage.models.discovery import (
    DerivedObservation,
    EvidencePackage,
)

#: Kinds of value that selection inventories but never sends (CAS-ADR-059), as
#: they are named to a provider. A null is no value, so it has no entry.
_VALUE_KINDS = {
    "number": "numbers",
    "date": "dates",
    "boolean": "true/false values",
    "identifier": "identifiers",
}


def _value_kinds(package: EvidencePackage) -> dict[tuple[str, str], str]:
    """Name, for each field, the kinds of value it holds that are not supplied."""
    present: dict[tuple[str, str], set[str]] = {}
    for observation in package.observations:
        if observation.classification in _VALUE_KINDS:
            present.setdefault((observation.region, observation.field_path), set()).add(
                observation.classification
            )
    named = {}
    for field, kinds in present.items():
        *others, last = (name for kind, name in _VALUE_KINDS.items() if kind in kinds)
        named[field] = f"{', '.join(others)} and {last}" if others else last
    return named


class AbstractionAllowanceExhausted(NonRetryableAbstractionError):
    """A deterministic allowance cannot be recovered by transient retries."""


class AbstractAllowanceUnavailable(AbstractionAllowanceExhausted):
    """The document's abstract allowance does not cover this generation.

    ``reason`` is ``spent`` when what is left cannot cover it, or ``changed``
    when the allowance was opened for a different processing scope.
    """

    def __init__(self, decision: str) -> None:
        self.reason = "spent" if decision == "limited" else "changed"
        super().__init__(
            f"abstract allowance {self.reason} for this source; to generate again, "
            "call recompute_abstract with a reprocessing_decision"
        )


@dataclass(frozen=True)
class AbstractionRequest:
    text: BoundedEvidenceText
    provider_text: BoundedEvidenceText
    identity: ProcessingIdentity
    selected_words: int
    breadth: int
    target_tokens: int
    evidence: CoverageDimension
    observations: tuple[DerivedObservation, ...]


def abstraction_request(
    package: EvidencePackage,
    config: VaultAbstractionConfig,
    doc_type: str | None = None,
) -> AbstractionRequest:
    """Supply authored evidence, with the labels that place it, as data.

    What SAGE measured while selecting the evidence never enters the provider's
    input: a model given a count of inspected values reports it as though the
    source had said so (CAS-ADR-020). A field whose numbers, dates or other
    machine-shaped values are withheld names their kinds in its label, without a
    count, and the text records that it carries such a label; a heading with
    nothing under it reads as an empty column, and the model reports the values
    as missing. The package's observations are carried on
    the request for structured metadata, and the evidence record states how much
    of the source was represented. The caller admits the package's
    source/selection identity against the current processing attempt before
    dispatch.
    """
    from sage.adapters.abstraction_prompt import _format_system_prompt, wrap_source_document
    from sage.services.discovery_selection import _spread

    value_kinds = _value_kinds(package)

    def names_kinds(excerpts: tuple) -> bool:
        return any((x.region, x.field_path) in value_kinds for x in excerpts)

    def render(excerpts: tuple, *, kinds: bool = True) -> str:
        # Native labels are supplied once per group; repeated observations are
        # not appended. Every excerpt is still a complete authored input.
        groups: dict[tuple[str, str], list[str]] = {}
        for excerpt in excerpts:
            groups.setdefault((excerpt.region, excerpt.field_path), []).append(excerpt.input_text)
        return "\n\n".join(
            f"Source region: {region}\nSource field: {field}"
            + (
                f" ({value_kinds[region, field]})"
                if kinds and (region, field) in value_kinds
                else ""
            )
            + "\n"
            + "\n".join(inputs)
            for (region, field), inputs in groups.items()
        )

    def role_text(excerpts: tuple) -> str:
        # Keep structural labels distinct from authored values and their context.
        # JSON quoting keeps source-authored fake labels inside their own data
        # values.
        return "\n".join(
            json.dumps(
                {
                    "region": x.region,
                    "field": x.field_path,
                    "classification": x.classification,
                    "context": x.context,
                    "structural_label"
                    if x.classification == "structural_label"
                    else "authored_value": x.rendering,
                }
                | (
                    {"value_type": value_kinds[x.region, x.field_path]}
                    if (x.region, x.field_path) in value_kinds
                    else {}
                ),
                ensure_ascii=False,
            )
            for x in excerpts
        )

    def cost(value: str, excerpts: tuple) -> int:
        kinds = names_kinds(excerpts)
        system = _format_system_prompt(doc_type, bounded=True, value_kinds=kinds)
        sent = wrap_source_document(BoundedEvidenceText(value, names_value_kinds=kinds))
        return len((system + sent).encode()) + 1024

    def request_cost(excerpts: tuple) -> int:
        plain = cost(render(excerpts), excerpts)
        if not config.hybrid_description:
            return plain
        return max(plain, cost(role_text(excerpts), excerpts))

    def fit(candidates: tuple) -> tuple:
        # Fit complete excerpts with stable source-spread positions. This operates
        # only on the already bounded package, never on the full source/projection.
        chosen, count = candidates, len(candidates)
        while chosen and (needed := request_cost(chosen)) > config.max_input_tokens:
            framing = cost("", chosen)
            available = max(0, config.max_input_tokens - framing)
            count = min(count - 1, int(count * available / max(1, needed - framing)))
            chosen = tuple(candidates[i] for i in _spread(len(candidates), count)) if count else ()
        return chosen

    # The instruction a label brings can cost more than the room left, so when
    # nothing fits with labelled excerpts, those without a label are tried alone.
    selected = fit(package.selected) or fit(
        tuple(x for x in package.selected if not names_kinds((x,)))
    )
    text = render(selected)
    prompt_limited = len(selected) < len(package.selected)
    # The kinds are SAGE's words, so nothing in them can attest a description.
    authored_text = render(selected, kinds=False)
    labelled = names_kinds(selected)
    provider_text = BoundedEvidenceText(
        role_text(selected), authored_text=authored_text, names_value_kinds=labelled
    )
    text = BoundedEvidenceText(text, authored_text=authored_text, names_value_kinds=labelled)
    represented_tokens = sum(x.token_count for x in selected)
    words = sum(len(x.input_text.split()) for x in selected)
    breadth = min(32, len({(x.region, x.field_path) for x in selected}))
    target = max(
        1,
        min(
            min(1500, config.max_abstract_tokens),
            int(
                min(1500, config.base_abstract_tokens)
                + words * min(1, config.tokens_per_word)
                + breadth * config.tokens_per_breadth
            ),
        ),
    )
    identity = package.identity.processing_identity()
    complete = (
        package.inspection_complete
        and not package.limitations
        and package.associations_complete
        and not prompt_limited
    )
    evidence = CoverageDimension(
        scope="complete" if complete else "limited",
        identity=identity,
        counts=[
            {
                "unit": "tokens",
                "observed": package.selected_tokens,
                "represented": represented_tokens,
                "total": package.selected_tokens,
            }
        ],
        limitations=list(package.limitations)[:14]
        + (["abstraction_prompt_budget"] if prompt_limited else [])
        + ([] if complete else ["selected_authored_evidence_only"]),
        unknown_remainder=not complete,
    )
    return AbstractionRequest(
        text, provider_text, identity, words, breadth, target, evidence, package.observations
    )
