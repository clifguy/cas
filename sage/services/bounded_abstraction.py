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
    source had said so (CAS-ADR-020). The package's observations are carried on
    the request for structured metadata, and the evidence record states how much
    of the source was represented. The caller admits the package's
    source/selection identity against the current processing attempt before
    dispatch.
    """
    from sage.adapters.abstraction_prompt import _format_system_prompt, wrap_source_document
    from sage.services.discovery_selection import _spread

    def render(excerpts: tuple) -> str:
        # Native labels are supplied once per group; repeated observations are
        # not appended. Every excerpt is still a complete authored input.
        groups: dict[tuple[str, str], list[str]] = {}
        for excerpt in excerpts:
            groups.setdefault((excerpt.region, excerpt.field_path), []).append(excerpt.input_text)
        return "\n\n".join(
            f"Source region: {region}\nSource field: {field}\n" + "\n".join(inputs)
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
                },
                ensure_ascii=False,
            )
            for x in excerpts
        )

    def cost(value: str) -> int:
        return (
            len(
                (
                    _format_system_prompt(doc_type, bounded=True) + wrap_source_document(value)
                ).encode()
            )
            + 1024
        )

    selected = package.selected
    text = render(selected)
    # Fit complete excerpts with stable source-spread positions. This operates
    # only on the already bounded package, never on the full source/projection.
    count = len(selected)
    while (
        text
        and max(cost(text), cost(role_text(selected)) if config.hybrid_description else 0)
        > config.max_input_tokens
    ):
        available = max(0, config.max_input_tokens - cost(""))
        used = max(
            1,
            max(cost(text), cost(role_text(selected)) if config.hybrid_description else 0)
            - cost(""),
        )
        count = min(count - 1, int(count * available / used))
        selected = (
            tuple(package.selected[i] for i in _spread(len(package.selected), count))
            if count
            else ()
        )
        text = render(selected)
    prompt_limited = len(selected) < len(package.selected)
    provider_text = BoundedEvidenceText(role_text(selected), authored_text=text)
    text = BoundedEvidenceText(text, authored_text=text)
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
