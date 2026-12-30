"""Class-bounded hybrid publication (CAS-ADR-020); no classes initially promoted.

The published description is generated prose or quoted source text. What SAGE
measured, and which of the two the description is, are recorded beside it in
``AbstractionQuality`` and are never written into it.
"""

import hashlib
import json
import re
from dataclasses import dataclass

from sage.abstraction_calibrations import ACCEPTED_CALIBRATIONS as ACCEPTED_CALIBRATIONS
from sage.abstraction_policy import RULES
from sage.adapters.abstraction_prompt import neutralize_source_text
from sage.models.coverage import AbstractionQuality
from sage.models.discovery import EvidencePackage

POLICY_VERSION = "hybrid-1"
# Only a reviewed change binding an accepted frozen calibration report may add
# entries. Configuration cannot promote a detector or assert an arbitrary receipt.
_IDENTIFIER = re.compile(r"\b(?:item\d{4,12}|[A-Z]{1,10}-\d{2,12})\b", re.IGNORECASE)
_STRUCTURE = re.compile(
    r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
    r"(?:(?:sampled|inspected)\s+)?(?:records?|rows?|columns?|fields?|departments?|sentences?)\b"
    r"|\b(?:column|field)\s*:?\s*\d+\b",
    re.IGNORECASE,
)
_RANGE = re.compile(r"\bitem\d{4,12}\s+(?:through|to)\s+([A-Za-z][A-Za-z0-9_-]*)\b", re.IGNORECASE)


def detect_publication_findings(candidate: str, authored: str) -> tuple[str, ...]:
    """Narrow recording-only signatures; neither arbitrary entailment nor world truth."""
    found = set()
    authored_ids = set(_IDENTIFIER.findall(authored))
    if any(value not in authored_ids for value in _IDENTIFIER.findall(candidate)):
        found.add("unsupported_identifier")
    if _STRUCTURE.search(candidate):
        found.add("bounded_structure")
    for match in _RANGE.finditer(candidate):
        if match.group(0) not in authored and not _IDENTIFIER.fullmatch(match.group(1)):
            found.add("range_role")
    return tuple(rule for rule in RULES if rule in found)


class GeneratedDescription(str):
    """Repaired text plus bounded raw-generation provenance, kept off public models."""

    def __new__(cls, text: str, raw: str) -> "GeneratedDescription":
        value = super().__new__(cls, text)
        value.raw = raw
        return value


@dataclass(frozen=True)
class PublicationBudget:
    measurements: tuple[str, ...]
    measurements_limited: bool
    prose_tokens: int
    final_bytes: int


def prepare_publication(package: EvidencePackage, request, maximum: int) -> PublicationBudget:
    """Render the measurements kept as metadata, and bound the description.

    Measurements are published beside the description and take nothing from it.
    UTF-8 bytes conservatively upper-bound the description's final token use.
    """
    maximum = min(maximum, 1500)
    retained = []
    # Complete observations alone are kept; an oversized one is dropped, never clipped.
    for obs in request.observations[:8]:

        def quote(value: str) -> str:
            return json.dumps(neutralize_source_text(value), ensure_ascii=False)

        inspection = "complete" if package.inspection_complete else "incomplete"
        text = (
            f"SAGE counted {obs.populated} {quote(obs.classification)} source values "
            f"in region {quote(obs.region)}, field {quote(obs.field_path)}, exactly over "
            f"the inspected scope through {quote(package.boundary or 'unknown boundary')}; "
            f"inspection {inspection}."
        )
        if len(text) <= 2048:
            retained.append(text)
    return PublicationBudget(
        tuple(retained),
        len(retained) < len(package.observations),
        max(1, min(request.target_tokens, maximum)),
        maximum,
    )


def extractive_fallback(package: EvidencePackage, limit: int) -> str | None:
    """Quote complete source units, with their own context, in source order.

    Nothing marks the quotation as a selection: ``AbstractionQuality.mode`` does.
    """
    quoted: list[str] = []
    # No scan beyond the already bounded selected package. Byte bounds also
    # bound tokens, and remain stricter than the separate 2,048-byte ceiling.
    limit = min(limit, 256, 2048)
    for excerpt in sorted(package.selected, key=lambda x: (x.order, x.location)):
        unit = json.dumps(neutralize_source_text(excerpt.input_text), ensure_ascii=False)
        if len("\n".join([*quoted, unit]).encode()) <= limit:
            quoted.append(unit)
            if len(quoted) == 3:
                break
    return "\n".join(quoted) or None


@dataclass(frozen=True)
class Publication:
    text: str | None
    quality: AbstractionQuality
    candidate: dict


def compose_publication(
    package: EvidencePackage,
    request,
    candidate: str,
    budget: PublicationBudget,
    generation: int,
    calibration_refs: dict[str, str],
) -> Publication:
    """Choose generated/fallback/unavailable; promotion authority is caller-validated."""
    if set(calibration_refs) - set(RULES):
        raise ValueError("unknown publication rule")
    findings = detect_publication_findings(candidate, request.text.authored_text)
    withheld = bool(set(findings) & calibration_refs.keys())
    oversized = len(candidate.encode()) > budget.final_bytes
    body = str(candidate) or None
    mode = "screened_generated" if calibration_refs else "recording_generated"
    if withheld or oversized or body is None:
        body = extractive_fallback(package, budget.final_bytes)
        mode = "extractive_fallback" if body else "unavailable"
    measurements = list(budget.measurements) if body else []
    raw = getattr(candidate, "raw", str(candidate))
    digest = "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
    quality = AbstractionQuality(
        mode=mode,
        policy=POLICY_VERSION,
        generation=generation,
        identity=request.identity,
        checks=list(RULES),
        findings=list(findings),
        calibration_refs=calibration_refs,
        measurements=measurements,
        measurements_limited=budget.measurements_limited
        or (bool(budget.measurements) and not body),
        candidate_sha256=digest,
    )
    if body is not None and len(body.encode()) > budget.final_bytes:
        raise ValueError("hybrid final description exceeds reserved bound")
    return Publication(
        body,
        quality,
        {
            "raw": raw[:65536],
            "truncated": len(raw) > 65536,
            "sha256": digest,
            "generation": generation,
        },
    )
