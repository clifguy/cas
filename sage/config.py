"""Vault configuration loading and transition table construction.

Loads vault config from YAML, validates structure, and builds the lifecycle
transition table used by LifecycleService for state machine validation.
"""

import copy
import functools
import hashlib
import json
import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Annotated, Literal

import jsonschema
import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    StringConstraints,
    ValidationInfo,
    model_validator,
)

from sage.instrumentation.timing import TimingConfig
from sage.metadata_schema_references import REGISTRY
from sage.models.displacement import Displacement
from sage.models.edge_registry import AuxiliaryRegistry
from sage.models.enums import SourceType
from sage.models.schemas import VaultIdStr
from sage.source_adapters.base import AdapterConfigError, SourceAdapter
from sage.temporal import FORMAT_CHECKER

logger = logging.getLogger(__name__)

#: A full repository commit: 40 lowercase hexadecimal characters. A branch,
#: tag or abbreviated hash names a reference that can move or be ambiguous; a
#: full commit cannot.
CommitHashStr = Annotated[
    str, StringConstraints(pattern=r"^[0-9a-f]{40}$", min_length=40, max_length=40)
]

#: The validation context a stored configuration loads under. A stored
#: configuration is a fact, not a request: a problem the write paths refuse is
#: logged and loaded instead, because a rejected declaration drops its vault
#: from the registry, unreachable by the surfaces that could repair it
#: (CAS-ADR-047). Every load path passes this one mapping, so the bindings
#: cannot differ in what they tolerate.
STORED_CONFIG_CONTEXT: Mapping[str, str] = {
    "lifecycle_validation": "warn",
    "adapter_defaults_validation": "warn",
    "retired_sections": "warn",
}


@functools.cache
def _source_adapters() -> dict[SourceType, SourceAdapter]:
    # Imported on first use: the registry pulls in every adapter's parsing
    # dependencies, which reading a configuration otherwise never needs.
    from sage.source_adapters.registry import build_source_adapter_registry

    return build_source_adapter_registry()


def pattern_is_discriminating(pattern: dict) -> bool:
    """True when an identifier_mention pattern can resolve a *specific*
    identifier.

    A pattern discriminates when it carries a ``target_tier3`` filter or a
    ``target_tags`` entry with a ``{...}`` placeholder substituted per
    identifier. A pattern with only ``target_doc_type`` and/or static tags
    matches every document of the type and cannot pick one. The resolver
    (``identifier_mention_inference._resolve_identifier``) and the config
    warning pass both key off this single predicate so they cannot drift.
    """
    return bool(pattern.get("target_tier3")) or any(
        "{" in t for t in (pattern.get("target_tags") or [])
    )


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


def inference_tier(value: object) -> int | None:
    """Return a valid inference tier without treating booleans as integers."""
    return value if type(value) is int and value in (1, 2, 3) else None


def enabled_patterns(identifier_mention_rule: dict) -> list[dict]:
    patterns = identifier_mention_rule.get("patterns")
    if not isinstance(patterns, list):
        return []
    return [
        pattern
        for pattern in patterns
        if isinstance(pattern, dict) and pattern.get("enabled", True)
    ]


def enabled_identifier_mention_patterns(edge_inference: object) -> list[dict]:
    """Collect enabled identifier patterns for configuration diagnostics."""
    return [
        pattern
        for _, rule in assigned_method(edge_inference, "identifier_mention")
        for pattern in enabled_patterns(rule)
    ]


def identifier_mention_pattern_warnings(edge_inference: dict) -> list[str]:
    """Return non-fatal warnings for misconfigured identifier_mention patterns.

    The structural ``edge_inference`` JSON Schema deliberately still accepts
    legacy tag-based patterns for backward compatibility, so these defects
    cannot be caught by schema validation alone. This routine flags the two
    that silently break ADR/F-record resolution:

    * ``target_title_prefix`` -- an orphaned key. The resolver dropped
      title-prefix matching during the tier3 migration, so a pattern that
      relies on it resolves on its remaining (non-discriminating) filters.
    * a *non-discriminating* pattern -- no ``target_tier3`` and no
      placeholder-bearing ``target_tags`` entry. Such a pattern matches
      every document of ``target_doc_type`` and the resolver refuses to link
      it (see ``identifier_mention_inference._resolve_identifier``), so its
      mentions silently produce no edges.

    Patterns the vault has disabled are skipped, matching the reader the
    engine itself applies (``identifier_mention_inference``): a pattern that
    will never run cannot break resolution, and warning about one describes
    behavior that cannot occur.

    Warnings only; callers log them. Returning a value (rather than raising)
    keeps a vault whose config predates the tier3 migration loadable.
    """
    warnings: list[str] = []
    for pattern in enabled_identifier_mention_patterns(edge_inference):
        regex = pattern.get("regex", "<no-regex>")
        if "target_title_prefix" in pattern:
            warnings.append(
                f"identifier_mention pattern {regex!r} carries the "
                "unsupported key 'target_title_prefix'; the resolver "
                "ignores it (title-prefix matching was removed in the "
                "tier3 migration)."
            )
        if not pattern_is_discriminating(pattern):
            warnings.append(
                f"identifier_mention pattern {regex!r} is "
                "non-discriminating (no target_tier3 and no "
                "placeholder-bearing target_tags); it cannot resolve a "
                "specific identifier and the resolver will refuse to "
                "link its mentions."
            )
    return warnings


# Tier3 template meaning "the whole matched literal" -- the only template the
# id-space check can measure. See ``identifier_mention_id_space_warnings``.
_WHOLE_MATCH_TEMPLATE = "{id}"

# Bounds on sample generation. The samples exist to expose a regex that stops
# short of its id space, not to enumerate that space, so the set stays small
# enough to build and compare on every config load.
_MAX_ID_SAMPLES = 48
_UNBOUNDED_RUN_LENGTHS = (1, 2, 3, 4)
_MAX_BOUNDED_RUN_SPREAD = 4
_MAX_GROUP_REPETITION = 3


class _UnsupportedSchemaPattern(Exception):
    """Raised internally when a schema pattern leaves the supported subset.

    Caught by :func:`_sample_identifiers_from_schema_pattern`, which converts
    it to ``None``. Refusing is the point: a guess at an unsupported construct
    yields strings the schema does not admit, and every one of them would read
    as an identifier the mention regex misses.
    """


def _cap_samples(samples: Iterable[str]) -> list[str]:
    """Deduplicate preserving order, then truncate to the sample ceiling."""
    return list(dict.fromkeys(samples))[:_MAX_ID_SAMPLES]


def _digit_runs(length: int) -> list[str]:
    """A few representative digit strings of exactly ``length`` digits."""
    if length <= 0:
        return [""]
    ascending = ("123456789" * (length // 9 + 1))[:length]
    return list(dict.fromkeys(["0" * length, "1" * length, ascending]))


def _expand_atom(source: str, index: int) -> tuple[str, list[str], int]:
    r"""Parse one atom. Returns ``(kind, samples, next_index)``.

    ``kind`` is ``"digit"`` for ``\d`` -- a quantifier over a digit expands to
    runs of the right length rather than to combinations of single digits --
    and ``"other"`` for groups and literal characters.
    """
    char = source[index]
    if char == "(":
        index += 1
        if source.startswith("?:", index):
            index += 2
        elif source.startswith("?", index):
            # Lookaround, named groups, inline flags: all outside the subset.
            raise _UnsupportedSchemaPattern
        samples, index = _expand_alternation(source, index)
        if index >= len(source) or source[index] != ")":
            raise _UnsupportedSchemaPattern
        return "other", samples, index + 1
    if char == "\\":
        if index + 1 >= len(source):
            raise _UnsupportedSchemaPattern
        escaped = source[index + 1]
        if escaped == "d":
            return "digit", _digit_runs(1), index + 2
        if not escaped.isalnum():
            # An escaped punctuation character is that character, in every
            # dialect. Schema authors escape `-` and `.` routinely, and
            # refusing them dropped ordinary identifier spaces out of
            # measurement for a reason no reader of the pattern could see.
            return "other", [escaped], index + 2
        # Every other class escape (`\w`, `\s`, `\b`, a backreference) is
        # outside the subset.
        raise _UnsupportedSchemaPattern
    if char in "[.^$*+?{":
        raise _UnsupportedSchemaPattern
    return "other", [char], index + 1


def _repetition_bounds(source: str, index: int) -> tuple[int, int, int]:
    """Parse a ``{n}`` or ``{n,m}`` quantifier. Returns ``(low, high, next)``."""
    close = source.find("}", index)
    if close == -1:
        raise _UnsupportedSchemaPattern
    spec = source[index + 1 : close]
    low_text, separator, high_text = spec.partition(",")
    if not low_text.isdigit():
        raise _UnsupportedSchemaPattern
    low = int(low_text)
    if not separator:
        high = low
    elif high_text.isdigit():
        high = int(high_text)
    else:
        # `{n,}` is unbounded, and an unbounded repetition of anything but a
        # digit run has no principled sample set.
        raise _UnsupportedSchemaPattern
    if high < low:
        raise _UnsupportedSchemaPattern
    return low, high, close + 1


def _expand_piece(source: str, index: int) -> tuple[list[str], int]:
    """Parse one atom plus its optional quantifier."""
    kind, samples, index = _expand_atom(source, index)
    if index >= len(source):
        return samples, index
    quantifier = source[index]
    if quantifier == "*":
        # Unbounded from zero. Sampling it would be possible, but every vault
        # identifier space seen so far is `+` or bounded, so refusing keeps the
        # subset to shapes that are actually exercised.
        raise _UnsupportedSchemaPattern
    if quantifier == "?":
        return _cap_samples(["", *samples]), index + 1
    if quantifier == "+":
        if kind == "digit":
            return (
                _cap_samples(
                    run for length in _UNBOUNDED_RUN_LENGTHS for run in _digit_runs(length)
                ),
                index + 1,
            )
        return _cap_samples([*samples, *_interleaved_product(samples, samples)]), index + 1
    if quantifier == "{":
        low, high, index = _repetition_bounds(source, index)
        high = min(high, low + _MAX_BOUNDED_RUN_SPREAD)
        if kind == "digit":
            return (
                _cap_samples(run for length in range(low, high + 1) for run in _digit_runs(length)),
                index,
            )
        if high > _MAX_GROUP_REPETITION:
            raise _UnsupportedSchemaPattern
        expanded: list[str] = []
        for count in range(low, high + 1):
            repeated = [""]
            for _ in range(count):
                repeated = _interleaved_product(repeated, samples)
            expanded.extend(repeated)
        return _cap_samples(expanded), index
    return samples, index


def _interleaved_product(prefixes: list[str], suffixes: list[str]) -> list[str]:
    """Concatenate two sample sets so the cap truncates both sides evenly.

    A plain nested loop is prefix-major, so the ceiling keeps every suffix of
    the first few prefixes and no later prefix at all. On an identifier space
    with two unbounded runs that drops every long *leading* run while keeping
    the long trailing ones, and a regex bounded on the leading run then
    measures clean -- the one shape this check exists to report, missed in the
    one direction that matters.

    The order here emits the two axes first: every prefix paired with the
    first suffix, then every suffix paired with the first prefix. That costs
    ``len(prefixes) + len(suffixes) - 1`` of the ceiling and buys the property
    the ceiling otherwise takes away -- **every** sample of each side survives
    truncation, so no run length is dropped from an axis entirely. The
    interior combinations then fill diagonally, by the larger of the two
    indices, so what the ceiling does cut is cut evenly.

    A purely diagonal walk is not enough on its own: it emits ``2d + 1``
    samples at depth ``d``, so a 48-sample ceiling reaches depth 6 of an
    11-sample axis and the longest runs never appear on either side.
    """
    if not prefixes or not suffixes:
        return []
    ordered: list[str] = [prefix + suffixes[0] for prefix in prefixes]
    ordered.extend(prefixes[0] + suffix for suffix in suffixes[1:])
    for depth in range(1, max(len(prefixes), len(suffixes))):
        if depth < len(suffixes):
            for i in range(1, min(depth + 1, len(prefixes))):
                ordered.append(prefixes[i] + suffixes[depth])
        if depth < len(prefixes):
            for j in range(1, min(depth, len(suffixes))):
                ordered.append(prefixes[depth] + suffixes[j])
    return _cap_samples(ordered)


def _expand_sequence(source: str, index: int) -> tuple[list[str], int]:
    """Parse a concatenation, stopping at ``|`` or a closing paren."""
    accumulated = [""]
    while index < len(source) and source[index] not in "|)":
        piece, index = _expand_piece(source, index)
        accumulated = _interleaved_product(accumulated, piece)
    return accumulated, index


def _expand_alternation(source: str, index: int) -> tuple[list[str], int]:
    """Parse one or more ``|``-separated sequences."""
    branches, index = _expand_sequence(source, index)
    while index < len(source) and source[index] == "|":
        alternative, index = _expand_sequence(source, index + 1)
        branches = _cap_samples([*branches, *alternative])
    return branches, index


def _sample_identifiers_from_schema_pattern(pattern: str) -> list[str] | None:
    r"""Sample identifiers a tier3 ``pattern`` constraint admits, or ``None``.

    General regex-language inclusion is not decidable by any procedure worth
    running at config load, so this expands a deliberately narrow subset and
    refuses everything else. ``None`` means "not measured" -- never "matches
    nothing".

    Supported: a fully anchored ``^...$`` pattern built from literal
    characters -- including an escaped punctuation literal such as ``\-`` or
    ``\.`` -- plus ``\d``, groups (``(...)`` and ``(?:...)``), alternation,
    and the quantifiers ``{n}``, ``{n,m}``, ``+`` and ``?``.

    Refused: unanchored patterns, and any pattern whose anchors are per-branch
    rather than around the whole (``^A$|^B$``); character classes, ``.``,
    ``\w``, ``\s``, and every other class escape; ``*``, open-ended ``{n,}``,
    backreferences, lookaround, and repetition of a group beyond a small
    bound.

    The result is a sample, not the id space: it is sized to cross the width
    boundaries where a mention regex tends to stop short, not to enumerate
    every identifier. A regex that misses an identifier no sample names goes
    unreported, which is why the caller warns rather than rejects.
    """
    if len(pattern) < 3 or not pattern.startswith("^") or not pattern.endswith("$"):
        return None
    body = pattern[1:-1]
    try:
        samples, index = _expand_alternation(body, 0)
    except _UnsupportedSchemaPattern, IndexError:
        return None
    if index != len(body):
        return None
    return [sample for sample in samples if sample] or None


def _matches_as_whole_identifier(compiled: re.Pattern, identifier: str) -> bool:
    """True when the regex yields ``identifier`` itself as a matched literal.

    The inference engine runs ``finditer`` over a document body and feeds each
    match's span to the resolver as the identifier. A partial match therefore
    does not resolve the identifier it was found inside -- it resolves a
    different, truncated one -- so covering an identifier means matching all
    of it.

    The identifier is padded before matching because the engine meets it
    surrounded by prose, and a regex may say so: a ``(?<=\\s)`` lookbehind
    matches every real mention and none of a bare identifier, which without
    the padding would report a working pattern as spanning nothing on every
    load. One space on each side is enough for the assertions that occur --
    word boundaries and lookarounds over whitespace behave as they do
    mid-body.

    The padding cannot make a broken pattern look sound, because the span
    still has to equal the identifier. A regex that *consumes* its context
    rather than asserting it -- a leading ``\\s`` instead of a lookbehind --
    yields a span carrying the space, which is not the identifier: this
    reports it, and so does the engine, whose resolver would look up an
    identifier with a leading space and find nothing. The two shapes read
    alike and behave oppositely, which is why only the asserting one is
    described here as cured.
    """
    probe = f" {identifier} "
    return any(match.group(0) == identifier for match in compiled.finditer(probe))


def _id_space_warnings_for_pattern(pattern: dict, metadata_schemas: dict[str, dict]) -> list[str]:
    """Measure one identifier_mention pattern against its target's id space."""
    regex = pattern.get("regex")
    target_doc_type = pattern.get("target_doc_type")
    target_tier3 = pattern.get("target_tier3")
    if not isinstance(regex, str) or not isinstance(target_doc_type, str):
        return []
    if not isinstance(target_tier3, dict):
        return []
    schema = metadata_schemas.get(target_doc_type)
    if not isinstance(schema, dict):
        logger.debug(
            "identifier_mention pattern %r: target doc_type %r declares no "
            "metadata_schema, so its identifier space is undeclared and unmeasured",
            regex,
            target_doc_type,
        )
        return []
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return []
    try:
        compiled_mention = re.compile(regex)
    except re.error:
        # A regex that will not compile breaks the engine outright and is a
        # different defect; measuring its reach would not describe it.
        return []

    warnings: list[str] = []
    for key, template in target_tier3.items():
        if template != _WHOLE_MATCH_TEMPLATE:
            logger.debug(
                "identifier_mention pattern %r: tier3 key %r uses template %r, "
                "which derives the identifier from the match rather than being "
                "the match; the comparison is undefined and is not measured",
                regex,
                key,
                template,
            )
            continue
        constraint = properties.get(key)
        if not isinstance(constraint, dict):
            continue
        schema_pattern = constraint.get("pattern")
        if not isinstance(schema_pattern, str):
            continue
        samples = _sample_identifiers_from_schema_pattern(schema_pattern)
        if samples is None:
            logger.debug(
                "identifier_mention pattern %r: schema pattern %r for tier3 key "
                "%r is outside the sampled subset and is not measured",
                regex,
                schema_pattern,
                key,
            )
            continue
        try:
            compiled_schema = re.compile(schema_pattern)
        except re.error:
            continue
        # Discard anything the schema would not actually accept, so a bug in
        # the sampler can only under-report, never invent a divergence.
        admitted = [s for s in samples if compiled_schema.fullmatch(s)]
        missed = [s for s in admitted if not _matches_as_whole_identifier(compiled_mention, s)]
        if not missed:
            continue
        shown = ", ".join(repr(s) for s in missed[:3])
        if len(missed) > 3:
            shown += f" (and {len(missed) - 3} more sampled)"
        warnings.append(
            f"identifier_mention pattern {regex!r} does not span the identifier "
            f"space its target doc_type {target_doc_type!r} declares for tier3 "
            f"key {key!r}: the schema pattern {schema_pattern!r} admits {shown}, "
            f"none of which the regex matches as a whole identifier. Mentions "
            f"of those identifiers create no edge, which is indistinguishable "
            f"from a document that cites none."
        )
    return warnings


def identifier_mention_id_space_warnings(
    edge_inference: dict,
    doc_types: "Iterable[DocTypeEntry]",
) -> list[str]:
    """Warn where a mention regex no longer reaches its target's id space.

    An ``identifier_mention`` pattern declares a regex matched against
    document bodies and a ``target_tier3`` filter that resolves the matched
    literal. Which identifiers that filter can resolve is declared elsewhere
    -- in the target ``doc_type``'s ``metadata_schema``. Nothing joins the
    two, and a divergence is silent in both directions: a mention the regex
    cannot match produces no edge, and an absent edge is the correct result
    for a document citing nothing, so no return value, error, or status check
    tells them apart.

    The check is deliberately narrow and refuses rather than guesses. It
    measures a pattern only where every hop below holds, and is silent
    otherwise -- which is most vaults, and is not a defect:

    * the tier3 template is exactly ``{id}``, so the matched literal *is* the
      value looked up. A template that derives the value from the match has no
      inverse, so there is no way to ask which mentions would produce a given
      identifier;
    * the pattern names a ``target_doc_type`` the vault declares, and that
      doc_type declares a ``metadata_schema`` constraining the named key with
      a ``pattern``;
    * that pattern falls inside the subset
      :func:`_sample_identifiers_from_schema_pattern` expands.

    Because the comparison runs over a sample, silence is not proof: a regex
    may still miss an identifier nothing sampled. Warnings only -- callers log
    them. Rejecting would be wrong on both paths rather than just at load: a
    vault may legitimately scope a mention regex more narrowly than its id
    space, and a heuristic that refused a write would block a correct
    configuration while naming no defect its author could repair.
    """
    warnings: list[str] = []
    metadata_schemas = {
        doc_type.value: doc_type.metadata_schema
        for doc_type in doc_types
        if isinstance(doc_type.metadata_schema, dict)
    }
    for pattern in enabled_identifier_mention_patterns(edge_inference):
        warnings.extend(_id_space_warnings_for_pattern(pattern, metadata_schemas))
    return warnings


class VaultIdentity(BaseModel):
    id: VaultIdStr = Field(description="Vault identifier. Unique within the CAS installation.")
    name: str = Field(description="Human-readable display name for this vault.")
    description: str | None = Field(
        default=None,
        description=(
            "Optional free-text description of this vault's purpose, "
            "surfaced in vault-listing UIs (e.g., the CAS Application "
            "dashboard). Null or absent when not set."
        ),
    )
    owner: str = Field(description="User or team that owns this vault.")
    storage_root: str = Field(
        description=(
            "Root directory for source files managed by this vault. "
            "Absolute path under the server's vault root. Must be outside "
            "cloud-synced directories."
        )
    )
    brain_root: str = Field(
        description=(
            "Directory holding this vault's local runtime artifacts (e.g. "
            "the timing log). Absolute path under the server's vault root. "
            "Must be outside cloud-synced directories."
        )
    )
    visibility: str = Field(description="Access scope for this vault.")
    timezone: str = Field(
        default="UTC",
        description=(
            "IANA timezone name (e.g., 'America/Chicago') used to derive "
            "document_date from source_modified_at when no filename or "
            "caller-supplied date is available. Defaults to UTC."
        ),
    )


#: The scope key of a document that carries no doc_type. It names no
#: doc_type a vault can declare, so it matches only unscoped lifecycle
#: entries -- unlike `None`, which asks a `TransitionTable` for the vault as
#: a whole and so matches every entry (CAS-ADR-054).
UNTYPED_DOCUMENT_SCOPE = ""


def document_scope(doc_type: str | None) -> str:
    """The key a document's lifecycle questions are resolved against.

    Every per-document query on a `TransitionTable` passes this rather than
    the raw doc_type, so a typeless document is held to the entries that
    apply to every doc_type instead of being read as the whole vault.
    """
    return doc_type if doc_type is not None else UNTYPED_DOCUMENT_SCOPE


def _distinct_doc_types(value: list[str]) -> list[str]:
    """Refuse a scope that lists a doc_type twice, as the schema's `uniqueItems` does."""
    if len(set(value)) != len(value):
        duplicates = sorted({v for v in value if value.count(v) > 1})
        raise ValueError(f"doc_types lists a duplicate doc_type: {', '.join(duplicates)}")
    return value


#: A lifecycle entry's doc_type scope: a list with no repeated doc_type.
DocTypeScope = Annotated[list[str], AfterValidator(_distinct_doc_types)]


class LifecycleTransition(BaseModel):
    from_state: str = Field(
        description=("Source state. Use '(new)' for the initial ingestion transition.")
    )
    action: str = Field(
        description=(
            "The action that triggers this transition. Base actions: "
            "ingest, supersede, complete, archive, reactivate."
        )
    )
    to_state: str = Field(
        description=(
            "Target state after the transition. Always a real state: "
            "'(new)' is the ingestion pseudo-state and no transition may "
            "land in it."
        )
    )
    semantics: str | None = Field(
        default=None,
        description=(
            "What this transition means. Key distinction: supersede means "
            "a newer version exists (supersedes edge created); complete "
            "means work is done but no replacement was needed."
        ),
    )
    creates_edge: str | None = Field(
        default=None,
        description=(
            "If this transition automatically creates a graph edge, the "
            "edge_type value. The supersede action creates a 'supersedes' "
            "edge from the new version to the old."
        ),
    )
    doc_types: DocTypeScope | None = Field(
        default=None,
        min_length=1,
        description=(
            "The doc_types this transition applies to. Omitted or null "
            "applies it to every doc_type in the vault, so it may connect "
            "only states that are themselves unscoped. Listed, only a "
            "document of a listed doc_type may take it; each entry must "
            "name a doc_type the vault declares, and the list must lie "
            "within the scope of both states the transition connects. The "
            "'(new)' ingestion transition may not carry it, and the state "
            "it lands in must be unscoped, so that every doc_type can be "
            "ingested."
        ),
    )

    def applies_to(self, doc_type: str | None) -> bool:
        """Whether a document of `doc_type` may take this transition.

        `None` asks for the vault as a whole, which every transition
        belongs to, so the vault-wide queries of `TransitionTable` read
        the union of every doc_type's rows.
        """
        return doc_type is None or self.doc_types is None or doc_type in self.doc_types


#: Lifecycle states that satisfy depends_on preconditions when a state
#: leaves `satisfies_dependency` unset (BH-033, BH-034). Domain-specific
#: states are excluded by default (BH-036); a vault opts one in by
#: declaring `satisfies_dependency: true` on the state.
DEFAULT_DEPENDENCY_SATISFYING_STATES = frozenset({"active", "completed"})

#: The terminal state a document's chain head rests in once its live
#: version has moved to another vault (CAS-ADR-050). Named here because
#: the lifecycle validator constrains it by name: unlike every other
#: state a vault declares, this one's meaning is the engine's, so a
#: configuration may not give it a way out. Reactivating it would restore
#: a live head alongside the one the relocation created, which is the
#: condition the relocation resolved.
RELOCATED_STATE = "relocated"

#: The one action permitted to land a document in `RELOCATED_STATE`, and
#: permitted to land it nowhere else. Named alongside the state because
#: the two are reserved to each other: the relocation pointer is required
#: on this action and refused on every other, so a second way into the
#: state, or this action landing anywhere else, would separate the state
#: from the pointer that gives it meaning.
RELOCATION_ACTION = "relocate"

#: The base lifecycle vocabulary a `base_states_required` configuration
#: must keep declared (see `LifecycleConfig`).
BASE_LIFECYCLE_STATES = frozenset({"active", "completed", "archived", RELOCATED_STATE})
BASE_LIFECYCLE_ACTIONS = frozenset(
    {"ingest", "supersede", "complete", "archive", "reactivate", RELOCATION_ACTION}
)

#: The `(new)` pseudo-state: sanctioned as the source of the ingestion
#: transition and nowhere else. It is not a state a document occupies, so
#: no transition may land in it.
INGESTION_PSEUDO_STATE = "(new)"

#: What `render_state_set` reports when the set is empty. A neutral
#: placeholder rather than a state name: the empty set means the vault's
#: configuration permits nothing here, and naming a state the vault may
#: not permit would misreport the precondition.
EMPTY_STATE_SET_RENDERING = "(none)"


def render_state_set(states: Iterable[str]) -> str:
    """Render a set of lifecycle states for a caller-facing precondition.

    Every surface that reports "the states this vault permits" -- the
    dependency-precondition payload and the lifecycle error messages --
    renders through here, so the ordering, the separator, and the
    empty-set answer are one decision rather than one per call site.
    Sorted rather than in declaration order, so the same set always reads
    the same way.
    """
    return " or ".join(sorted(states)) or EMPTY_STATE_SET_RENDERING


class LifecycleState(BaseModel):
    value: str = Field(description="Machine identifier for the lifecycle state.")
    label: str = Field(description="Human-readable display name.")
    description: str | None = Field(
        default=None,
        description=(
            "Semantics of this state. For base states: active (in the "
            "system), completed (work done, no replacement), archived "
            "(long-term storage; includes documents superseded by newer "
            "versions), relocated (the document's live version moved to "
            "another vault; terminal, and no transition may leave it, only the "
            "relocate action may land a document there and it may land "
            "nowhere else, and it may not satisfy a dependency)."
        ),
    )
    is_terminal: bool = Field(
        default=False,
        description=(
            "Whether this state represents an end state from which no "
            "further transitions are expected under normal operation. "
            "Archived is terminal by default but reactivation is permitted "
            "as an exceptional case. Relocated must declare it true, and "
            "unlike archived it permits no way out at all; it is also the "
            "one state the engine reserves, so only the relocate action "
            "may land a document there, that action may land one nowhere "
            "else, and it may not satisfy a dependency."
        ),
    )
    satisfies_dependency: bool | None = Field(
        default=None,
        description=(
            "Whether documents in this state satisfy inbound depends_on "
            "preconditions. Omitted or null defers to the engine default: "
            "active and completed satisfy, every other state does not. Set "
            "true to let a domain-specific state satisfy dependencies, or "
            "false to exclude a base state."
        ),
    )
    doc_types: DocTypeScope | None = Field(
        default=None,
        min_length=1,
        description=(
            "The doc_types this state applies to. Omitted or null applies "
            "it to every doc_type in the vault. Listed, only a document of "
            "a listed doc_type may hold it; each entry must name a doc_type "
            "the vault declares."
        ),
    )


class LifecycleConfig(BaseModel):
    states: list[LifecycleState] = Field(
        description=(
            "All lifecycle states available in this vault, including the "
            "base set and any domain-specific additions."
        )
    )
    transitions: list[LifecycleTransition] = Field(
        description=(
            "Valid state transitions. SAGE enforces transition validity; "
            "the orchestration layer determines when to trigger transitions."
        )
    )
    base_states_required: bool = Field(
        default=True,
        description=(
            "When true (the default), the configuration must declare the "
            "base states (active, completed, archived, relocated) and use "
            "each base action (ingest, supersede, complete, archive, "
            "reactivate, relocate) in at least one transition; a "
            "configuration missing any of them fails validation. An "
            "existing on-disk configuration loads with a warning instead, "
            "so the vault stays reachable for repair. Domain-specific "
            "states and transitions extend this base. Set false only for a "
            "configuration that replaces the base lifecycle entirely."
        ),
    )

    def dependency_satisfying_states(self) -> frozenset[str]:
        """The states whose documents satisfy depends_on preconditions.

        A state joins the set when it declares `satisfies_dependency: true`,
        or when it leaves the field unset and the engine default includes
        it. Derived from the declared states rather than restated as a
        literal, so a vault that opts a domain state in — or a base state
        out — is read correctly.
        """
        return frozenset(
            state.value
            for state in self.states
            if state.satisfies_dependency is True
            or (
                state.satisfies_dependency is None
                and state.value in DEFAULT_DEPENDENCY_SATISFYING_STATES
            )
        )

    def supersession_surviving_states(self) -> frozenset[str]:
        """The declared states a supersession does not leave a document in.

        The complement, over the declared states, of the set
        `TransitionTable.landing_states("supersede")` reports: a document
        holding one of those states was retired by a supersession, and a
        document holding any other was not. Callers that must choose
        among several documents carrying one identifier — the newest
        version and the versions it replaced — use this to prefer the
        ones still standing.

        Derived from the transitions rather than restated as a literal,
        so it reads a vault that lands ingest outside the base
        lifecycle's choice, or retires a document into a state of its
        own, correctly. Computed here rather than on the transition
        table because the declared states live on this model and the
        table is built from the transitions alone.
        """
        retired = {t.to_state for t in self.transitions if t.action == "supersede"}
        return frozenset(state.value for state in self.states) - retired

    def displaced_states(self, doc_type: str | None = None) -> frozenset[str]:
        """The states that mean a document of `doc_type` has been displaced.

        A document is displaced when something else now stands in its
        place: a newer version superseded it, landing it in one of the
        states a `supersede` transition reaches for its doc_type, or its
        live version moved to another vault, leaving it `relocated`
        (CAS-ADR-050). Finished is not displaced: a completed document,
        or one resting in any state no supersession reaches, still stands
        in good standing. Search ranks displaced documents below the rest
        so a chain's head outranks the versions it replaced.

        Derived from the transitions rather than restated as a literal, and
        read per doc_type (CAS-ADR-054): a supersession scoped to one
        doc_type displaces only that doc_type, so another doc_type resting
        in the same state is not displaced by it. `None` asks for the vault
        as a whole, the union across every doc_type; a per-document read
        passes `document_scope(doc_type)`, so a document with no doc_type is
        held to the supersessions every doc_type shares. `relocated` is named
        because its meaning is the engine's rather than the vault's, and it
        joins the set only where the vault declares it.

        Not `supersession_surviving_states`, which is vault-wide and
        answers which versions of an identifier to prefer, nor
        `terminal_states`, which answers whether anyone is expected to act
        on a document: a terminal state no supersession lands in is not
        displaced.
        """
        superseded = {
            t.to_state
            for t in self.transitions
            if t.action == "supersede" and t.applies_to(doc_type)
        }
        declared = {state.value for state in self.states}
        return frozenset(superseded | ({RELOCATED_STATE} & declared))

    def displacement(self) -> Displacement:
        """``displaced_states`` for every doc_type at once, as a search takes it.

        A search ranks documents of many doc_types in one pass, so it needs the
        per-doc_type reading rather than the vault-wide union, under which a
        document resting in a state that displaces only another doc_type would
        be ranked last.
        """
        shared = self.displaced_states(document_scope(None))
        named = {
            doc_type
            for t in self.transitions
            if t.action == "supersede"
            for doc_type in t.doc_types or ()
        }
        return Displacement(
            states=shared,
            scoped=frozenset(
                (doc_type, state)
                for doc_type in named
                for state in self.displaced_states(doc_type) - shared
            ),
        )

    def state_scope(self, value: str) -> list[str] | None:
        """The doc_types the state `value` is scoped to, or None if it applies to all.

        An undeclared state reads as unscoped: scope constrains the states a
        vault declares, and the loader reports an undeclared one elsewhere.
        """
        return next((state.doc_types for state in self.states if state.value == value), None)

    def terminal_states(self) -> frozenset[str]:
        """The declared states from which no further transition is expected.

        A state joins the set by declaring `is_terminal: true`. Callers
        reporting an operator worklist use this to exclude documents no
        operator is expected to take up — a supersession's predecessor,
        say. It does not assert that nothing will touch such a document
        again: a terminal state need not be permanent, the base
        lifecycle permitting `archived → reactivate`.

        Derived from the declared states rather than restated as a
        literal, so a vault that marks a domain-specific state terminal
        — a filing that freezes a document, say — has it honoured
        without the reading code knowing the state exists.

        Not to be confused with `supersession_surviving_states`, which
        is derived from the transitions and answers a different
        question. The two are near-complements in the base lifecycle
        rather than equal — `{archived}` against `{active, completed}` —
        and they are independent, not opposed: a state may be declared
        terminal without any supersession landing in it, and a
        supersession may land in a state the vault declines to mark
        terminal. Read this one for "is anyone expected to act on it",
        the other for "was it retired by a newer version".
        """
        return frozenset(state.value for state in self.states if state.is_terminal)

    @model_validator(mode="after")
    def _validate_lifecycle_shape(self, info: ValidationInfo) -> "LifecycleConfig":
        """Reject configurations the lifecycle engine cannot honour.

        Three layers. Unconditionally, the ingestion pseudo-row must be
        well-formed — exactly one `(new)` row, its action `ingest`, and
        `ingest` appearing nowhere else — because the ingest landing
        state is read from that row and the action must never become
        user-invocable. Also unconditionally, every transition endpoint
        must name a declared state, with `(new)` sanctioned as a source
        and never as a target: a transition into an undeclared state
        strands the document there, absent from the state list and from
        the dependency-satisfying set, with no valid action out. Also
        unconditionally, `relocated` is constrained by name where every
        other state's meaning is the vault's. It must be terminal and no
        transition may leave it, because a document reaches it when its
        live version moved to another vault and a way out would restore a
        second live head for the same document; only `relocate` may land
        a document there and `relocate` may land one nowhere else, since
        the relocation pointer is required on that action alone and a
        second way in would leave a document in the state naming nowhere;
        and it may not be declared dependency-satisfying, because nothing
        in this vault resolves across the boundary its document crossed.
        Also unconditionally, `doc_types` scoping must be coherent
        (CAS-ADR-054): a transition's scope lies within the scope of each
        state it connects, an unscoped transition counting as every
        doc_type, so no transition moves a document into a state its
        doc_type cannot hold; and the ingestion row carries no scope and
        lands in an unscoped state, so every doc_type can be ingested.
        Whether each listed doc_type is declared reads the
        `document_types` section and is `VaultConfig`'s to check. And no
        lifecycle may resolve to an empty dependency-satisfying set,
        which would fail every `depends_on` precondition permanently with
        nothing naming the configuration as the cause. When
        `base_states_required` is true, the base states must additionally
        be declared and each base action used by at least one transition:
        the promise the flag's description makes. Action presence, not
        exact rows, so extensions (extra supersede sources, a non-active
        landing state) stay legal.

        Separately from all of that, one condition is advised rather than
        refused: an ingest landing state that no `supersede` transition
        leaves. A document freshly ingested there is not supersedable
        until it is transitioned out, so version chains cannot be built
        against it — worth naming, but a shape the lifecycle vocabulary
        sanctions (CAS-ADR-047), and refusing it would make
        unconstructible through the write surfaces exactly what a
        configuration is entitled to declare. Advisories are logged in
        both modes and reject in neither.

        Strictness is contextual. Direct validation — the vault-create and
        update-config API paths — rejects a violating configuration, so a
        bad edit gets an interactive error while the vault keeps its
        previous configuration. A validation context of
        ``{"lifecycle_validation": "warn"}`` (passed by
        stored validation) logs each problem and loads anyway: rejecting
        an existing configuration would
        drop the vault from the registry, unreachable by the very
        surfaces that could repair it (see the retired-sections handling
        below for the same lenient-load posture, per CAS-ADR-046).
        """
        problems: list[str] = []
        advisories: list[str] = []
        declared_states = {state.value for state in self.states}
        new_rows = [t for t in self.transitions if t.from_state == "(new)"]
        if len(new_rows) != 1:
            problems.append(
                f"exactly one '(new)' ingestion transition must be declared; found {len(new_rows)}"
            )
        for row in new_rows:
            if row.action != "ingest":
                problems.append(
                    "the '(new)' ingestion transition must carry the action "
                    f"'ingest', not '{row.action}'"
                )
        supersede_sources = {t.from_state for t in self.transitions if t.action == "supersede"}
        for row in new_rows:
            # Guarded by the loop rather than indexing: with no `(new)`
            # row there is no landing state, and the missing row is
            # already reported above.
            if row.to_state not in supersede_sources:
                advisories.append(
                    f"the ingest landing state '{row.to_state}' permits no 'supersede' "
                    "transition, so a freshly ingested document cannot be superseded "
                    "until it is transitioned out of it: ingesting with a predecessor, "
                    "and version-chain edge inference, will refuse against it "
                    f"(supersede is permitted from: {render_state_set(supersede_sources)})"
                )
        for row in self.transitions:
            where = f"{row.from_state} -> {row.action} -> {row.to_state}"
            if row.from_state not in declared_states | {INGESTION_PSEUDO_STATE}:
                problems.append(
                    f"the transition '{where}' leaves '{row.from_state}', "
                    "which is not a declared lifecycle state"
                )
            if row.to_state == INGESTION_PSEUDO_STATE:
                problems.append(
                    f"the transition '{where}' lands in '{INGESTION_PSEUDO_STATE}', "
                    "the ingestion pseudo-state, which no document can occupy"
                )
            elif row.to_state not in declared_states:
                problems.append(
                    f"the transition '{where}' lands in '{row.to_state}', "
                    "which is not a declared lifecycle state"
                )
        relocated_exits = sorted(
            f"{t.from_state} -> {t.action} -> {t.to_state}"
            for t in self.transitions
            if t.from_state == RELOCATED_STATE
        )
        if relocated_exits:
            problems.append(
                f"no transition may leave '{RELOCATED_STATE}'; found: "
                f"{', '.join(relocated_exits)}. A document reaches that state "
                "when its live version moved to another vault, and a way out "
                "would restore a second live head for the same document"
            )
        # The entry side, and the reason it is checked at all: the engine
        # requires a relocation pointer on the transition that lands a
        # document in this state, so a second action reaching the same
        # state by another name would land one there carrying nothing --
        # the exact shape the state exists to rule out, and one with no
        # way out. The reservation runs both ways, as it does for
        # `ingest` and the ingestion pseudo-state: the action reaches
        # only this state, and this state is reached only by it.
        misnamed_entries = sorted(
            f"{t.from_state} -> {t.action} -> {t.to_state}"
            for t in self.transitions
            if t.to_state == RELOCATED_STATE and t.action != RELOCATION_ACTION
        )
        if misnamed_entries:
            problems.append(
                f"only the action '{RELOCATION_ACTION}' may land a document in "
                f"'{RELOCATED_STATE}'; found: {', '.join(misnamed_entries)}. The "
                "relocation pointer is required on that action alone, so another "
                "way in would leave a document in the state naming nowhere"
            )
        stray_relocate = sorted(
            f"{t.from_state} -> {t.action} -> {t.to_state}"
            for t in self.transitions
            if t.action == RELOCATION_ACTION and t.to_state != RELOCATED_STATE
        )
        if stray_relocate:
            problems.append(
                f"the action '{RELOCATION_ACTION}' may land only in "
                f"'{RELOCATED_STATE}'; found: {', '.join(stray_relocate)}. "
                "Landing it elsewhere would stamp a relocation pointer onto a "
                "document that has not relocated, and may still be reactivated"
            )
        for state in self.states:
            if state.value != RELOCATED_STATE:
                continue
            if not state.is_terminal:
                problems.append(
                    f"the state '{RELOCATED_STATE}' must declare is_terminal: "
                    "true; no transition may leave it, so a document that "
                    "reaches it would otherwise sit on an operator worklist "
                    "with nothing anyone can do about it"
                )
            if state.satisfies_dependency:
                problems.append(
                    f"the state '{RELOCATED_STATE}' may not declare "
                    "satisfies_dependency: true; its document's live version is "
                    "in another vault, and nothing in this one resolves across "
                    "that boundary, so a dependency on it can never be met here"
                )
        stray_ingest = sorted(
            t.from_state
            for t in self.transitions
            if t.action == "ingest" and t.from_state != "(new)"
        )
        if stray_ingest:
            problems.append(
                "the action 'ingest' is reserved for the '(new)' ingestion "
                f"transition; found it on from_state(s): {', '.join(stray_ingest)}"
            )
        state_scopes = {state.value: state.doc_types for state in self.states}
        for row in new_rows:
            if row.doc_types is not None:
                problems.append(
                    "the '(new)' ingestion transition may not declare doc_types: it is "
                    "the single ingest row for every doc_type the vault declares"
                )
            landing_scope = state_scopes.get(row.to_state)
            if landing_scope is not None:
                problems.append(
                    f"the ingest landing state '{row.to_state}' is scoped to doc_type(s) "
                    f"{', '.join(sorted(landing_scope))}, so a document of any other "
                    "doc_type could not be ingested; the landing state must apply to "
                    "every doc_type"
                )
        for row in self.transitions:
            if row.from_state == INGESTION_PSEUDO_STATE:
                continue
            where = f"{row.from_state} -> {row.action} -> {row.to_state}"
            for endpoint in dict.fromkeys((row.from_state, row.to_state)):
                endpoint_scope = state_scopes.get(endpoint)
                if endpoint_scope is None:
                    continue
                if row.doc_types is None:
                    outside = "every doc_type"
                else:
                    stray = sorted(set(row.doc_types) - set(endpoint_scope))
                    if not stray:
                        continue
                    outside = f"doc_type(s) {', '.join(stray)}"
                problems.append(
                    f"the transition '{where}' applies to {outside} outside the scope of "
                    f"the state '{endpoint}' ({', '.join(sorted(endpoint_scope))}); a "
                    "transition may not move a document into or out of a state its "
                    "doc_type cannot hold"
                )
        if self.base_states_required:
            missing_states = BASE_LIFECYCLE_STATES - declared_states
            if missing_states:
                problems.append(
                    "base_states_required lifecycle is missing base state(s): "
                    f"{', '.join(sorted(missing_states))}"
                )
            used_actions = {t.action for t in self.transitions}
            missing_actions = BASE_LIFECYCLE_ACTIONS - used_actions
            if missing_actions:
                problems.append(
                    "base_states_required lifecycle has no transition using base "
                    f"action(s): {', '.join(sorted(missing_actions))}"
                )
        if not self.dependency_satisfying_states():
            problems.append(
                "no declared lifecycle state satisfies depends_on preconditions: "
                "every state either sets satisfies_dependency: false or leaves it "
                "unset while not being one the engine defaults to "
                f"({', '.join(sorted(DEFAULT_DEPENDENCY_SATISFYING_STATES))}). Every "
                "depends_on precondition would fail permanently; declare "
                "satisfies_dependency: true on at least one state"
            )
        for advisory in advisories:
            logger.warning("lifecycle configuration advisory: %s", advisory)
        if problems:
            mode = (info.context or {}).get("lifecycle_validation", "strict")
            if mode == "warn":
                for problem in problems:
                    logger.warning(
                        "lifecycle configuration loaded leniently: %s "
                        "(repair via update_vault_config)",
                        problem,
                    )
            else:
                raise ValueError("; ".join(problems))
        return self


class VaultAbstractionConfig(BaseModel):
    """Per-vault abstraction config (CAS-ADR-030).

    Carries the vault-scope opt-in (`enabled`) and the selected-evidence
    token-budget tuning. Provider and model identification moved to stack
    scope (see `StackAbstractionConfig`).
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Whether to generate semantic abstracts during ingestion. If false, "
            "ingestion completes with pipeline_status 'abstraction_skipped'. If true "
            "and the LLM fails at runtime, pipeline_status is 'failed' (strict "
            "quality gate)."
        ),
    )
    hybrid_description: bool = Field(
        default=False,
        description=(
            "Inactive-by-default hybrid description composition and "
            "recording-only quality checks. Enable only after companion "
            "publication contract alignment; does not promote withholding "
            "classes."
        ),
    )
    withholding_classes: list[
        Literal["unsupported_identifier", "bounded_structure", "range_role"]
    ] = Field(
        default_factory=list,
        max_length=3,
        description=(
            "Only classes registered against accepted calibration may be "
            "selected; unregistered, stale or hybrid-disabled selection fails "
            "validation. No classes are initially promoted."
        ),
    )

    @model_validator(mode="after")
    def publication_classes(self) -> "VaultAbstractionConfig":
        from sage.abstraction_policy import validate_promotions

        if self.withholding_classes and not self.hybrid_description:
            raise ValueError("withholding requires hybrid description")
        validate_promotions(self.withholding_classes)
        return self

    max_abstract_tokens: int = Field(
        default=1500,
        ge=50,
        description=(
            "Legacy tuning remains accepted. Bounded abstraction clamps the effective "
            "output allowance to 1500 tokens and warns for larger legacy values."
        ),
    )
    base_abstract_tokens: int = Field(
        default=150,
        ge=0,
        description=(
            "Target allowance, not a minimum output length. Legacy values over 1500 "
            "remain accepted with a warning and an effective clamp."
        ),
    )
    tokens_per_word: float = Field(
        default=0.02,
        ge=0,
        description=(
            "Target tokens per selected authored word. Legacy scales over 1 remain "
            "accepted with a warning and an effective clamp; this is not full-source "
            "density."
        ),
    )
    tokens_per_breadth: float = Field(
        default=12,
        ge=0,
        le=100,
        description="Target tokens per represented region/field pair, at most 32 pairs.",
    )
    max_input_tokens: int = Field(
        default=16384,
        ge=1,
        le=32768,
        description=(
            "Per-call complete protected prompt ceiling; conservative UTF-8 byte "
            "token upper bounds."
        ),
    )
    max_generation_calls: int = Field(
        default=3,
        ge=1,
        le=3,
        description=(
            "Source-scope provider calls including startup probes; retained across "
            "retries and recovery."
        ),
    )
    max_total_input_tokens: int = Field(
        default=49152, ge=1, le=98304, description="Cumulative complete prompt token allowance."
    )
    max_total_output_tokens: int = Field(
        default=4500,
        ge=1,
        le=4500,
        description="Cumulative reserved output tokens, including startup probes.",
    )

    max_attempts: int = Field(
        default=3,
        ge=1,
        description=(
            "Maximum number of attempts the abstraction worker makes for a queued "
            "document before stamping pipeline_status 'failed'. Applies only to "
            "queued work (concurrent ingest, reabstract, recompute, startup "
            "recovery); the synchronous wait-for-pipeline path remains fail-fast. The "
            "first attempt counts toward this total, so max_attempts=3 means one "
            "initial try plus two retries."
        ),
    )
    retry_backoff_base_seconds: float = Field(
        default=1.0,
        ge=0,
        description=(
            "Base delay in seconds for the abstraction worker's exponential retry "
            "backoff. The delay before retry k (1-indexed) is "
            "min(retry_backoff_base_seconds * 2**(k-1), retry_backoff_max_seconds)."
        ),
    )
    retry_backoff_max_seconds: float = Field(
        default=30.0,
        ge=0,
        description=(
            "Upper bound in seconds on the abstraction worker's retry backoff delay, "
            "capping the exponential growth so a poison document cannot stall the "
            "queue indefinitely."
        ),
    )

    @model_validator(mode="after")
    def warn_legacy_sizing(self) -> "VaultAbstractionConfig":
        if (
            self.max_abstract_tokens > 1500
            or self.base_abstract_tokens > 1500
            or self.tokens_per_word > 1
        ):
            logger.warning(
                "legacy abstraction sizing exceeds shared bounds; bounded evidence uses "
                "effective clamps"
            )
        return self


class StackAbstractionConfig(BaseModel):
    """Stack-wide abstraction config (CAS-ADR-030).

    Loaded once at SAGE process startup before any vault is registered.
    Carries the provider dispatch key and the model identifier passed to
    the provider's factory. Co-located with the resource boundary because
    the local MLX provider is enforced as a process-wide singleton.
    """

    provider: Literal["local-mlx", "anthropic", "foundry", "stub"] = Field(
        default="local-mlx",
        description=(
            "Abstraction provider dispatch key (Abstraction Provider Evaluation Framework "
            "§3.6, re-anchored at stack scope by CAS-ADR-030). 'local-mlx' loads the local "
            "MLX provider (Qwen3) with the model identifier from the 'model' field. "
            "'anthropic' loads the hosted Claude provider with the model identifier from "
            "the 'model' field. 'foundry' loads the same hosted Claude models through a "
            "Microsoft Foundry resource, authorized by the workload's managed identity; it "
            "is available in the cloud profile only. 'stub' loads the stub provider "
            "(test/disabled stacks)."
        ),
    )
    model: str | None = Field(
        default=None,
        description=(
            "LLM model identifier for abstract generation, passed to the provider's "
            "factory. Required when provider is 'local-mlx', 'anthropic' or 'foundry' "
            "(startup fails loudly if null): a local model identifier for 'local-mlx', a "
            "Claude model identifier for 'anthropic', the Foundry deployment name for "
            "'foundry'. Ignored when provider is 'stub'."
        ),
    )
    revision: CommitHashStr | None = Field(
        default=None,
        description=(
            "Full 40-character commit hash of the model repository the local "
            "MLX provider fetches its weights at. Required when provider is "
            "'local-mlx' and 'model' names a Hugging Face repository (startup "
            "fails loudly if null); a branch, tag or abbreviated hash is "
            "refused because it can move. Not consulted when 'model' names a "
            "local directory, which is loaded in place. In either case a model "
            "carrying Python files, or a config naming a model_file, is refused "
            "at load. Ignored by the other providers."
        ),
    )
    foundry_resource: str | None = Field(
        default=None,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}[a-zA-Z0-9]$",
        description=(
            "Name of the Microsoft Foundry resource that serves the model; the endpoint is "
            "derived from it. Required when provider is 'foundry' (startup fails loudly if "
            "null), and refused at startup with any other provider."
        ),
    )
    max_input_tokens: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Largest input in tokens one abstraction request may carry. Required when "
            "provider is 'foundry' (startup fails loudly if null), because Foundry reports "
            "no limit of its own, and refused at startup with any other provider. Set it no "
            "higher than the deployment's tokens-per-minute allowance: a larger request can "
            "never be admitted. Longer input is reduced to fit where the text may be "
            "shortened, and is otherwise recorded as a permanent failure."
        ),
    )
    opener_constraint: bool = Field(
        default=False,
        description=(
            "Whether the local MLX provider constrains decoding against the CAS-ADR-020 clause "
            "(f) type-restating opener, suppressing the tokens that would complete a classifying "
            "frame ('This document is a <doc_type>...') at exactly the positions the "
            "post-generation check flags. Consumed only by the local MLX provider: the constraint "
            "is a property of a sampling loop, and a hosted provider exposes none, so enabling it "
            "against a non-local provider fails loudly at startup rather than being silently "
            "ignored. Clause (f) coverage is therefore provider-dependent -- prevention is "
            "local-only, while detection and the bounded post-generation repair stay "
            "provider-neutral."
        ),
    )
    context_window: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Maximum prompt length in tokens for abstract generation, consumed only by the "
            "local MLX provider. Null (the default) leaves the provider on its own built-in "
            "window, so an unset field reproduces the provider's default behavior exactly. "
            "The field is local-provider-specific: a hosted provider derives its input "
            "limit from its own configured model, so setting this against a non-local "
            "provider fails loudly at startup rather than being silently ignored. A "
            "configured value larger than the loaded model's native window is reported at "
            "model load and clamped to the native window; the effective window is always "
            "the smaller of the two."
        ),
    )


class StackPostgresConfig(BaseModel):
    """Stack-wide Postgres connection parameters (CAS-ADR-042).

    Non-secret connection parameters for the Postgres storage engine the
    deployment profiles externalize durable state to. The password is read
    from the environment, never carried here. Consumed by the live storage
    binding (when ``storage_backend`` selects ``postgres``), the provisioning
    CLI, and the storage test harness.
    """

    model_config = {"extra": "forbid"}

    host: str | None = Field(
        default=None,
        description=(
            "Postgres server hostname. Null selects a local unix-domain "
            "socket connection (the on-box default: peer authentication, no "
            "password); a hostname or address selects a TCP connection (the "
            "hosted target)."
        ),
    )
    port: int = Field(
        default=5432,
        description=("Postgres server TCP port. Ignored for a unix-socket connection (host null)."),
    )
    database: str = Field(
        default="sage",
        description="Name of the database to connect to within the Postgres server.",
    )
    user: str | None = Field(
        default=None,
        description=(
            "Postgres role to connect as. Null defers to the operating-system "
            "user, which the local socket authenticates by peer."
        ),
    )
    sslmode: str | None = Field(
        default=None,
        description=(
            "libpq sslmode for the connection (for example 'require' for a "
            "managed hosted endpoint). Null leaves the libpq default and is "
            "typical for a local socket."
        ),
    )
    min_pool_size: int = Field(
        default=1,
        description="Minimum number of connections the async pool keeps open.",
    )
    max_pool_size: int = Field(
        default=10,
        description="Maximum number of connections the async pool will open.",
    )
    statement_timeout_seconds: int = Field(
        default=60,
        ge=1,
        le=2147483,
        description=(
            "Upper bound, in seconds, on any one SQL statement issued on the "
            "per-vault connection pools that request handling and background "
            "pipeline work share. A statement that runs longer is cancelled "
            "and its request or task fails. Schema provisioning, "
            "content-store optimize, vault migration rewrites and "
            "unique-index builds lift the bound for their own statements."
        ),
    )
    extensions: list[str] = Field(
        default_factory=lambda: ["vector", "pgstattuple"],
        description=(
            "Postgres extensions the schema bootstrap enables in the target "
            "database. 'vector' (pgvector) is required for the content store's "
            "embedding column; 'pgstattuple' backs bloat measurement. "
            "'pg_repack' is documented for the local runtime but kept out of "
            "this default because managed and containerized targets may not "
            "carry it."
        ),
    )


class StackDocumentStoreConfig(BaseModel):
    """Coordinates for the cloud document-store vault-source binding (CAS-ADR-043).

    Non-secret SharePoint / Microsoft Graph coordinates the document-store
    binding addresses when ``vault_source_backend`` selects ``document_store``:
    the single site that hosts the vault tree, the document library (drive)
    within it, and the folder under that library the vault tree is rooted at.
    Authentication is the workload's managed identity under an application
    permission scoped to this one site (least privilege); no secret is carried
    here. Consumed by the live vault-source binding and its Graph client.
    """

    model_config = {"extra": "forbid"}

    site_id: str | None = Field(
        default=None,
        description=(
            "Microsoft Graph site identifier of the single SharePoint site "
            "that hosts the vault tree. The application permission is scoped to "
            "this one site (least privilege), never a tenant-wide grant. "
            "Required when 'vault_source_backend' is 'document_store'."
        ),
    )
    drive_id: str | None = Field(
        default=None,
        description=(
            "Microsoft Graph drive identifier of the document library within "
            "the site that holds the vault tree. Required when "
            "'vault_source_backend' is 'document_store'."
        ),
    )
    root_path: str = Field(
        default="vaults",
        description=(
            "Folder path within the document library the vault tree is rooted at. "
            "Empty selects the library root."
        ),
    )
    graph_scope: str = Field(
        default="https://graph.microsoft.com/.default",
        description=(
            "OAuth scope the managed-identity credential requests when minting "
            "the Microsoft Graph access token. The '.default' scope grants the "
            "application permissions already consented for the workload's "
            "identity."
        ),
    )


class StackAuthConfig(BaseModel):
    """Stack-wide OAuth resource-server configuration (CAS-ADR-042).

    Binds the SAGE process as an OAuth resource server: it carries the
    issuer and audience a bearer token is validated against and the
    scope/role an accepted token must carry. Present and ``enabled`` only
    where the deployment authenticates its callers; the on-box default
    leaves it absent, so that deployment runs with no auth. A deployment
    fronted by an external identity provider populates it. The delegated
    user identity is carried by the caller's bearer token; the process
    never authenticates as a service principal.

    Non-secret directory coordinates only (tenant, audience, issuer); the
    token-signing keys are fetched from the issuer's published JWKS
    endpoint at runtime, never carried here.
    """

    model_config = {"extra": "forbid"}

    enabled: bool = Field(
        default=False,
        description=(
            "Master switch. When false (the default) the process "
            "authenticates no one. When true it validates a bearer token on "
            "every request to a protected surface against the issuer and "
            "audience below."
        ),
    )
    tenant_id: str | None = Field(
        default=None,
        description=(
            "Identity-provider tenant identifier. Derives the default issuer "
            "and JWKS endpoint when those are not set explicitly. Required "
            "when 'enabled' is true and 'issuer'/'jwks_uri' are not both given."
        ),
    )
    audience: str | None = Field(
        default=None,
        description=(
            "Expected token audience -- the resource server's application ID "
            "URI (for example 'api://<app-id>'). A token whose 'aud' claim "
            "does not equal this value is rejected. Required when 'enabled' "
            "is true."
        ),
    )
    issuer: str | None = Field(
        default=None,
        description=(
            "Expected token issuer. When null it is derived from 'tenant_id' "
            "as 'https://login.microsoftonline.com/<tenant_id>/v2.0'. A token "
            "whose 'iss' claim does not equal the resolved issuer is rejected."
        ),
    )
    jwks_uri: str | None = Field(
        default=None,
        description=(
            "Endpoint publishing the issuer's token-signing public keys. When "
            "null it is derived from 'tenant_id' as "
            "'https://login.microsoftonline.com/<tenant_id>/discovery/v2.0/keys'. "
            "Signing keys are fetched and cached from here at runtime."
        ),
    )
    required_scopes: list[str] = Field(
        default_factory=lambda: ["Sage.Access"],
        description=(
            "Delegated scopes (the token's space-delimited 'scp' claim) of "
            "which an accepted token must carry at least one. The delegated "
            "scope is the authorization unit for every surface uniformly; a "
            "token carrying neither a required scope nor a required role is "
            "rejected as insufficiently authorized."
        ),
    )
    required_roles: list[str] = Field(
        default_factory=lambda: ["Sage.ReadWrite"],
        description=(
            "Application roles (the token's 'roles' claim) of which an "
            "accepted token may instead carry at least one -- the app-only "
            "complement to 'required_scopes'. An accepted role authorizes "
            "reads and writes alike, on every surface. An empty list disables "
            "role-based acceptance."
        ),
    )
    client_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Names for the client applications a token may be issued to, "
            "keyed by client id (the token's 'azp' claim, or 'appid' on a v1 "
            "token). A write records the name as its client; a client id with "
            "no entry is recorded as the id itself. Attribution only: no "
            "request is admitted or refused on its client."
        ),
    )
    resource_metadata_url: str | None = Field(
        default=None,
        description=(
            "Optional protected-resource-metadata URL advertised in the "
            "'WWW-Authenticate' challenge so a client can discover how to "
            "obtain a token. When null the challenge omits the pointer; the "
            "metadata document itself is served by the edge facade, not by "
            "this process."
        ),
    )

    def resolved_issuer(self) -> str | None:
        """Issuer to validate against: the explicit value, else derived from tenant."""
        if self.issuer is not None:
            return self.issuer
        if self.tenant_id is not None:
            return f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"
        return None

    def resolved_jwks_uri(self) -> str | None:
        """JWKS endpoint: the explicit value, else derived from tenant."""
        if self.jwks_uri is not None:
            return self.jwks_uri
        if self.tenant_id is not None:
            return f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"
        return None


class StackTransferConfig(BaseModel):
    """Caller-local transfer channel coordinates (CAS-ADR-042).

    When the server cannot see the calling client's filesystem, the
    path-bearing tools mint short-lived one-time tokens and return structured
    recipes; the caller's environment moves the bytes against the token-gated
    transfer endpoints. This block carries what minting needs: the externally
    reachable base URL the recipe embeds, and the token lifetime. Deployments
    that never mint recipes (every co-located deployment) omit the block.
    """

    model_config = {"extra": "forbid"}

    public_base_url: str | None = Field(
        default=None,
        description=(
            "Externally reachable base URL of this deployment's edge (for "
            "example 'https://sage.example.org'), prepended verbatim to the "
            "transfer endpoint paths in minted recipes. Null (the default) "
            "disables minting: a deployment whose profile requires recipes "
            "fails loud at mint time rather than emitting a URL that cannot "
            "work."
        ),
    )
    token_ttl_seconds: int = Field(
        default=900,
        ge=1,
        description=(
            "Lifetime of a minted transfer token, covering the whole exchange "
            "(mint, byte delivery, completion). Short-lived, and the default "
            "is set by what bounds it: a token is single-use, direction- and "
            "vault-scoped and size-capped, so the window governs staging "
            "retention rather than guessability, and it is wide enough that a "
            "caller stalled between recipe and byte delivery does not lose the "
            "transfer. A lapsed token is not "
            "resumable -- the sweep reclaims its staged bytes along with the "
            "entry -- so the remedy is to re-issue the originating call for a "
            "fresh recipe."
        ),
    )
    max_refused_deliveries: int = Field(
        default=3,
        ge=2,
        description=(
            "How many refused byte deliveries an upload token survives. A "
            "delivery the upload endpoint refuses -- a body over the transfer "
            "ceiling, bytes that do not match the token's bound digest, or a "
            "body abandoned mid-stream -- stages nothing and leaves the token "
            "retryable until this many have been refused; the refusal that "
            "reaches the limit reclaims the transfer. The bound caps what a "
            "holder of a disclosed token can cost the deployment at this many "
            "deliveries of up to the ceiling each. The floor of 2 keeps a "
            "caller's first wrong file recoverable on the same token. The "
            "limit is fixed on a token when it is minted."
        ),
    )


class SageCoreConfig(BaseModel):
    """Root configuration for the SAGE Core API process (CAS-ADR-030).

    Loaded once at process startup from `sage/config.yaml` before any vault
    is registered. Carries resources whose enforcement spans the whole
    SAGE process; per-vault configuration lives in `VaultConfig`.
    """

    profile: Literal["local", "cloud"] = Field(
        default="local",
        description=(
            "Deployment-profile marker (CAS-ADR-042). A deployment profile "
            "is the single stack-scope selection that co-binds the "
            "adapter-port implementations for one deployment target; the "
            "layer above the ports stays profile-invariant. The resolver "
            "assembles the profile's bindings once at stack startup: 'local' "
            "(the on-box, single-process deployment whose bindings read their "
            "secrets from the environment) or 'cloud' (the hosted, "
            "containerized deployment whose bindings resolve their secrets from "
            "the managed secret store via the workload's managed identity). An "
            "unrecognized value fails loud at startup."
        ),
    )
    storage_backend: Literal["postgres"] = Field(
        default="postgres",
        description=(
            "Durable-storage binding selector (CAS-ADR-042). 'postgres', the "
            "storage port's sole binding, binds the graph and content stores "
            "to the Postgres adapters configured by the 'postgres' block; "
            "each vault's rows live in a Postgres schema named by its vault "
            "id. The port contract remains satisfiable by a future binding "
            "regardless of how many bindings currently exist (the "
            "weakest-binding rule); a config still carrying a retired value "
            "fails loud at startup rather than silently degrading."
        ),
    )
    vault_source_backend: Literal["filesystem", "document_store"] = Field(
        default="filesystem",
        description=(
            "Vault-source-store binding selector (CAS-ADR-043). The "
            "vault-source store persists the source files retained from each "
            "ingest. 'filesystem' (the "
            "default) binds it to the local vault tree under the vault root: "
            "today's behavior, durable on the on-box target. 'document_store' "
            "selects the tenant-native external binding for a stateless "
            "deployment, where the local filesystem is ephemeral. The two "
            "bindings are independently selectable from either deployment "
            "profile (the co-variation test), so either environment can run "
            "against either store. Like the storage backend, flipping the key "
            "repoints the binding at restart and never moves data."
        ),
    )
    abstraction: StackAbstractionConfig = Field(
        default_factory=StackAbstractionConfig,
        description=(
            "Stack-wide abstraction provider configuration (CAS-ADR-030). "
            "The provider and model identifier are SAGE-process-wide "
            "because the local MLX provider is enforced as a singleton across "
            "the process; co-locating the config with the resource "
            "boundary avoids the layering contradiction where a per-vault "
            "field controls a stack-wide resource. Per-vault opt-in and "
            "token-budget tuning live in the vault config's abstraction "
            "block."
        ),
    )
    postgres: StackPostgresConfig = Field(
        default_factory=StackPostgresConfig,
        description=(
            "Connection parameters for the Postgres storage engine "
            "(CAS-ADR-042). Both deployment targets externalize durable graph "
            "and content state to a networked relational engine -- a local "
            "unix socket on the on-box target, a managed endpoint on the "
            "hosted target. Non-secret parameters only: the password is read "
            "from the environment (SAGE_PG_PASSWORD), never from this file. "
            "The block configures the async driver and connection pool the "
            "store adapters share and the idempotent schema bootstrap; it is "
            "consumed by the live storage binding, the provisioning CLI, and "
            "the storage test harness."
        ),
    )
    document_store: StackDocumentStoreConfig = Field(
        default_factory=StackDocumentStoreConfig,
        description=(
            "Coordinates for the cloud document-store vault-source binding "
            "(CAS-ADR-043). Consumed by the live vault-source binding when "
            "'vault_source_backend' selects 'document_store': the SharePoint "
            "site, document library, and root folder the vault tree is "
            "persisted to, addressed over Microsoft Graph under the workload's "
            "managed identity. Non-secret coordinates only; the binding "
            "authenticates with the managed identity and carries no secret. "
            "Ignored when the filesystem binding is selected."
        ),
    )
    auth: StackAuthConfig | None = Field(
        default=None,
        description=(
            "OAuth resource-server binding (CAS-ADR-042). Absent (the "
            "default) installs a pass-through validator -- the on-box "
            "deployment runs with no auth. Present and enabled, it binds the "
            "process as an OAuth resource server that validates an "
            "Entra-issued bearer token uniformly across the REST and MCP "
            "surfaces against the configured issuer and audience. Non-secret "
            "directory coordinates only; token-signing keys are fetched from "
            "the issuer's published JWKS endpoint at runtime. Resolved "
            "once at startup through the deployment profile's auth seam."
        ),
    )
    transfer: StackTransferConfig = Field(
        default_factory=StackTransferConfig,
        description=(
            "Caller-local transfer channel (CAS-ADR-042). When the server "
            "cannot see the calling client's filesystem, the path-bearing "
            "tools mint short-lived one-time tokens and return structured "
            "recipes; the caller's environment moves the bytes against the "
            "token-gated transfer endpoints. This block carries the "
            "coordinates minting needs. Deployments that never mint recipes "
            "(every co-located deployment) omit it."
        ),
    )


class RetrievalHealthConfig(BaseModel):
    assertions_file: str | None = Field(
        default=None,
        description=(
            "Path to a YAML file containing retrieval health assertions, "
            "relative to the vault's storage root and read through the "
            "vault-source store, as a document's source path is: from the "
            "local tree under the filesystem binding, and from the vault's "
            "document-store folder under the document-store binding. Each "
            "assertion specifies a query, an expected document ID, and a "
            "top-k threshold."
        ),
    )


class DocTypeEntry(BaseModel):
    value: str = Field(
        description=(
            "Machine identifier for the doc_type. Lowercase, "
            "underscore-separated. Used in metadata fields, filename "
            "extraction maps, and pipeline stage scoping."
        )
    )
    label: str = Field(description="Human-readable display name for this document type.")
    description: str | None = Field(
        default=None,
        description=("Brief description of what this document type represents in the domain."),
    )
    source_types: list[str] | None = Field(
        default=None,
        description=(
            "Optional constraint restricting this doc_type to files "
            "ingested via specific source adapters. When present, "
            "filename-based doc_type resolution skips this type for files "
            "whose adapter is not in the list. Omit for doc_types valid "
            "across all adapters."
        ),
    )
    metadata_schema: dict | None = Field(
        default=None,
        description=(
            "Optional JSON Schema (draft 2020-12) fragment validating the "
            "structure of `tier3_metadata` payloads for documents of this "
            "doc_type. When omitted, this doc_type does not accept "
            "`tier3_metadata` (ingest/update with non-null payload returns "
            "400 `tier3_schema_violation`). When present, payloads are "
            "validated at the SAGE API boundary on `ingest_document` and "
            "`update_metadata`. Two formats are enforced: `format: date` "
            "takes a full RFC 3339 calendar date, and `format: date-time` an "
            "RFC 3339 date-time with a timezone, leap seconds excepted; "
            "values are stored as written. Only a field whose `type` is "
            "string, or string and null, orders and ranges by them. Any other "
            "`format` is an annotation. A reference resolves only within the "
            "schema, to a resource it bundles, or to a published JSON Schema "
            "dialect. Nothing is retrieved, and a configuration with any other "
            "reference, or one that leads back to itself or to no valid schema, "
            "is refused with `vault_config_validation_error`. "
            "The fragment is not recursively "
            "validated by SAGE; SAGE assumes the author supplied valid "
            "JSON Schema. Tier 3 is per-doc_type structured metadata, "
            "distinct from Tier 2 (the doc_type vocabulary itself)."
        ),
    )
    unique_keys: list[str] | None = Field(
        default=None,
        description=(
            "Optional list of tier3_metadata field names whose values must be "
            "unique within this doc_type (CAS-ADR-031); each must name a "
            "property in `metadata_schema.properties`. Enforced atomically by "
            "the storage substrate on every write; a duplicate raises "
            "`tier3_unique_constraint_violation` (409). Every chain head holds "
            "its value, archived ones included; only a superseded predecessor "
            "is exempt. A declaration is enforced only over a clean portfolio "
            "(CAS-ADR-031 §5): adding one whose values already collide is "
            "refused with `tier3_unique_activation_blocked`, and while one is "
            "unenforced a write setting its field is refused with "
            "`tier3_unique_constraint_inactive`. Clean declarations are "
            "enforced from the config write, on vault load and by "
            "`migrate_vault`."
        ),
    )
    split_paragraphs: bool = Field(
        default=False,
        description=(
            "Store each paragraph of this doc_type's documents as a passage of "
            "its own, with its own embedding, instead of one passage per "
            "heading section. Use it where one section covers several subjects, "
            "such as diary entries or running notes. It costs one vector per "
            "paragraph, so a long document reaches its embedding allowance "
            "sooner, and a quoted phrase or an exclusion in a keyword query is "
            "met within one paragraph. What reads of a document or section "
            "return is unchanged, as are Excel passages. A blank line ends a "
            "paragraph, and Word and PowerPoint paragraphs count as they are. "
            "Paragraphs recognized in an image count too. Each row of a CSV "
            "file, and each record or top-level group of a JSON, YAML or TOML "
            "file, becomes a passage. Text read from a PDF marks no paragraphs, "
            "so it is split mainly where a page ends. The type a document has "
            "when it is processed decides. A later change to this setting or to "
            "the document's type leaves its passages as they are until "
            "`recompute_pipeline`, which needs a `reprocessing_decision` where "
            "the change alters how the document is split."
        ),
    )

    @model_validator(mode="after")
    def _validate_unique_keys_reference_metadata_schema(self) -> "DocTypeEntry":
        """Each `unique_keys` entry must name a property declared in
        `metadata_schema.properties`. A `unique_keys` declaration on a
        doc_type with no `metadata_schema` (or no matching property) is a
        configuration error — the constraint would target a field SAGE
        doesn't validate the shape of.
        """
        if not self.unique_keys:
            return self
        schema_props: set[str] = set()
        if self.metadata_schema is not None:
            props = self.metadata_schema.get("properties")
            if isinstance(props, dict):
                schema_props = set(props.keys())
        missing = [k for k in self.unique_keys if k not in schema_props]
        if missing:
            raise ValueError(
                f"doc_type '{self.value}' declares unique_keys {missing} that "
                f"are not properties of its metadata_schema "
                f"(declared properties: {sorted(schema_props) or 'none'})"
            )
        return self


class DocumentTypesConfig(BaseModel):
    doc_types: list[DocTypeEntry] = Field(
        description=(
            "The set of document type values valid in this vault. Each "
            "entry defines a classification in the vault's domain "
            "vocabulary."
        )
    )


class VaultConfig(BaseModel):
    """Root configuration for a SAGE vault."""

    vault: VaultIdentity = Field(description="Vault identity and storage configuration.")
    document_types: DocumentTypesConfig = Field(
        description="Document type definitions for this vault's domain vocabulary."
    )
    lifecycle: LifecycleConfig = Field(
        description="Lifecycle state machine configuration for this vault."
    )
    adapter_defaults: dict = Field(
        default_factory=dict,
        description=(
            "Per-adapter projection parameters, keyed by source type. Each entry is "
            "the vault-level base for that adapter; a per-request `config` "
            "deep-merges over it, request keys winning on collision. Adapter "
            "availability is not declared here: it is a process-wide capability fixed "
            "by the installed adapter implementations (CAS-ADR-046)."
        ),
    )
    metadata_extraction: dict = Field(description="Metadata extraction pipeline configuration.")
    edge_inference: dict = Field(description="Edge inference tier assignments and rules.")
    edge_type_registry: AuxiliaryRegistry = Field(
        default_factory=lambda: AuxiliaryRegistry(entries=[]),
        description="The vault's complete auxiliary edge definitions, including retired types.",
    )
    abstraction: VaultAbstractionConfig = Field(
        default_factory=VaultAbstractionConfig,
        description=(
            "Bounded authored-evidence abstraction. Provider placement remains process-wide."
        ),
    )
    retrieval_health: RetrievalHealthConfig | None = Field(
        default=None,
        description=(
            "Configuration for retrieval health smoke tests (verify_vault_retrieval operation)."
        ),
    )
    timing: TimingConfig = Field(
        default_factory=TimingConfig,
        description=(
            "Per-vault query-timing instrumentation configuration. Enables structured "
            "timing records on the storage, content, and retrieval layers, written to "
            "a per-vault rotating log file under brain_root."
        ),
    )

    _tier3_validators: dict[str, jsonschema.protocols.Validator] = PrivateAttr(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _refuse_retired_sections(cls, data: object, info: ValidationInfo) -> object:
        """Refuse a request that declares a retired section.

        A retired section configures nothing, so a caller declaring one would
        believe it had taken effect. A stored configuration is loaded instead,
        with the section ignored under the context
        ``{"retired_sections": "warn"}``.
        """
        if (info.context or {}).get("retired_sections", "strict") == "warn":
            return data
        present = retired_sections_in(data)
        if present:
            raise ValueError(
                "; ".join(f"'{path}' is retired: {_RETIRED_SECTIONS[path]}" for path in present)
            )
        return data

    @model_validator(mode="after")
    def _validate_adapter_defaults(self, info: ValidationInfo) -> "VaultConfig":
        """Reject adapter_defaults keys that name no source type, and values no adapter reads.

        The section is consulted by source-type lookup, so a key that does
        not name one is never read: a typo would otherwise configure
        nothing, silently and permanently. Rejecting at construction puts
        the error in front of whoever just wrote the value, rather than
        leaving a vault projecting at adapter defaults for reasons nobody
        can see (CAS-ADR-046). A parameter its adapter cannot use is rejected
        on the same ground, by that adapter's own check: the adapter refuses
        it at projection, so accepting it here would fail every later ingest
        of that format in the vault.

        Strictness follows the split in CAS-ADR-047: refused on the write
        paths, warned and loaded from a stored configuration under
        ``{"adapter_defaults_validation": "warn"}``. A value loaded that way
        is kept as stored. A parameter or dialect its adapter refuses is
        still refused, by name, by the projection that reads it; a key
        naming no source type, or an entry that is not a mapping, configures
        nothing, so that format projects at adapter defaults and the load
        warning is the only trace.
        """
        valid = {source_type.value for source_type in SourceType}
        problems: list[str] = []
        for key, value in self.adapter_defaults.items():
            if key not in valid:
                problems.append(
                    f"adapter_defaults.{key}: not a source type "
                    f"(expected one of {', '.join(sorted(valid))})"
                )
            elif not isinstance(value, dict):
                problems.append(
                    f"adapter_defaults.{key}: expected a parameter mapping, "
                    f"got {type(value).__name__}"
                )
            elif (adapter := _source_adapters().get(SourceType(key))) is not None:
                try:
                    adapter.check_config(value)
                except AdapterConfigError as exc:
                    problems.append(f"adapter_defaults.{key}.{exc.key}: {exc.expected}")
        if problems:
            if (info.context or {}).get("adapter_defaults_validation", "strict") == "warn":
                for problem in problems:
                    logger.warning(
                        "adapter_defaults loaded leniently: %s (repair via update_vault_config)",
                        problem,
                    )
            else:
                raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="after")
    def _validate_lifecycle_scopes(self, info: ValidationInfo) -> "VaultConfig":
        """Reject lifecycle `doc_types` entries naming no declared doc_type.

        A scope entry is matched against a document's doc_type, so one
        naming a type the vault does not declare can never match: a typo
        would narrow the state or transition to nothing without a word.
        The check reads two sections, which is why it lives here rather
        than on `LifecycleConfig`, and it follows that model's strictness
        split (CAS-ADR-047): refused on the write paths, warned and loaded
        from disk under ``{"lifecycle_validation": "warn"}``.
        """
        declared = self.valid_doc_type_values()
        problems: list[str] = []
        for state in self.lifecycle.states:
            stray = sorted(set(state.doc_types or ()) - declared)
            if stray:
                problems.append(
                    f"the lifecycle state '{state.value}' scopes to {', '.join(stray)}, "
                    "which is not a declared doc_type"
                )
        for row in self.lifecycle.transitions:
            stray = sorted(set(row.doc_types or ()) - declared)
            if stray:
                problems.append(
                    f"the transition '{row.from_state} -> {row.action} -> {row.to_state}' "
                    f"scopes to {', '.join(stray)}, which is not a declared doc_type"
                )
        if problems:
            if (info.context or {}).get("lifecycle_validation", "strict") == "warn":
                for problem in problems:
                    logger.warning(
                        "lifecycle configuration loaded leniently: %s "
                        "(repair via update_vault_config)",
                        problem,
                    )
            else:
                raise ValueError("; ".join(problems))
        return self

    def model_post_init(self, __context: object) -> None:  # noqa: D401
        """Build the tier3 validator cache on every construction.

        Called by Pydantic v2 after ``model_validate`` finishes. Keeps the
        cache symmetric across stored configurations and API requests.
        """
        self.build_tier3_validators()
        for warning in identifier_mention_pattern_warnings(self.edge_inference):
            logger.warning("vault '%s': %s", self.vault.id, warning)
        # Runs here rather than on a DocTypeEntry validator because the
        # relation spans two sections: the pattern lives in edge_inference and
        # the identifier space it must reach lives in a doc_type's
        # metadata_schema. This is the first scope where both are in hand.
        for warning in identifier_mention_id_space_warnings(
            self.edge_inference, self.document_types.doc_types
        ):
            logger.warning("vault '%s': %s", self.vault.id, warning)

    def valid_doc_type_values(self) -> set[str]:
        return {dt.value for dt in self.document_types.doc_types}

    def valid_lifecycle_status_values(self) -> set[str]:
        """Lifecycle states this vault declares.

        Lifecycle states are deliberately not a Python enum -- vaults
        extend the base set with domain-specific states -- so callers
        that need to recognize an out-of-vocabulary value have to ask
        the config rather than a type.
        """
        return {state.value for state in self.lifecycle.states}

    def edge_type_references(self) -> dict[str, list[str]]:
        """Locations that name an edge type in this declaration (CAS-ADR-063)."""
        references: dict[str, list[str]] = {}
        for index, transition in enumerate(self.lifecycle.transitions):
            if transition.creates_edge is not None:
                references.setdefault(transition.creates_edge, []).append(
                    f"lifecycle.transitions[{index}].creates_edge"
                )
        assignments = self.edge_inference.get("tier_assignments")
        if isinstance(assignments, list):
            for index, assignment in enumerate(assignments):
                if isinstance(assignment, dict) and isinstance(
                    name := assignment.get("edge_type"), str
                ):
                    references.setdefault(name, []).append(
                        f"edge_inference.tier_assignments[{index}].edge_type"
                    )
        return references

    def fingerprint(self) -> str:
        """Fingerprint of the effective configuration, as ``sha256:<hex>``.

        Covers every section, with defaults filled in, so one effective
        configuration has one fingerprint however it was spelled. It covers
        the whole configuration rather than the sections reads consult today:
        a curated list would be a second record of what reads depend on, and
        its drift would produce an unchanged fingerprint over changed rules,
        the one outcome the stamp exists to rule out (CAS-ADR-055).
        """
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()

    def build_tier3_validators(self) -> None:
        """Construct and cache a jsonschema Validator per doc_type that
        declared a metadata_schema. Called via ``model_post_init`` so a
        malformed metadata_schema surfaces at construction time rather
        than at the first ingest call. Each enforces the ``date`` and
        ``date-time`` formats; any other declared format is an annotation. A
        reference outside the schema is never retrieved: a request declaring
        one is refused by ``vault_management._validate_config``, and a stored
        one fails where a payload needs it.

        Raises jsonschema.SchemaError if any declared metadata_schema is not
        itself valid JSON Schema. ``vault_management._validate_config``
        catches and wraps the error
        with vault-config context.
        """
        self._tier3_validators.clear()
        for dt in self.document_types.doc_types:
            if dt.metadata_schema is None:
                continue
            # Validate the schema fragment itself before caching; otherwise
            # the SchemaError would not surface until the first validate()
            # call at ingest time.
            jsonschema.Draft202012Validator.check_schema(dt.metadata_schema)
            self._tier3_validators[dt.value] = jsonschema.Draft202012Validator(
                dt.metadata_schema, registry=REGISTRY, format_checker=FORMAT_CHECKER
            )

    def tier3_validator(self, doc_type: str) -> jsonschema.protocols.Validator | None:
        """Return the validator for a doc_type, or None if the doc_type has
        no metadata_schema declared. Callers in the ingestion and metadata
        services treat a None return as 'reject any tier3_metadata payload
        for this doc_type' (the strict no-loose-mode decision recorded in
        the implementation plan).
        """
        return self._tier3_validators.get(doc_type)


class TransitionTable:
    """Lookup structure for lifecycle state machine validation.

    Built from the vault's lifecycle transition list. Queryable by
    current_state to get valid actions, or by (current_state, action)
    to get the target state.
    """

    def __init__(self, transitions: list[LifecycleTransition]) -> None:
        # {from_state: [(action, to_state, creates_edge), ...]}
        self._table: dict[str, list[LifecycleTransition]] = {}
        self._all_actions: set[str] = set()
        self._ingest_landing: str | None = None
        for t in transitions:
            if t.from_state == "(new)":
                # Ingestion transition: not user-invocable, so it stays out
                # of the table and the action roster — but its target is
                # the landing state ingestion must honour. First row wins;
                # a validated config declares at most one.
                if t.action == "ingest" and self._ingest_landing is None:
                    self._ingest_landing = t.to_state
                continue
            self._table.setdefault(t.from_state, []).append(t)
            self._all_actions.add(t.action)

    def _rows(self, current_state: str, doc_type: str | None) -> list[LifecycleTransition]:
        return [t for t in self._table.get(current_state, []) if t.applies_to(doc_type)]

    def validate_transition(
        self, current_state: str, action: str, doc_type: str | None = None
    ) -> tuple[str, str | None] | None:
        """Return (to_state, creates_edge) if valid, None if invalid.

        Every query on the table takes an optional `doc_type`. Given one,
        only the rows that apply to that doc_type count (CAS-ADR-054);
        omitted, the table answers for the vault as a whole, the union of
        every doc_type's rows.
        """
        for t in self._rows(current_state, doc_type):
            if t.action == action:
                return (t.to_state, t.creates_edge)
        return None

    def get_valid_actions(self, current_state: str, doc_type: str | None = None) -> list[str]:
        """Return action names valid from current_state (BH-012, BH-013)."""
        return [t.action for t in self._rows(current_state, doc_type)]

    def states_allowing(self, action: str, doc_type: str | None = None) -> list[str]:
        """Return the states from which `action` is a valid transition.

        The inverse of `get_valid_actions`. A caller rejecting a document
        whose state does not permit an action uses this to report which
        states would, so the precondition is derived from the vault's
        configuration rather than restated as a literal. Sorted, for a
        stable error payload. `(new)` never appears: those rows are
        dropped on construction, so the result contains only states a
        document can actually occupy.
        """
        return sorted(
            from_state
            for from_state, transitions in self._table.items()
            if any(t.action == action and t.applies_to(doc_type) for t in transitions)
        )

    def landing_states(self, action: str, doc_type: str | None = None) -> set[str]:
        """Return the states `action` can leave a document in.

        The dual of `states_allowing`: that reports the states an action
        may be taken from, this reports the states it arrives in. A
        document already holding one of these has nothing left to
        transition for that action. Derived from the table rather than
        enumerated, so a vault that lands an action somewhere other than
        the base lifecycle's choice is read correctly.
        """
        return {
            t.to_state
            for transitions in self._table.values()
            for t in transitions
            if t.action == action and t.applies_to(doc_type)
        }

    def is_known_action(self, action: str, doc_type: str | None = None) -> bool:
        """True if action appears anywhere in the transition table.

        Unknown actions get 400; known-but-invalid-from-state get 409. An
        action scoped away from `doc_type` is unknown to that doc_type.
        """
        return action in self.known_actions(doc_type)

    def known_actions(self, doc_type: str | None = None) -> list[str]:
        """Every caller-invocable action the table declares, sorted.

        The whole roster, as distinct from `get_valid_actions`, which
        narrows it to one state. A refusal of an action the table has
        never heard of reports this, because no state's subset would
        contain the answer. The ingestion transition is excluded on the
        same grounds it is excluded from the table itself: it is not
        user-invocable, so offering it would name an action that refuses
        from every state. Given a `doc_type`, the roster is that doc_type's.
        """
        if doc_type is None:
            return sorted(self._all_actions)
        return sorted(
            {
                t.action
                for transitions in self._table.values()
                for t in transitions
                if t.applies_to(doc_type)
            }
        )

    def ingest_landing_state(self) -> str:
        """The state a newly ingested document lands in.

        Read from the configured `(new) -> ingest` row, so a vault that
        declares a non-active landing state gets it. Reading the row does
        not make it invocable: `ingest` stays outside `is_known_action`
        and `(new)` outside `states_allowing`. A validated configuration
        always carries exactly one such row; a table built without one
        has no defined landing state, and silently substituting one could
        strand documents in a state the vault never declared, so the
        error surfaces here rather than in the stored data.
        """
        if self._ingest_landing is None:
            raise ValueError(
                "the lifecycle declares no '(new)' ingest transition, so the "
                "ingest landing state is undefined; repair via update_vault_config"
            )
        return self._ingest_landing


#: Sections a vault configuration may still carry from before the model
#: dropped them, keyed by dotted path from the configuration root. Pydantic
#: ignores unknown keys, so a stale section in a stored configuration is inert
#: rather than fatal -- deliberately, since vault configurations live outside
#: the repository and are cleaned operationally after the code change deploys,
#: and a loader that rejected one would make the vault silently unavailable in
#: the meantime (CAS-ADR-046). The warning is what keeps "inert" from meaning
#: "invisible": it names the vault whose config still needs migrating. A
#: request declaring one is refused instead (``VaultConfig``).
_RETIRED_SECTIONS: dict[str, str] = {
    "source_adapters": (
        "adapter availability is process-wide capability, not vault "
        "configuration; move any per-adapter projection parameters to "
        "`adapter_defaults` keyed by source type"
    ),
    "access_control_defaults": (
        "SAGE keeps no per-document editors; admission is one group gate "
        "(CAS-ADR-044) and write identity is taken from the request "
        "(CAS-ADR-056), so remove the section"
    ),
    "vault.members": (
        "SAGE keeps no vault member roles; admission is one group gate "
        "(CAS-ADR-044) and write identity is taken from the request "
        "(CAS-ADR-056), so remove the field"
    ),
}


def retired_sections_in(raw: object) -> list[str]:
    """Return the retired section paths a raw vault config carries, in table order.

    A section whose value is null is not carried: a null configures nothing,
    and a configuration written back from a model that still declared the
    field records each unset section as an explicit null.
    """
    if not isinstance(raw, dict):
        return []
    present = []
    for path in _RETIRED_SECTIONS:
        node: object = raw
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            if node is not None:
                present.append(path)
    return present


def without_null_retired_sections(raw: dict) -> dict:
    """Return a copy of ``raw`` with every null-valued retired section removed.

    A null retired section configures nothing (:func:`retired_sections_in`), so
    a write path drops it rather than persisting a placeholder for a field the
    model no longer declares.
    """
    cleaned = copy.deepcopy(raw)
    for path in _RETIRED_SECTIONS:
        *parents, leaf = path.split(".")
        node: object = cleaned
        for part in parents:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict) and leaf in node and node[leaf] is None:
            del node[leaf]
    return cleaned


def build_transition_table(config: VaultConfig) -> TransitionTable:
    """Build the transition lookup table from a loaded vault config."""
    return TransitionTable(config.lifecycle.transitions)


_SAGE_CORE_CONFIG_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1] / "docs" / "fs" / "sage" / "sage_core_config.schema.json"
)


def load_sage_core_config(config_path: Path) -> SageCoreConfig:
    """Load and validate the SAGE Core API stack config from a YAML file.

    Validates the raw dict against `docs/fs/sage/sage_core_config.schema.json`
    before constructing the Pydantic model, so a misnamed key or unexpected
    type surfaces against the formal substrate (CAS-ADR-008) rather than as
    a less-actionable Pydantic error. Returns the constructed `SageCoreConfig`.
    """
    import json as _json

    with open(config_path) as f:
        raw = yaml.safe_load(f) or {}
    schema = _json.loads(_SAGE_CORE_CONFIG_SCHEMA_PATH.read_text())
    jsonschema.validate(raw, schema)
    return SageCoreConfig.model_validate(raw)
