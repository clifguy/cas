"""Durable package/accounting shapes derived from abstraction_evidence.schema.json."""

import hashlib
import json
from dataclasses import asdict
from datetime import datetime, timezone

from sage.models.coverage import AbstractionQuality, ProcessingIdentity
from sage.models.discovery import (
    AuthoredExcerpt,
    DerivedObservation,
    EvidencePackage,
    OccurrenceRun,
    SelectionIdentity,
)


def encode_package(package: EvidencePackage) -> dict:
    """Bound serialization independently of source size before persisting."""
    data = asdict(package)
    if len(json.dumps(data).encode()) > 32 * 1024 * 1024:
        raise ValueError("abstraction evidence exceeds durable package bound")
    return data


def decode_package(data: dict) -> EvidencePackage:
    """Restore only typed authored evidence, never arbitrary discovery prose."""
    selected = tuple(
        AuthoredExcerpt(
            **{**x, "associations": tuple(OccurrenceRun(**v) for v in x["associations"])}
        )
        for x in data["selected"]
    )
    package = EvidencePackage(
        **{
            **data,
            "identity": SelectionIdentity(**data["identity"]),
            "selected": selected,
            "observations": tuple(DerivedObservation(**x) for x in data["observations"]),
            "limitations": tuple(data["limitations"]),
        }
    )
    encode_package(package)
    # Validate retained identity and bounds without any source-wide tokenization.
    package.identity.processing_identity()
    captured = json.loads(package.identity.configuration_json).get("selection", {})
    ceiling = captured.get("max_tokens", 8192)
    if package.selected_tokens > ceiling or len(selected) > captured.get("max_excerpts", 1024):
        raise ValueError("stored abstraction evidence exceeds selected allowance")
    if sum(x.token_count for x in selected) != package.selected_tokens:
        raise ValueError("stored abstraction token accounting mismatch")
    return package


def authorize_allowances(
    embedding_ledger: dict | None,
    abstract_ledger: dict | None,
    decision: str,
    attempt: int,
    *,
    embedding: bool,
    abstract: bool,
) -> tuple[dict | None, dict | None]:
    """The two ledgers a recorded reprocessing decision leaves behind.

    A decision is given once for the document. One that either ledger already
    recorded, last or earlier, returns both unchanged, so a repeated request
    opens nothing more and never opens one of two.
    """
    digest = hashlib.sha256(decision.encode()).hexdigest()
    if digest in _decisions_given(embedding_ledger) + _decisions_given(abstract_ledger):
        return embedding_ledger, abstract_ledger
    if embedding:
        embedding_ledger = _authorized(embedding_ledger, decision, attempt, ("tokens",))
    if abstract:
        abstract_ledger = _authorized(
            abstract_ledger, decision, attempt, ("calls", "input_tokens", "output_tokens")
        )
    return embedding_ledger, abstract_ledger


def _decisions_given(ledger: dict | None) -> list[str]:
    """Digests, so that the record of what was given stays small."""
    last = (ledger or {}).get("authorization") or {}
    given = [*last.get("earlier", [])]
    if last.get("decision"):
        given.append(hashlib.sha256(last["decision"].encode()).hexdigest())
    return given


def _authorized(
    previous: dict | None, decision: str, attempt: int, consumption: tuple[str, ...]
) -> dict:
    """A ledger holding the authorization alone, in place of ``previous``.

    The next reservation opens a fresh allowance for whatever scope it names.
    ``consumption`` lists the totals of the replaced ledger to keep on record.
    """
    replaced = previous or {}
    return {
        # Present but empty: a release that reads it from every ledger then
        # answers that the scope changed, instead of failing.
        "identity": None,
        "authorization": {
            "decision": decision,
            "attempt": attempt,
            "at": datetime.now(timezone.utc).isoformat(),
            "earlier": _decisions_given(previous),
            "previous_identity": replaced.get("identity"),
            **{f"previous_{name}": replaced.get(name, 0) for name in consumption},
        },
    }


def reprocessing_reason(decision: str) -> str:
    """The one spelling a decision is recorded and compared in."""
    reason = decision.strip()
    if not reason or len(reason) > 512:
        raise ValueError("reprocessing requires a nonempty decision of at most 512 characters")
    return reason


def reserve_generation(
    previous: dict | None,
    identity: ProcessingIdentity,
    input_tokens: int,
    output_tokens: int,
    *,
    max_calls: int,
    max_input: int,
    max_output: int,
) -> tuple[str, dict]:
    """Reserve upper bounds atomically; uncertain dispatch remains consumed."""
    from sage.models.coverage import canonical_configuration_hash

    if (
        not 1 <= max_calls <= 3
        or not 1 <= max_input <= 98304
        or not 1 <= max_output <= 4500
        or min(input_tokens, output_tokens) < 0
    ):
        raise ValueError("invalid abstraction allowance")
    key = canonical_configuration_hash(identity.model_dump(mode="json"))
    ledger = dict(previous or {})
    if ledger.get("source") not in (None, identity.source_hash):
        ledger = {}
    limits = {"max_calls": max_calls, "max_input": max_input, "max_output": max_output}
    opened = ledger.get("identity") is not None
    if opened and (ledger["identity"] != key or ledger.get("limits") != limits):
        return "scope_changed", ledger
    if not opened:
        # Nothing is recorded, or only the decision that opened this allowance.
        ledger.update(
            source=identity.source_hash,
            identity=key,
            calls=0,
            input_tokens=0,
            output_tokens=0,
            limits=limits,
        )
    if (
        ledger["calls"] >= max_calls
        or ledger["input_tokens"] + input_tokens > max_input
        or ledger["output_tokens"] + output_tokens > max_output
    ):
        return "limited", ledger
    ledger.update(
        calls=ledger["calls"] + 1,
        input_tokens=ledger["input_tokens"] + input_tokens,
        output_tokens=ledger["output_tokens"] + output_tokens,
    )
    return "admitted", ledger


def validate_quality_publication(
    quality: AbstractionQuality,
    source_hash: str,
    generation: int,
    abstract: str | None,
    candidate: dict | None,
) -> None:
    """Validate the schema-bound public/private pair before transactional writes."""
    if (
        quality.generation != generation
        or quality.identity is None
        or quality.identity.source_hash != source_hash
    ):
        raise ValueError("abstract quality source/generation mismatch")
    if quality.mode == "unknown" or (quality.mode == "unavailable") != (abstract is None):
        raise ValueError("abstract quality disposition disagrees with served prose")
    if (
        quality.mode in ("recording_generated", "screened_generated")
        and set(quality.findings) & quality.calibration_refs.keys()
    ):
        raise ValueError("promoted finding cannot publish generated prose")
    if candidate is None:
        raise ValueError("hybrid quality requires its private candidate diagnostic")
    if (
        set(candidate) != {"raw", "truncated", "sha256", "generation"}
        or not isinstance(candidate["raw"], str)
        or len(candidate["raw"]) > 65536
        or type(candidate["truncated"]) is not bool
        or type(candidate["generation"]) is not int
        or candidate["generation"] != generation
        or candidate["sha256"] != quality.candidate_sha256
    ):
        raise ValueError("abstract diagnostic identity or bound mismatch")
    if not candidate["truncated"] and candidate["sha256"] != (
        "sha256:" + hashlib.sha256(candidate["raw"].encode()).hexdigest()
    ):
        raise ValueError("abstract diagnostic hash mismatch")
