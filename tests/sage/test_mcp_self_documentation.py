"""SAGE MCP self-documentation conformance.

Asserts that the MCP tool surface documents valid vocabulary, payload
shapes, and response-size characteristics directly via tool signatures
and docstrings, so callers do not have to learn by erroring. Anchored
in the field-use report.

Each criterion in the ticket maps to one or more tests below. The tests
prefer structural assertions (set-equality against source-of-truth
enums, JSON-parseable example blocks) over substring searches; where
substring checks are used, they are paired with structural checks so
a docstring that contains the right keyword without the right shape
still fails.
"""

from __future__ import annotations

import inspect
import re
from typing import Annotated, Any, Final, get_args, get_origin

import pytest

from sage.config import DEFAULT_DEPENDENCY_SATISFYING_STATES, StackTransferConfig
from sage.mcp_server import (
    create_edges,
    get_filename_metadata,
    get_vault_config,
    ingest_document,
    list_directory,
    mcp,
    recompute_abstract,
    recompute_pipeline,
    search,
    update_lifecycles,
    update_metadata,
)
from sage.models.enums import (
    TERMINAL_PIPELINE_STATUSES,
    CatalogSortBy,
    PipelineStatus,
    RationaleKind,
    ResponseMode,
    RetrievalMode,
    SortOrder,
    TraversalDirection,
)
from sage.models.schemas import (
    CreateVaultRequest,
    ExportProjectionRequest,
    OptimizeContentStoreRequest,
    ReabstractRequest,
    SourceDriftAcceptanceRequest,
    SourceFileIntegrityRequest,
    SourceFileRestoreRequest,
    UpdateVaultConfigRequest,
)
from sage.sage_api_tools import (
    _INGEST_METADATA_KEYS,
    _SEARCH_FILTER_KEYS,
    STAGING_EDGE_ACTIONS,
)
from sage.services.retrieval import DEFAULT_MCP_INLINE_BUDGET_BYTES
from tests.helpers.adapter_claims import ENABLEMENT_CLAIM_MARKERS
from tests.helpers.published_tool import (
    parameter_descriptions,
    published_text,
    published_tool,
    published_tools_on,
    tool_name_of,
)

#: How the inline budget is spelled on the tool surface. Derived, so that
#: recalibrating the budget either carries the docstrings with it or
#: reddens the gates below -- rather than leaving them pinning a figure
#: no surface states any more, which is what a literal here did.
_BUDGET_FIGURE = f"{DEFAULT_MCP_INLINE_BUDGET_BYTES:,} bytes"

# CAS-ADR-029 v4 plural-noun collapse: the pre-CAS-ADR-029 singleton tools
# (create_edge, update_lifecycle, bulk_update_lifecycle, bulk_update_metadata)
# folded into create_edges / update_lifecycles / update_metadata, which take
# items: list[dict] instead of flat per-call arguments. The tests below
# that introspected the flat singleton signature (edge_type / rationale_kind
# at the top level) no longer have a meaningful target — those fields now
# live inside each items[] entry's per-item schema. Tests that examined
# docstring content still apply against the consolidated tools where the
# semantic content was preserved.
bulk_update_lifecycle = update_lifecycles
bulk_update_metadata = update_metadata
update_lifecycle = update_lifecycles
create_edge = create_edges

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _annotation_of(fn: Any, param_name: str) -> Any:
    """Return the type annotation of ``param_name`` on ``fn``."""
    return inspect.signature(fn).parameters[param_name].annotation


def _annotation_includes(annotation: Any, target: type) -> bool:
    """True when ``annotation`` is ``target`` or ``target | None`` (any Union containing target)."""
    if annotation is target:
        return True
    origin = get_origin(annotation)
    if origin is None:
        return False
    return target in get_args(annotation)


def _docstring(fn: Any) -> str:
    """Return what a client is shown of ``fn``'s tool (or raise if empty).

    The published description plus the parameter descriptions, rendered as a
    trailing ``Args:`` block: a caller is told what either carries, and
    nothing a client truncates away. See ``tests.helpers.published_tool``.
    """
    doc = published_text(tool_name_of(fn))
    assert doc, f"{fn.__name__} publishes no description"
    return doc


# ---------------------------------------------------------------------------
# Criterion 1 — Schema-level enums on tool signatures
# ---------------------------------------------------------------------------


def test_link_edge_type_per_item_field_accepts_vault_defined_strings():
    """The per-item schema accepts string names without a built-in enum."""
    items = published_tool("create_edges").parameters["properties"]["items"]["items"]
    edge_type = items["properties"]["edge_type"]
    assert edge_type["type"] == "string"
    assert "enum" not in edge_type


def test_link_rationale_kind_per_item_field_is_enum():
    """T1.2 — ``BulkLinkItem.rationale_kind`` must carry
    ``RationaleKind | None``.

    The provenance kind is a closed vocabulary. The field is nullable.
    """
    from sage.models.schemas import BulkLinkItem

    ann = BulkLinkItem.model_fields["rationale_kind"].annotation
    assert _annotation_includes(ann, RationaleKind), (
        f"BulkLinkItem.rationale_kind annotation is {ann!r}; expected "
        "RationaleKind | None. Callers currently see this as a free-form "
        "optional string at the MCP boundary."
    )


def test_discover_mode_signature_is_enum():
    """T1.4 — search.mode must be typed against the RetrievalMode StrEnum.

    The concern is that a caller picking the mode value out of the tool
    schema sees the closed vocabulary rather than a free-form string, so
    a plain ``str`` annotation fails here.

    The optional form carries the same vocabulary and is the accepted
    shape: mode is resolvable from a catalog-only target, which means the
    tool has to be able to tell an unsupplied mode from a supplied one,
    and a Python default cannot express that. An ``Annotated`` wrapper is
    unwrapped first rather than rejected, since it carries the published
    parameter description and leaves the vocabulary underneath intact.
    """
    ann = _annotation_of(search, "mode")
    if get_origin(ann) is Annotated:
        ann = get_args(ann)[0]
    assert ann in (RetrievalMode, RetrievalMode | None), (
        f"search.mode annotation is {ann!r}; expected RetrievalMode or "
        "RetrievalMode | None. Callers picking the mode value from the "
        "tool schema would otherwise see a free-form string."
    )


def test_discover_mode_parameter_description_states_the_resolution():
    """The published schema carries the resolution rule on the parameter.

    The docstring prose already states it, but a caller reading the tool
    schema alone sees a nullable enum defaulting to null with nothing
    saying what null resolves to.

    Asserted against the rendered property rather than the annotation
    that feeds it, which is the same subject the tripwire test reads.
    The annotation is an input to publication, not evidence of it: a
    schema builder that ignored ``Annotated`` metadata would leave the
    property bare while every assertion over the signature still passed,
    and that builder lives in the MCP dependency rather than in this
    repo, so it can change under a version move without a line of this
    codebase changing.

    Both halves of the rule are asserted, for the same reason the
    docstring gate asserts both: publishing the convenience without the
    refusal documents a surface that does not exist.
    """
    tool = mcp._tool_manager.get_tool("search")  # noqa: SLF001
    description = tool.parameters.get("properties", {}).get("mode", {}).get("description", "")
    assert description, (
        "the published search.mode property carries no description; a "
        "caller reading the schema cannot tell what an omitted mode does."
    )
    assert "resolves to" in description, (
        "the published mode description must say that a catalog-only "
        f"target resolves the mode; got {description!r}"
    )
    assert "mode_parameter_mismatch" in description, (
        "the published mode description must say that an explicitly "
        f"supplied non-catalog mode is still refused; got {description!r}"
    )


def test_discover_docstring_states_mode_resolution_for_catalog_only_targets():
    """Both halves of the mode-resolution rule must be documented.

    The convenience half alone would leave a caller who names a mode
    explicitly surprised by a refusal the docstring never mentioned, and
    the refusal half alone would leave the working short call
    undiscoverable. Each catalog-only target block is checked
    separately, since documenting one and not the other is the drift
    this guards.
    """
    doc = _docstring(search)
    for section in ("Edge enumeration:", "Facet enumeration:"):
        start = doc.index(section)
        block = doc[start : start + 400]
        assert "omitting ``mode``" in block, (
            f"the {section!r} block must say that a call omitting mode "
            "resolves to catalog on its own."
        )
        assert "still refused" in block, (
            f"the {section!r} block must say that naming a non-catalog "
            "mode explicitly is still refused."
        )


def test_set_lifecycle_action_docstring_points_at_vault_config():
    """T1.3 — ``update_lifecycles`` docstring must reference the
    vault-config-defined action vocabulary and direct callers at
    ``get_vault_config`` for the authoritative list.

    Post-CAS-ADR-029: the tool is ``update_lifecycles`` (collapsed plural-
    noun); the underlying authority pointer is ``get_vault_config``.

    Anti-coincidental-pass: the docstring must mention BOTH ``vault
    config`` (closure source) and ``get_vault_config`` (the
    discovery tool). Mentioning one without the other fails.
    """
    doc = _docstring(update_lifecycles)
    assert "vault config" in doc.lower(), (
        "update_lifecycles docstring must reference 'vault config' as "
        "the authoritative source of the action vocabulary."
    )
    assert "get_vault_config" in doc, (
        "update_lifecycles docstring must point callers at "
        "``get_vault_config`` for the authoritative action list."
    )


def test_adapter_docstrings_do_not_claim_vault_config_enablement():
    """No tool docstring conditions adapter availability on vault config.

    Adapter resolution is a lookup in the process-wide registry built by
    ``build_source_adapter_registry``; vault configuration declares no
    adapters at all. A docstring that says a source type must be
    *enabled* sends a caller diagnosing ``adapter_not_found`` to a config file
    that cannot affect it.

    Covers the two tools that raise the error and ``get_vault_config``,
    which is where a caller goes to look the answer up -- the pointer surface
    misdirects just as effectively as the error surface.
    """
    for tool in (ingest_document, get_filename_metadata, get_vault_config):
        doc = _docstring(tool)
        for marker in ENABLEMENT_CLAIM_MARKERS:
            assert marker not in doc, (
                f"{tool.__name__} docstring conditions adapter availability on "
                f"vault configuration ({marker!r}), which adapter resolution "
                "never consults."
            )


def test_adapter_error_tools_still_document_adapter_not_found():
    """The two tools that can raise ``adapter_not_found`` still name it.

    Anti-coincidental-pass partner to the test above: absence of the
    misleading wording is necessary but not sufficient, since deleting the
    error-mode entry outright would also remove the marker. Keeping the
    presence assertion separate means a deletion fails here rather than
    passing there.
    """
    for tool in (ingest_document, get_filename_metadata):
        assert "adapter_not_found" in _docstring(tool), (
            f"{tool.__name__} docstring must document ``adapter_not_found`` as an error mode."
        )


def test_ingest_document_documents_the_nested_metadata_shape():
    """``ingest_document`` names every recognized metadata key and the nesting.

    A caller who has to learn the shape by erroring is the failure this
    gate exists to prevent, and metadata is the field most often spelled
    at the wrong level. Structural rather than substring-only: the
    docstring must name the *set* of keys the guard recognizes, so a key
    added to ``_INGEST_METADATA_KEYS`` without a docs update fails here
    instead of silently becoming undocumented.
    """
    doc = _docstring(ingest_document)
    undocumented = [key for key in _INGEST_METADATA_KEYS if f"``{key}``" not in doc]
    assert not undocumented, (
        f"ingest_document docstring must name every recognized metadata key; "
        f"missing: {undocumented}"
    )
    assert "misplaced_metadata" in doc, (
        "ingest_document docstring must document ``misplaced_metadata`` as an error mode."
    )
    # The worked example, not just the prose claim.
    assert 'metadata={"title"' in doc, (
        "ingest_document docstring must show the nested metadata call shape."
    )


def test_search_documents_the_nested_filters_shape():
    """``search`` names every protected filter key and the nesting.

    The read-side counterpart of the ingest metadata gate, and the one
    with the quieter failure: a metadata key at the wrong level yields a
    mis-titled document, while a filter key at the wrong level yields
    plausible rows that were never filtered. Structural rather than
    substring-only: a key added to ``RetrievalFilters`` -- and so to
    ``_SEARCH_FILTER_KEYS`` -- without a docs update fails here instead
    of silently becoming undocumented.
    """
    doc = _docstring(search)
    undocumented = [key for key in _SEARCH_FILTER_KEYS if f"``{key}``" not in doc]
    assert not undocumented, (
        f"search docstring must name every protected filter key; missing: {undocumented}"
    )
    assert "misplaced_filters" in doc, (
        "search docstring must document ``misplaced_filters`` as an error mode."
    )
    # The worked example, not just the prose claim.
    assert 'filters={"doc_type"' in doc, "search docstring must show the nested filters call shape."


def test_ingest_document_documents_source_type_inference():
    """``ingest_document`` states that ``source_type`` may be omitted.

    The parameter is optional and inferred from the file extension; a
    docstring that presents it as mandatory sends callers to pass a value
    they do not need, which is the paper cut this documents away.
    """
    doc = _docstring(ingest_document)
    assert "inferred" in doc, (
        "ingest_document docstring must state that source_type is inferred when omitted."
    )
    assert "``.md``" in doc or ".md" in doc, (
        "ingest_document docstring must give a concrete inferred extension."
    )


def test_set_lifecycle_signature_exposes_dry_run():
    """— update_lifecycle must expose ``dry_run: bool = False`` at the wrapper.

    The dry-run rollout shipped on every other mutation tool
    but skipped the single-form ``update_lifecycle`` wrapper. The
    underlying ``SetLifecycleRequest`` already carries ``dry_run`` and
    ``LifecycleService._set_lifecycle`` honors it; the gap was at the
    MCP boundary.

    Structural assertion: parameter present, annotation identity-equal
    to ``bool`` (not ``isinstance(annotation, type) and issubclass``),
    default ``False``. Replacing the annotation with ``str`` or moving
    the default to ``True`` fails the test.
    """
    sig = inspect.signature(update_lifecycle)
    assert "dry_run" in sig.parameters, (
        "update_lifecycle is missing the dry_run parameter; "
        "the wrapper must expose dry_run to close the T-0152 rollout gap."
    )
    param = sig.parameters["dry_run"]
    # A published description wraps the type in ``Annotated``; the type
    # itself is what this pins.
    annotation = param.annotation
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    assert annotation is bool, (
        f"update_lifecycle.dry_run annotation is {param.annotation!r}; "
        "expected ``bool``. Every other mutation MCP wrapper uses ``bool = False``."
    )
    assert param.default is False, (
        f"update_lifecycle.dry_run default is {param.default!r}; "
        "expected ``False`` to preserve real-run as the default behavior."
    )


def test_discover_filters_args_documents_closed_key_set():
    """T1.5 — search.filters Args docstring must list the closed key set.

    Filters can't be typed as ``RetrievalFilters | None`` at the MCP
    boundary because routes the raw dict through DiscoverRequest
    so the ValidationError loc carries the ``("filters", ...)`` prefix
    that the error translator needs. The documentation must compensate:
    explicitly list the accepted keys AND state that no other keys are
    accepted.

    Anti-coincidental-pass: the test requires (a) every document-target
    key listed by name, AND (b) a closure claim referencing the
    ``unknown_filter_key`` error envelope.
    """
    doc = _docstring(search)
    document_target_keys = (
        "doc_type",
        "project",
        "lifecycle_status",
        "tags",
        "document_ids",
        "pipeline_status",
        "source_type",
        "tier3_metadata",
    )
    for key in document_target_keys:
        assert key in doc, (
            f"search docstring is missing filter key {key!r}. "
            "All eight document-target filter keys must be enumerated."
        )
    assert "unknown_filter_key" in doc, (
        "search docstring must reference the ``unknown_filter_key`` "
        "error envelope as the closure-rejection path."
    )


# ---------------------------------------------------------------------------
# Criterion 2 — Inline tier3_metadata ops shape
# ---------------------------------------------------------------------------


_TIER3_OPS_RE = re.compile(
    # Matches an indented block of the form
    # {"set": {"...": "..."}, "unset": ["..."]} with the keys present
    # and at least one populated example.
    r"\{[^{}]*?\"set\"\s*:\s*\{[^{}]*?:[^{}]*?\}\s*,\s*\"unset\"\s*:\s*\[[^\[\]]*?\"[^\"]+\"[^\[\]]*?\]",
    re.DOTALL,
)


def test_update_metadata_docstring_carries_tier3_ops_example():
    """T2.1 — update_metadata docstring must inline the {set, unset} shape.

    Regression guard for the existing inlining. The check requires not
    only the ``set`` and ``unset`` keys, but a populated example
    (a non-empty value mapping under ``set`` and a non-empty string list
    under ``unset``).

    Anti-coincidental-pass: a docstring that mentions ``set`` and
    ``unset`` as English words without a JSON-shaped example will not
    match _TIER3_OPS_RE.
    """
    doc = _docstring(update_metadata)
    assert _TIER3_OPS_RE.search(doc), (
        "update_metadata docstring must carry an inline "
        '{"set": {...}, "unset": [...]} example with populated values.'
    )


def test_bulk_update_metadata_docstring_carries_tier3_ops_example():
    """T2.2 — bulk_update_metadata docstring must inline the {set, unset} shape.

    Regression guard. The bulk variant already carries the example
    (per CAS-ADR-029 documentation); this test pins it.
    """
    doc = _docstring(bulk_update_metadata)
    assert _TIER3_OPS_RE.search(doc), (
        "bulk_update_metadata docstring must carry an inline "
        '{"set": {...}, "unset": [...]} example with populated values.'
    )


# ---------------------------------------------------------------------------
# Criterion 3 — derived_from + source_valid_from_version semantics
# ---------------------------------------------------------------------------


def test_link_docstring_documents_derived_from_anchor_semantics():
    """T3.1 — create_edge must document what source_valid_from_version anchors for derived_from.

    Three required ingredients:
      (a) the term ``derived_from`` appears in the field documentation,
      (b) the term ``transitive_source`` appears (the policy bucket that
          ``derived_from`` belongs to),
      (c) a canonical example showing source_valid_from_version supplied
          for a derived_from link.

    Anti-coincidental-pass: removing the canonical example block (or
    changing it to a non-derived_from edge example) fails the third
    check.
    """
    doc = _docstring(create_edge)
    assert "derived_from" in doc, "create_edge docstring missing 'derived_from'."
    assert "transitive_source" in doc, "create_edge docstring missing 'transitive_source'."

    # Canonical example: at least one snippet containing both
    # ``edge_type="derived_from"`` (or ``edge_type='derived_from'``) AND
    # ``source_valid_from_version=`` within a small window.
    pattern = re.compile(
        r"edge_type\s*=\s*[\"']derived_from[\"'].*?source_valid_from_version\s*=",
        re.DOTALL,
    )
    assert pattern.search(doc), (
        "create_edge docstring must carry a canonical example showing a "
        "derived_from link with source_valid_from_version supplied."
    )


def _anchor_section(doc: str) -> str:
    """The docstring span that documents the per-item anchor fields, whitespace-collapsed."""
    start = doc.index("Per-item anchor fields")
    end = doc.index("chain-head precondition", start)
    return " ".join(doc[start:end].split())


def test_link_docstring_states_anchor_values_are_document_ids():
    """create_edge must say what value an anchor field takes, not only which ones are required.

    The anchor section must state that an anchor carries a document id
    in its endpoint's ``supersedes`` lineage, not a version label, and
    that a whole-document link passes the endpoint's own id.

    Anti-coincidental-pass: each rule is asserted as a whole sentence,
    so the same rule stated with the opposite polarity ("must not name
    a document ...") fails where fragment checks would pass it. The
    check reads only the anchor section, so the ``invalid_document_id``
    error-mode line, which also says "document id", cannot satisfy it.
    """
    section = _anchor_section(_docstring(create_edge))
    rules = (
        "An anchor field takes a document id, not a version label: each anchor "
        "must name a document in its endpoint's ``supersedes`` lineage.",
        "To link whole documents, pass the endpoint's own id as its anchor.",
    )
    for rule in rules:
        assert rule in section, f"create_edge anchor guidance must state: {rule}"


def test_link_docstring_carries_canonical_references_example():
    """create_edge must carry a transitive_both example with both anchors set to the endpoint ids.

    Anti-coincidental-pass: the backreferences require each anchor to
    repeat its own endpoint placeholder, so an example anchored to a
    version label such as ``"v3"``, or with the anchors swapped, fails;
    pinning ``edge_type="references"`` keeps the existing
    ``derived_from`` example from satisfying it.
    """
    pattern = re.compile(
        r'edge_type="references",\s*source_id="(<[^"]+>)",\s*'
        r'target_id="(<[^"]+>)",\s*'
        r'source_valid_from_version="\1",\s*'
        r'target_valid_from_version="\2"'
    )
    assert pattern.search(_docstring(create_edge)), (
        "create_edge docstring must carry a canonical references example whose "
        "anchors are the endpoint ids."
    )


# ---------------------------------------------------------------------------
# Criterion 4 — merged_from chain-head precondition
# ---------------------------------------------------------------------------


def test_link_docstring_documents_merged_from_chain_head_precondition():
    """T4.1 — create_edge must document the merged_from chain-head precondition.

    The validator at sage/services/graph_ops.py:240-253 rejects
    merged_from when the source has an outbound supersedes edge. That
    rule must be visible in the docstring so callers don't discover it
    by erroring.

    Two required ingredients, conjunctively:
      (a) a statement that the source must be the chain head / must have
          no outbound supersedes edge,
      (b) a pointer to derived_from as the mid-chain alternative.

    Anti-coincidental-pass: removing either ingredient fails the test.
    """
    doc = _docstring(create_edge)

    # (a) chain-head / no outbound supersedes precondition. Accept any
    # of several reasonable phrasings.
    chain_head_phrases = [
        "chain head",
        "chain-head",
        "no outbound supersedes",
        "no outbound `supersedes`",
        "no outbound ``supersedes``",
    ]
    found_precondition = any(p in doc for p in chain_head_phrases)
    assert found_precondition, (
        "create_edge docstring must document the merged_from chain-head "
        "precondition (source must have no outbound supersedes edge). "
        f"None of {chain_head_phrases!r} appeared."
    )

    # (b) pointer to derived_from as the mid-chain alternative. The
    # docstring must mention merged_from AND derived_from in proximity
    # of the precondition language so the alternative is discoverable.
    # We require both terms in the same paragraph as ``merged_from``.
    paragraphs = re.split(r"\n\s*\n", doc)
    proximity_satisfied = any(("merged_from" in p and "derived_from" in p) for p in paragraphs)
    assert proximity_satisfied, (
        "create_edge docstring must mention ``derived_from`` as the "
        "alternative path for mid-chain content reuse, in the same "
        "paragraph as the ``merged_from`` precondition discussion."
    )


# ---------------------------------------------------------------------------
# Criterion 5 — Response-size and pagination guidance
# ---------------------------------------------------------------------------


def test_discover_docstring_carries_pagination_and_response_mode_guidance():
    """T5.1 — search docstring must explicitly cite the size budget.

    Required ingredients:
      (a) reference to ``response_mode="light"`` (or equivalent) as the
          size mitigation,
      (b) reference to ``offset`` for pagination,
      (c) the budget callout: both the rendered
          DEFAULT_MCP_INLINE_BUDGET_BYTES figure and the override knob.

    The figure is derived from the constant rather than written out, so
    recalibrating the budget cannot leave this gate pinning a number no
    surface states any more.

    Anti-coincidental-pass: (c) requires both halves rather than either.
    Joined by ``or`` it recorded nothing -- every one of these docstrings
    names the environment variable, so that half was satisfied outright
    and the figure could be deleted with the gate still green, which is
    the opposite of what this test was written to hold.
    """
    doc = _docstring(search)
    assert "response_mode" in doc and "light" in doc, (
        "search docstring must reference ``response_mode='light'`` as the size-mitigation lever."
    )
    assert "offset" in doc, (
        "search docstring must reference ``offset`` for catalog-mode pagination."
    )
    assert _BUDGET_FIGURE in doc and "SAGE_MCP_INLINE_BUDGET_BYTES" in doc, (
        f"search docstring must cite the {_BUDGET_FIGURE} inline budget *and* "
        "the SAGE_MCP_INLINE_BUDGET_BYTES override knob; a caller needs the "
        "figure to size a call and the knob to change it."
    )


def test_bulk_set_lifecycle_docstring_carries_response_mode_note():
    """T5.2 — bulk_update_lifecycle docstring must carry the response_mode note.

    Required ingredients:
      (a) reference to ``response_mode`` parameter,
      (b) the 5-item default-to-light threshold rule,
      (c) the inline budget callout: figure and override knob both.

    Regression guard for the existing documentation, extended to
    require the budget anchor for parity with search -- including that
    anchor's anti-coincidental shape, described in T5.1.
    """
    doc = _docstring(bulk_update_lifecycle)
    assert "response_mode" in doc
    assert "5" in doc, (
        "bulk_update_lifecycle docstring must document the 5-item default-to-light threshold."
    )
    assert _BUDGET_FIGURE in doc and "SAGE_MCP_INLINE_BUDGET_BYTES" in doc, (
        f"bulk_update_lifecycle docstring must cite the {_BUDGET_FIGURE} inline "
        "budget and its override knob, so callers see the same anchor as search."
    )


def test_bulk_update_metadata_docstring_carries_response_mode_note():
    """T5.3 — bulk_update_metadata docstring must carry the response_mode note.

    Mirror of T5.2.
    """
    doc = _docstring(bulk_update_metadata)
    assert "response_mode" in doc
    assert "5" in doc
    assert _BUDGET_FIGURE in doc and "SAGE_MCP_INLINE_BUDGET_BYTES" in doc, (
        f"bulk_update_metadata docstring must cite the {_BUDGET_FIGURE} inline "
        "budget and its override knob, so callers see the same anchor as search."
    )


# ---------------------------------------------------------------------------
# Criterion 6 — filesystem-scan vs vault-document-enumeration disambiguation
# ---------------------------------------------------------------------------


def test_list_directory_docstring_redirects_to_catalog_search():
    """T6.1 — list_directory must redirect vault-document enumeration to
    catalog-mode search.

    list_directory scans a *filesystem* path for pre-ingest discovery and
    requires a ``directory`` argument; callers reaching for it to "list the
    documents in a vault" hit ``directory Required`` because the tool name
    reads like a vault-content lister. The docstring must name the catalog-
    mode enumerator so the correction rides in the published schema, not
    just human-read prose.

    Anti-coincidental-pass: the anchor is the literal redirect target
    ``search(mode="catalog"`` (plus the ``response_mode="light"`` form),
    which does NOT appear in the pre-change docstring — that docstring only
    points at ``bulk_ingest_document`` and uses the word "discovery". A
    docstring that merely repeats "directory" or "discovery" cannot pass.
    """
    doc = _docstring(list_directory)
    assert 'search(mode="catalog"' in doc, (
        "list_directory docstring must redirect vault-document enumeration "
        'to ``search(mode="catalog", response_mode="light")``.'
    )
    assert 'response_mode="light"' in doc, (
        "the redirect must name the ``light`` response_mode form so callers "
        "get the stripped enumeration payload."
    )


def test_discover_catalog_mode_named_canonical_document_enumerator():
    """T6.2 — search's catalog-mode description must name it the canonical
    vault-document enumerator.

    The surface gives no naming hint that catalog mode is how you list the
    documents already in a vault. The Modes section must say so explicitly
    so schema-reading clients pick catalog over the filesystem scanner.

    Anti-coincidental-pass: the catalog-mode block is isolated before the
    check. The word ``canonical`` already appears elsewhere in the docstring
    (the ``response_mode`` arg: "Canonical payload-depth selector"), so a
    whole-docstring substring check would pass without the change. Block
    isolation is what makes this test fail pre-edit.
    """
    doc = _docstring(search)
    match = re.search(r"\bcatalog:.*?(?=\n\s*deterministic:)", doc, re.DOTALL)
    assert match is not None, (
        "search docstring must retain a ``catalog:`` mode description block in the Modes section."
    )
    catalog_block = match.group(0)
    assert "canonical" in catalog_block.lower(), (
        "the catalog-mode description must name catalog mode the canonical "
        "vault-document enumerator (the word 'canonical' must appear in the "
        "``catalog:`` block, not merely elsewhere in the docstring)."
    )


def test_search_docstring_documents_count_only_limit():
    """search publishes limit=0 as the count-only catalog request.

    Anti-coincidental-pass: both checks read an isolated block. The
    ``catalog:`` mode block must name the spelling and the field that
    answers it, and the ``limit`` Args entry must widen its stated range to
    zero and confine zero to catalog -- ``total_available`` is named
    elsewhere in the docstring already, so a whole-docstring check would
    pass without the change.
    """
    doc = _docstring(search)
    catalog = re.search(r"\bcatalog:.*?(?=\n\s*deterministic:)", doc, re.DOTALL)
    assert catalog is not None
    assert "limit=0" in catalog.group(0)
    assert "total_available" in catalog.group(0)

    limit_arg = re.search(r"^\s*limit:(.*?)(?=^\s*\w+:)", doc, re.MULTILINE | re.DOTALL)
    assert limit_arg is not None, "search docstring must retain a ``limit:`` Args entry."
    entry = limit_arg.group(1)
    assert "0-100" in entry
    assert "catalog" in entry


def test_search_publishes_the_sort_vocabularies():
    """``sort_by`` and ``sort_order`` publish the values they accept.

    Read from each parameter's own description rather than from the whole
    published text, because the values are ordinary words: a whole-text
    search for ``asc`` and ``desc`` is satisfied by "ascending" and
    "descending" in unrelated prose, and three of the four sort keys are
    named by the filter documentation. Measured -- the whole-text form of
    this pin stayed green with the ``sort_order`` vocabulary deleted.

    Enum-driven, so a value added to either enum without reaching the tool
    fails here. Both vocabularies are closed and neither is expressible in
    the published schema, which types the two parameters as bare strings.
    """
    params = parameter_descriptions(published_tool("search").parameters)
    for name, enum in (("sort_by", CatalogSortBy), ("sort_order", SortOrder)):
        description = params.get(name, "")
        for member in enum:
            assert member.value in description, (
                f"search.{name} must publish {enum.__name__} value "
                f"{member.value!r} on its own description; got: {description!r}"
            )


def test_ingest_document_publishes_the_registered_source_types():
    _assert_publishes_registered_source_types("ingest_document", "source_type")


def test_bulk_ingest_document_publishes_the_registered_source_types():
    _assert_publishes_registered_source_types("bulk_ingest_document", "files.source_type")


def test_get_filename_metadata_publishes_the_registered_source_types():
    _assert_publishes_registered_source_types("get_filename_metadata", "source_type")


def _assert_publishes_registered_source_types(tool_name: str, path: str) -> None:
    """``source_type`` names every registered format with the extensions it is inferred from.

    Derived from the adapter registry rather than from a list written here, and
    compared both ways: a registered format or extension the text omits fails,
    and so does one the text names that no adapter is registered for. Each
    format is written ``name (.ext, .ext)``, so the published map is read back
    out of the description and compared whole. Read from the parameter's own
    description: the format names are common words that appear elsewhere in the
    published text.
    """
    from sage.source_adapters.registry import build_source_adapter_registry

    params = parameter_descriptions(published_tool(tool_name).parameters)
    description = params.get(path, "")
    published = {
        name: [ext.strip() for ext in extensions.split(",")]
        for name, extensions in re.findall(r"(\w+) \((\.[^)]*)\)", description)
    }
    registered = {
        source_type.value: list(adapter.EXTENSIONS)
        for source_type, adapter in build_source_adapter_registry().items()
    }
    assert published == registered, (
        f"{tool_name}.{path} must publish each registered format with its "
        f"extensions; published {published!r}, registered {registered!r}"
    )


def test_list_pending_metadata_publishes_the_response_mode_vocabulary():
    test_batch_tools_publish_the_response_mode_vocabulary("list_pending_metadata")


@pytest.mark.parametrize("tool_name", ["create_edges", "update_lifecycles", "update_metadata"])
def test_batch_tools_publish_the_response_mode_vocabulary(tool_name: str):
    """``response_mode`` names every value it accepts, on its own description.

    The parameter is published as a bare string, so the schema cannot carry
    the closed set. ``light`` and ``full`` are ordinary words the rest of the
    published text uses, so the whole-text form of this pin would stay green
    with the vocabulary deleted. Enum-driven, so a mode added to
    ``ResponseMode`` that never reaches the tool fails here.
    """
    params = parameter_descriptions(published_tool(tool_name).parameters)
    description = params.get("response_mode", "")
    for member in ResponseMode:
        assert f'"{member.value}"' in description, (
            f"{tool_name}.response_mode must publish {member.value!r}; got: {description!r}"
        )


def test_traverse_publishes_the_direction_vocabulary():
    """``direction`` names every value ``TraversalDirection`` accepts.

    Published as a bare string, so the schema cannot carry the closed set, and
    ``outbound``/``inbound`` recur in the tool's prose: the pin reads the
    parameter's own description. Enum-driven, so a direction added to the enum
    that never reaches the tool fails here.
    """
    params = parameter_descriptions(published_tool("traverse").parameters)
    description = params.get("direction", "")
    for member in TraversalDirection:
        assert f'"{member.value}"' in description, (
            f"traverse.direction must publish {member.value!r}; got: {description!r}"
        )


@pytest.mark.parametrize("tool_name", ["chain", "traverse"])
def test_edge_walking_tools_point_to_list_edge_types(tool_name: str):
    """The parameter tells callers how to find names for the chosen vault."""
    params = parameter_descriptions(published_tool(tool_name).parameters)
    description = params.get("edge_type", "")
    assert "list_edge_types" in description, description


def test_update_staging_edge_publishes_the_action_vocabulary():
    """``action`` names every verb the tool accepts, from the set it refuses against.

    ``confirm`` and ``dismiss`` recur in the tool's prose, so the pin reads
    the parameter's own description. Derived from the constant the runtime
    check uses, so the published set and the refused set cannot diverge.
    """
    params = parameter_descriptions(published_tool("update_staging_edge").parameters)
    description = params.get("action", "")
    assert STAGING_EDGE_ACTIONS
    for action in STAGING_EDGE_ACTIONS:
        assert f'"{action}"' in description, (
            f"update_staging_edge.action must publish {action!r}; got: {description!r}"
        )


def test_ingest_document_publishes_the_failed_status_side_effect():
    """The ``failed`` terminal status names the field carrying the reason.

    A caller waiting on the pipeline learns the status and then has to know
    where the cause sits; the sibling statuses carry no such field, so this
    one sentence is the whole of that disclosure.
    """
    assert "pipeline_error" in _docstring(ingest_document), (
        "ingest_document must state that the failed status sets pipeline_error"
    )


def test_discover_docstring_documents_source_type_vocabulary():
    """The source_type filter must publish its closed vocabulary.

    source_type is typed against the SourceType enum, so an unlisted
    value is refused rather than silently returning zero rows. That is
    only useful if the caller can read the accepted set without a probe
    round-trip.

    Anti-coincidental-pass: requires (a) every one of the twelve source
    types by name, AND (b) the ``invalid_filter_value`` envelope that
    names the rejection path. Listing the key alone -- which the closed
    key-set test already checks -- would not satisfy this.
    """
    doc = _docstring(search)
    for value in (
        "markdown",
        "docx",
        "pdf",
        "email",
        "onenote",
        "teams_chat",
        "xlsx",
        "pptx",
        "structured_data",
        "image",
        "audio",
        "video",
    ):
        assert value in doc, (
            f"search docstring is missing source_type value {value!r}. "
            "The closed vocabulary must be enumerated so a caller can "
            "self-correct without probing."
        )
    assert "invalid_filter_value" in doc, (
        "search docstring must reference the ``invalid_filter_value`` "
        "error envelope as the out-of-vocabulary rejection path."
    )


def test_discover_docstring_documents_every_retrieval_target():
    """Every RetrievalTarget member must appear as target="<value>" in
    the search docstring.

    Enum-driven so the gate fails closed: adding another target member
    without documenting it fails here with no test edit required.
    """
    from sage.models.enums import RetrievalTarget

    doc = _docstring(search)
    for member in RetrievalTarget:
        needle = f'target="{member.value}"'
        assert needle in doc, (
            f"search docstring must document {needle} alongside the other "
            "retrieval targets; every RetrievalTarget member needs a "
            "documented dispatch."
        )


def test_discover_facet_block_documents_facet_field_vocabulary():
    """The Facet enumeration block must enumerate all five facet fields.

    Anti-coincidental-pass: every facet field name also appears in the
    filters arg documentation, so a whole-docstring substring check
    would pass without the block existing at all. The block is isolated
    first, mirroring the catalog-block isolation above.
    """
    doc = _docstring(search)
    # The block runs to the next unindented line: the following section
    # header, whatever it is.
    match = re.search(r"Facet enumeration:.*?(?=\n\S)", doc, re.DOTALL)
    assert match is not None, "search must publish a ``Facet enumeration:`` section."
    facet_block = match.group(0)
    for field in (
        "doc_type",
        "lifecycle_status",
        "source_type",
        "pipeline_status",
        "tags",
    ):
        assert field in facet_block, (
            f"the Facet enumeration block must name facet field {field!r} "
            "(inside the block, not merely elsewhere in the docstring)."
        )
    # The truncation contract lives in the same block: the cap parameter
    # and the truncation-visibility field must be documented where the
    # facet caller reads, so a future doc edit cannot silently drop the
    # bounded-by-default promise.
    for term in ("facet_value_limit", "total_distinct"):
        assert term in facet_block, (
            f"the Facet enumeration block must document {term!r} -- the "
            "value cap and its visibility are part of the facet contract."
        )


# ---------------------------------------------------------------------------
# Async-dispatch wait guidance
# ---------------------------------------------------------------------------

#: The tools that dispatch pipeline stages as a background task and return
#: with a non-terminal ``pipeline_status``, paired with the terminal states
#: each one can actually reach. Their docstrings are the only place a caller
#: learns how to observe the outcome, so the guidance they carry decides
#: whether a caller waits once or polls per turn.
#:
#: The per-tool sets differ because the paths differ: ``recompute_abstract``
#: abstracts from stored chunks via ``_execute_abstract_from_chunks``, which
#: stamps ``abstraction_complete`` or raises, so the ``abstraction_skipped``
#: branches (abstraction disabled, empty projection text) are unreachable
#: from it. The other two run ``_execute_pipeline_stages``, which carries
#: both of those branches.
_ASYNC_DISPATCH_TOOLS: tuple[tuple[str, Any, frozenset[PipelineStatus]], ...] = (
    (
        "ingest_document",
        ingest_document,
        frozenset(
            {
                PipelineStatus.ABSTRACTION_COMPLETE,
                PipelineStatus.ABSTRACTION_SKIPPED,
                PipelineStatus.ABSTRACTION_INTERRUPTED,
                PipelineStatus.FAILED,
            }
        ),
    ),
    (
        "recompute_abstract",
        recompute_abstract,
        frozenset(
            {
                PipelineStatus.ABSTRACTION_COMPLETE,
                PipelineStatus.ABSTRACTION_INTERRUPTED,
                PipelineStatus.FAILED,
            }
        ),
    ),
    (
        "recompute_pipeline",
        recompute_pipeline,
        frozenset(
            {
                PipelineStatus.ABSTRACTION_COMPLETE,
                PipelineStatus.ABSTRACTION_SKIPPED,
                PipelineStatus.ABSTRACTION_INTERRUPTED,
                PipelineStatus.FAILED,
            }
        ),
    ),
)

_ASYNC_DISPATCH_IDS = [name for name, _, _ in _ASYNC_DISPATCH_TOOLS]

#: The phrasing this guidance retired. An LLM caller reads "poll X" as an
#: instruction to call X once per turn, which is the behavior these tools
#: must not invite.
_RETIRED_POLL_PHRASE = "poll ``get_document``"

#: The canonical direction that replaces it.
_WAIT_PHRASE = "wait for a terminal"

#: Tokens that belong to a specific caller's environment rather than to the
#: tool contract. A docstring is read by callers with no shell, no harness,
#: and no access to this project's internal guidance, so the executable
#: recipe lives outside the published surface.
_CALLER_ENVIRONMENT_TOKENS: tuple[str, ...] = (
    "run_in_background",
    "curl",
    "sleep ",
    "sage mcp tool surface",
)


def _normalized_docstring(fn: Any) -> str:
    """``fn``'s docstring, whitespace-collapsed and lowercased.

    Docstring prose wraps, so a phrase under test can straddle a line
    break; collapsing first makes the assertions independent of where the
    wrap happens to fall.
    """
    return re.sub(r"\s+", " ", _docstring(fn)).lower()


def test_async_dispatch_reachable_statuses_cover_the_terminal_enum():
    """The per-tool reachable sets together account for every terminal status.

    Guards the table above against the enum moving underneath it. Without
    this, a terminal status added to ``TERMINAL_PIPELINE_STATUSES`` would
    simply go unmentioned by every tool and the per-tool gate below would
    stay green -- the table would silently stop being a partition of the
    thing it claims to partition. Failing here forces the author to decide
    which tools can reach the new status rather than defaulting to none.
    """
    covered = frozenset().union(*(reachable for _, _, reachable in _ASYNC_DISPATCH_TOOLS))
    assert covered == TERMINAL_PIPELINE_STATUSES, (
        "the per-tool reachable-status table must account for every member of "
        f"TERMINAL_PIPELINE_STATUSES; unaccounted: "
        f"{sorted(s.value for s in TERMINAL_PIPELINE_STATUSES - covered)}, "
        f"not terminal: {sorted(s.value for s in covered - TERMINAL_PIPELINE_STATUSES)}"
    )


@pytest.mark.parametrize(
    ("tool_name", "tool", "reachable"), _ASYNC_DISPATCH_TOOLS, ids=_ASYNC_DISPATCH_IDS
)
def test_async_dispatch_tools_name_every_reachable_terminal_status(
    tool_name: str, tool: Any, reachable: frozenset[PipelineStatus]
):
    """Each async-dispatch tool enumerates the terminal states it can reach.

    A caller writing a wait needs the full exit condition for *that* tool.
    Naming only the status the happy path reaches produces a wait that hangs
    on the others.

    Scoped per tool rather than to the whole enum on purpose. A uniform
    assertion against ``TERMINAL_PIPELINE_STATUSES`` reads as stricter but
    is worse: it forces every tool to name ``abstraction_skipped``, which
    ``recompute_abstract`` cannot produce, so the gate would be satisfied
    only by documenting an outcome that never occurs. A test that can be
    satisfied by a false statement is not a gate.
    """
    doc = _normalized_docstring(tool)
    missing = sorted(status.value for status in reachable if status.value not in doc)
    assert not missing, (
        f"{tool_name} docstring must name every terminal pipeline_status it can reach "
        f"so a caller can write a complete exit condition; missing: {missing}"
    )


@pytest.mark.parametrize(
    ("tool_name", "tool", "reachable"), _ASYNC_DISPATCH_TOOLS, ids=_ASYNC_DISPATCH_IDS
)
def test_async_dispatch_tools_direct_callers_to_a_caller_side_wait(
    tool_name: str, tool: Any, reachable: frozenset[PipelineStatus]
):
    """Each async-dispatch tool directs callers to a wait, not a poll.

    These tools return before the pipeline finishes, so the docstring has
    to say how to observe the terminal outcome. Saying "poll" invites one
    call per turn; an agent caller that reads it literally spends a turn
    and a result payload per tick for the whole duration of the work. The
    replacement directs the caller to wait for a terminal status instead,
    leaving where that wait runs to the caller's environment.
    """
    doc = _normalized_docstring(tool)
    assert _RETIRED_POLL_PHRASE not in doc, (
        f"{tool_name} docstring still carries the retired per-turn poll direction "
        f"{_RETIRED_POLL_PHRASE!r}; direct the caller to wait for a terminal status instead."
    )
    assert _WAIT_PHRASE in doc, (
        f"{tool_name} docstring must direct the caller to {_WAIT_PHRASE!r} "
        "pipeline_status, so the disclosure survives the removal of the poll phrasing."
    )


@pytest.mark.parametrize(
    ("tool_name", "tool", "reachable"), _ASYNC_DISPATCH_TOOLS, ids=_ASYNC_DISPATCH_IDS
)
def test_async_dispatch_docstrings_carry_no_caller_environment_recipe(
    tool_name: str, tool: Any, reachable: frozenset[PipelineStatus]
):
    """The wait guidance stays a contract, not a recipe.

    Regression guard rather than a driver: it passes on the pre-rewrite
    docstrings too. It exists because the natural way to write good wait
    guidance is to show the caller a working loop, and a loop is only
    workable for a caller that shares this project's shell, transport
    reachability, and internal guidance documents. The tool contract is
    read by callers that share none of those.
    """
    doc = _normalized_docstring(tool)
    found = sorted(token for token in _CALLER_ENVIRONMENT_TOKENS if token in doc)
    assert not found, (
        f"{tool_name} docstring carries caller-environment specifics {found}; "
        "the published contract names the endpoint and the terminal statuses, "
        "and leaves the mechanics to the caller."
    )


#: Words that direct a caller to repeat a status read.
_POLL_WORD = re.compile(r"\bpoll(?:s|ed|ing)?\b")

#: The document-status surfaces a caller would be told to poll.
_STATUS_SURFACE = re.compile(r"get_document|get /documents|/documents/\{document_id\}")

#: How close a poll word and a status surface must be to read as one direction
#: rather than two unrelated sentences.
_POLL_PROXIMITY_CHARS = 90


def _poll_directions(doc: str) -> list[str]:
    """Spans where a poll word sits near a document-status surface.

    Matches on proximity rather than on a fixed phrase because the direction
    was written four different ways across the surface -- ``poll
    get_document``, ``poll `GET /documents/{id}` ``, and ``get_document polls
    terminal ...`` among them. A fixed-phrase check retires whichever spelling
    it was written against and leaves the rest, which is how the same guidance
    survived on a sibling tool surface after the first sweep.
    """
    hits: list[str] = []
    for match in _POLL_WORD.finditer(doc):
        window = doc[
            max(0, match.start() - _POLL_PROXIMITY_CHARS) : match.end() + _POLL_PROXIMITY_CHARS
        ]
        if _STATUS_SURFACE.search(window):
            hits.append(window.strip())
    return hits


def _registered_mcp_tools() -> dict[str, Any]:
    """Every registered MCP tool across both surfaces, keyed by tool name."""
    from sage import mcp_server

    tools: dict[str, Any] = {}
    for attr in ("_sage_tools", "_app_tools"):
        tools.update(getattr(mcp_server, attr))
    return tools


def test_no_registered_mcp_tool_directs_callers_to_poll_for_status():
    """No tool on either surface tells a caller to poll a document for status.

    Surface-wide rather than enumerated, because the enumerated form is what
    let this guidance persist: a sweep keyed to a list of known async-dispatch
    tools left the same direction standing on ``bulk_ingest_document``, whose
    docstring is on the sibling app surface and phrased it in the opposite
    word order. Walking the live registry means a tool added later, or one
    nobody thought to list, is covered without anyone remembering to add it.

    Deliberately not flagged: guidance to poll a surface that is genuinely
    cheap to poll (vault stats, the liveness probe) and descriptions of the
    server's own internal wait loops, neither of which pairs a poll word with
    a document-status read.
    """
    offenders: dict[str, list[str]] = {}
    for name, tool in _registered_mcp_tools().items():
        doc = published_text(name)
        if not doc:
            continue
        hits = _poll_directions(re.sub(r"\s+", " ", doc).lower())
        if hits:
            offenders[name] = hits

    assert not offenders, (
        "MCP tool docstring(s) direct the caller to poll a document for status; "
        "direct them to wait for a terminal pipeline_status instead:\n"
        + "\n".join(f"  {name}: {hits}" for name, hits in sorted(offenders.items()))
    )


# ---------------------------------------------------------------------------
# Transfer-recipe lifetime disclosure
# ---------------------------------------------------------------------------

#: How the transfer token's lifetime is spelled on the tool surface.
#: Derived from the configured default, so retuning the lifetime either
#: carries the docstrings with it or reddens the gates below -- rather than
#: leaving them pinning a figure no surface states any more.
_TTL_FIGURE = f"{StackTransferConfig.model_fields['token_ttl_seconds'].default} seconds"

#: The tools that can answer a call with a transfer recipe, and so owe the
#: caller the window they have to work inside. A hand-maintained oracle:
#: which service a tool reaches for is not readable off the tool itself,
#: since the download half mints through the document and projection
#: services rather than in the tool body.
_RECIPE_MINTING_TOOLS = frozenset(
    {
        "bulk_ingest_document",
        "get_document",
        "ingest_document",
        "read_projection",
        "restore_vault_source_file",
    }
)

#: Tools that name a recipe without minting one, and so owe nothing.
#: ``list_directory`` is refused outright where the caller's filesystem is
#: unreachable, and points at the recipe *the ingest tools* return.
_RECIPE_MENTIONERS_THAT_DO_NOT_MINT = frozenset({"list_directory"})


@pytest.mark.parametrize("tool_name", sorted(_RECIPE_MINTING_TOOLS))
def test_recipe_minting_tools_state_the_token_lifetime(tool_name: str):
    """A tool that can hand back a recipe states how long its tokens live.

    A caller who learns the window only from the ``expires_at`` on a recipe
    already in hand cannot plan around it -- by then the clock is running.
    """
    tools = _registered_mcp_tools()
    assert tool_name in tools, f"{tool_name} is not a registered MCP tool"
    doc = _docstring(tools[tool_name])

    assert _TTL_FIGURE in doc, (
        f"{tool_name}: the tool description does not state the transfer token "
        f"lifetime ({_TTL_FIGURE!r}). A caller planning a byte delivery needs "
        "the window before the call, not only the expiry instant after it."
    )


def test_recipe_minting_roster_is_exhaustive_over_the_live_surface():
    """No tool discusses a recipe without being classified.

    Anti-coincidental-pass: the parametrized gate above proves only that the
    tools *named* in the roster disclose the lifetime, so a sixth minter
    added later would sit outside it silently. Deriving the candidate set
    from the live surface and requiring every candidate to be either a
    roster member or a named non-minter closes that. It also reds if a
    roster member is renamed or retired, which would otherwise shrink
    coverage without failing anything.

    Coverage limit, stated rather than implied: the candidate set is derived
    from what a docstring *says*, so it reaches a minter only if that
    docstring uses one of the phrases below. The status literals carry most
    of the weight, because a minter has to name the status it returns for
    its response contract to be legible at all, whereas the prose spelling
    is a choice. A minter that names neither is invisible here -- the gate
    under-reports, and cannot report on its own coverage.
    """
    markers = (
        "upload recipe",
        "download recipe",
        "upload_required",
        "download_required",
    )
    candidates = {
        name
        for name, tool in _registered_mcp_tools().items()
        if any(marker in published_text(name) for marker in markers)
    }

    unclassified = candidates - _RECIPE_MINTING_TOOLS - _RECIPE_MENTIONERS_THAT_DO_NOT_MINT
    assert not unclassified, (
        f"tool(s) {sorted(unclassified)} discuss a transfer recipe but appear "
        "in neither _RECIPE_MINTING_TOOLS nor "
        "_RECIPE_MENTIONERS_THAT_DO_NOT_MINT. Classify them: a minter owes "
        "the caller its token lifetime."
    )

    missing = (_RECIPE_MINTING_TOOLS | _RECIPE_MENTIONERS_THAT_DO_NOT_MINT) - candidates
    assert not missing, (
        f"classified tool(s) {sorted(missing)} no longer discuss a transfer "
        "recipe. Drop them from the roster, or restore the disclosure they "
        "lost."
    )


#: How the upload token's refusal limit is spelled on the tool surface.
#: Derived from the configured default for the same reason ``_TTL_FIGURE`` is.
_REFUSAL_FIGURE = (
    f"{StackTransferConfig.model_fields['max_refused_deliveries'].default} refused deliveries"
)

#: The tools whose recipes carry *upload* legs, and so owe the caller the
#: number of refused deliveries a token survives. The download minters are
#: absent: a download leg has no refusal to retry.
_UPLOAD_MINTING_TOOLS = frozenset(
    {"bulk_ingest_document", "ingest_document", "restore_vault_source_file"}
)


@pytest.mark.parametrize("tool_name", sorted(_UPLOAD_MINTING_TOOLS))
def test_upload_minting_tools_state_the_refusal_limit(tool_name: str):
    """A tool that can hand back an upload leg states how many refusals its
    tokens survive.

    A caller told only that a refusal leaves the token retryable would retry
    without bound, and meet the reclaimed transfer as an unexplained 410.

    Anti-coincidental-pass: the figure is derived from the configured
    default, so a docstring stating the limit in some other number -- or a
    default retuned without the docstrings -- fails.
    """
    assert _UPLOAD_MINTING_TOOLS <= _RECIPE_MINTING_TOOLS
    tools = _registered_mcp_tools()
    assert tool_name in tools, f"{tool_name} is not a registered MCP tool"
    doc = _docstring(tools[tool_name])

    assert _REFUSAL_FIGURE in doc, (
        f"{tool_name}: the tool description does not state the upload token's "
        f"refusal limit ({_REFUSAL_FIGURE!r}). A caller retrying a refused "
        "delivery needs to know when the token stops admitting retries."
    )


# ---------------------------------------------------------------------------
# Ordinary-surface self-sufficiency — no ordinary tool may require the
# maintenance surface to complete an ordinary-path call
# ---------------------------------------------------------------------------
#
# Per CAS-ADR-034 the surface split is cognitive-load partitioning: a caller
# doing ordinary work should not have to carry the maintenance surface's
# vocabulary in context. A docstring that sends such a caller to
# ``get_vault_config`` for something it needs in order to finish the call it
# is already making breaches that, whatever the pointer's wording.
#
# The relation is *block-local*, and that is the whole load-bearing part. A
# whole-docstring check is vacuous here: every mutation tool names
# ``dry_run`` in its ``Args:`` block already, so "mentions the config
# somewhere and ``dry_run`` somewhere" is satisfied by every tool this rule
# is about, including one whose pointer was never repointed. Verified by
# mutation rather than reasoned -- reverting the ``update_metadata``
# repointing passed the whole-docstring form. So a pointer and its route
# must sit in the same block, which is the relation a reader actually needs.


def _doc_blocks(doc: str) -> list[str]:
    """Split a tool docstring into the units a reader takes in at once.

    Three boundaries, because a docstring mixes three shapes and lumping
    them would restore exactly the over-breadth this module is guarding
    against. Blank lines separate narrative paragraphs. A line opening
    with ``- `` starts an error-mode entry, so one entry's remedy cannot
    stand in for another's. A line opening an ``Args:`` entry
    (``name: ...`` at the argument indent) starts that argument's own
    block, for the same reason.
    """
    blocks: list[str] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            blocks.append("\n".join(current))
            current.clear()

    for line in doc.splitlines():
        stripped = line.strip()
        starts_entry = stripped.startswith("- ") or (
            re.match(r"^ {4,}[a-z_][a-z0-9_]*:", line) is not None
        )
        if not stripped or starts_entry:
            flush()
        if stripped:
            current.append(line)
    flush()
    return blocks


#: Blocks that name the maintenance surface and are exempt from carrying an
#: ordinary-path route, keyed by ``(tool_name, distinctive substring of the
#: block)``. An exemption is for a question no ordinary-path call can
#: answer, never for one that merely has not been repointed yet.
MAINTENANCE_POINTER_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("ingest_document", "metadata_extraction.filename_extraction"): (
        "Which fields filename inference fills is the vault's extraction "
        "pattern, which no ingest verdict reports. A caller asking it is "
        "asking about the configuration itself, not about the call it is "
        "composing."
    ),
    ("ingest_document", "adapter_defaults"): (
        "The ``config`` argument's per-adapter shape lives under "
        "``adapter_defaults``. A preview does not project, so no verdict "
        "it returns could disclose what an adapter accepts."
    ),
    ("get_filename_metadata", "filename_extraction.segment_fields"): (
        "The tool's whole job is to run the vault's extraction pattern, so "
        "there is no verdict a preview could report instead."
    ),
    ("bulk_ingest_document", "metadata_extraction.filename_extraction"): (
        "The same extraction-pattern pointer its single-item sibling "
        "carries, for the same reason and with the same absence of an "
        "ordinary-path answer."
    ),
}


def _ordinary_surface_tools() -> dict[str, Any]:
    """Every registered tool the surface-assignment table places on ``sage``."""
    from sage._tool_naming import SERVER_ASSIGNMENT
    from sage.mcp_server import _app_tools, _sage_tools

    registry = {**_sage_tools, **_app_tools}
    return {name: fn for name, fn in registry.items() if SERVER_ASSIGNMENT.get(name) == "sage"}


def _pointer_blocks() -> list[tuple[str, str]]:
    """Every ``(tool_name, block)`` on the ordinary surface naming the config tool."""
    found: list[tuple[str, str]] = []
    for name, fn in _ordinary_surface_tools().items():
        for block in _doc_blocks(_docstring(fn)):
            if "get_vault_config" in block:
                found.append((name, block))
    return found


def _exemption_for(tool_name: str, block: str) -> tuple[str, str] | None:
    for key in MAINTENANCE_POINTER_EXEMPTIONS:
        if key[0] == tool_name and key[1] in block:
            return key
    return None


def test_no_ordinary_tool_requires_the_maintenance_surface():
    """A pointer at the maintenance surface must carry a route beside it.

    A tool may still name the config as the exhaustive table -- that is
    the *repointed, not deleted* rule -- so long as the same block offers
    the ordinary-path answer. Each genuine exception is named in
    ``MAINTENANCE_POINTER_EXEMPTIONS`` with its reason.
    """
    offenders: list[str] = []
    for name, block in _pointer_blocks():
        if _exemption_for(name, block) is not None:
            continue
        if "dry_run" not in block:
            offenders.append(f"{name}: {' '.join(block.split())[:90]}...")

    assert not offenders, (
        "These blocks point a caller at the maintenance surface with no "
        "ordinary-path route in the same breath:\n  " + "\n  ".join(offenders) + "\n"
        "Repoint the pointer at ``dry_run``, or add an entry to "
        "MAINTENANCE_POINTER_EXEMPTIONS stating why no verdict answers it."
    )


def test_the_self_sufficiency_rule_has_something_to_bite_on():
    """Presence partner to the test above.

    Deleting every ``get_vault_config`` mention from the ordinary surface
    would satisfy the rule vacuously while leaving callers worse off: the
    requirement is *repointed, not deleted*. This asserts the repointing
    happened -- at least one non-exempt block still names the config AND
    offers the dry-run route beside it.
    """
    repointed = [
        name
        for name, block in _pointer_blocks()
        if _exemption_for(name, block) is None and "dry_run" in block
    ]
    assert repointed, (
        "No ordinary-surface block carries both a vault-config pointer and "
        "a dry-run route. Either the pointers were deleted rather than "
        "repointed, or every one of them was exempted."
    )


def test_exemptions_name_only_blocks_that_still_exist():
    """An exemption for a block that no longer points at the maintenance
    surface is dead weight that would mask a later regression on that
    tool. Sweeping it out is the point."""
    live = {_exemption_for(name, block) for name, block in _pointer_blocks()}
    stale = sorted(set(MAINTENANCE_POINTER_EXEMPTIONS) - live)
    assert not stale, f"These exemptions no longer match any block; remove them: {stale}"


@pytest.mark.parametrize("tool_name", ["ingest_document", "bulk_ingest_document"])
def test_ingest_tools_expose_dry_run(tool_name):
    """Both ingest wrappers must expose ``dry_run: bool = False``.

    Structural, in the shape the sibling mutation wrappers are pinned in:
    parameter present, annotated type identity-equal to ``bool``, default
    ``False``. Replacing the annotation with ``str`` or moving the default
    to ``True`` fails.
    """
    fn = _ordinary_surface_tools()[tool_name]
    sig = inspect.signature(fn)
    assert "dry_run" in sig.parameters, (
        f"{tool_name} is missing the dry_run parameter; ingest is the one "
        "ordinary write whose required inputs are vault-specific, so it is "
        "the tool that most needs a preview."
    )
    param = sig.parameters["dry_run"]
    # A published description wraps the type in ``Annotated``; the type
    # itself is what this pins.
    annotation = param.annotation
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    assert annotation is bool, (
        f"{tool_name}.dry_run annotation is {param.annotation!r}; expected "
        "``bool``. Every other mutation MCP wrapper uses ``bool = False``."
    )
    assert param.default is False, (
        f"{tool_name}.dry_run default is {param.default!r}; expected "
        "``False`` to preserve real-run as the default behavior."
    )


# ---------------------------------------------------------------------------
# The dependency-satisfying default, where depends_on is created and checked
# ---------------------------------------------------------------------------

#: The tools a caller reaches when modelling a dependency: one creates the
#: edge, the other evaluates it. Both must say what "satisfied" means by
#: default, because the default admits a target that is still open.
_DEPENDENCY_TOOLS: Final[tuple[str, ...]] = ("create_edges", "verify_preconditions")


def _dependency_surfaces(tool_name: str) -> dict[str, str]:
    """The docstring and the operation narrative, each whitespace-folded.

    Returned separately rather than joined, so a rule stated on one surface
    cannot satisfy an assertion about the other. The docstring's
    reStructuredText double backticks are folded to the spec's single ones,
    so one phrasing is asserted against both.
    """
    from tests.sage.test_mcp_docstring_disclosure_parity import _prose_body, _surfaces_for

    docstring, spec_narrative, _ = _surfaces_for("sage_core", tool_name)
    return {
        "docstring": " ".join(_prose_body(docstring).replace("``", "`").split()),
        "openapi": " ".join(_prose_body(spec_narrative).split()),
    }


def _sentences(text: str) -> list[str]:
    """Split on sentence-ending periods only; a semicolon joins one rule."""
    return [s for s in re.split(r"(?<=\.)\s+", text) if s]


@pytest.mark.parametrize("tool_name", _DEPENDENCY_TOOLS)
def test_dependency_tools_state_the_default_satisfying_set(tool_name: str):
    """Both surfaces name every engine-default state and the field that moves it.

    Derived from ``DEFAULT_DEPENDENCY_SATISFYING_STATES``: changing the
    default reddens this until both surfaces are rewritten. The field name is
    required alongside the states because the states alone already appear in
    passing on both surfaces; without the field the test would pass against
    prose that never says the set is configurable.
    """
    for surface, text in _dependency_surfaces(tool_name).items():
        missing = sorted(s for s in DEFAULT_DEPENDENCY_SATISFYING_STATES if f"`{s}`" not in text)
        assert not missing, f"{tool_name} {surface} does not name default state(s) {missing}"
        assert "satisfies_dependency" in text, (
            f"{tool_name} {surface} does not name satisfies_dependency, so a "
            "caller cannot learn that the default set is configurable."
        )


@pytest.mark.parametrize("tool_name", _DEPENDENCY_TOOLS)
def test_dependency_tools_state_opt_out_and_opt_in(tool_name: str):
    """Both surfaces state how a base state opts out and a domain state opts in."""
    for surface, text in _dependency_surfaces(tool_name).items():
        sentences = _sentences(text)
        assert any("satisfies_dependency: false" in s and "base state" in s for s in sentences), (
            f"{tool_name} {surface} does not state the base-state opt-out"
        )
        assert any("satisfies_dependency: true" in s and "domain state" in s for s in sentences), (
            f"{tool_name} {surface} does not state the domain-state opt-in"
        )


@pytest.mark.parametrize("tool_name", _DEPENDENCY_TOOLS)
def test_dependency_tools_give_the_blocked_on_completion_example(tool_name: str):
    """Both surfaces give the configuration for "blocked until the target completes".

    The example must name ``active`` as the state opted out and ``completed``
    as the state that still satisfies, in one sentence, so the configuration
    is read as a whole rather than assembled from separate rules.
    """
    for surface, text in _dependency_surfaces(tool_name).items():
        assert any(
            "satisfies_dependency: false` on `active`" in s
            and "`completed`" in s
            and "blocked until" in s
            for s in _sentences(text)
        ), f"{tool_name} {surface} does not give the blocked-on-completion configuration"


# ---------------------------------------------------------------------------
# Maintenance-surface parameters are described by the fields REST validates
# ---------------------------------------------------------------------------

_CONFIG_SECTIONS: Final[tuple[str, ...]] = (
    "vault",
    "document_types",
    "lifecycle",
    "adapter_defaults",
    "metadata_extraction",
    "edge_inference",
    "abstraction",
    "retrieval_health",
    "timing",
    "edge_type_registry",
)

#: Each maintenance-surface parameter whose REST operation validates a request
#: field, with that field.
_MAINTENANCE_REQUEST_FIELDS: Final[dict[tuple[str, str], tuple[type, str]]] = {
    ("create_vault", "config"): (CreateVaultRequest, "config"),
    ("export_projection", "output_path"): (ExportProjectionRequest, "output_path"),
    ("optimize_vault_content_store", "cleanup_older_than_days"): (
        OptimizeContentStoreRequest,
        "cleanup_older_than_days",
    ),
    ("recompute_deferred_vault_abstracts", "include_pdf"): (ReabstractRequest, "include_pdf"),
    **{
        ("update_accepted_source_drift", field): (SourceDriftAcceptanceRequest, field)
        for field in ("confirmed", "reason", "review", "reprocessing_decision")
    },
    ("restore_vault_source_file", "source"): (SourceFileRestoreRequest, "source"),
    ("restore_vault_source_file", "document_id"): (SourceFileRestoreRequest, "document_id"),
    ("restore_vault_source_file", "transfer_token"): (SourceFileRestoreRequest, "transfer_token"),
    ("restore_vault_source_file", "sha256"): (SourceFileRestoreRequest, "sha256"),
    ("update_vault_config", "dry_run"): (UpdateVaultConfigRequest, "dry_run"),
    ("update_vault_config", "expected_config_version"): (
        UpdateVaultConfigRequest,
        "expected_config_version",
    ),
    **{
        ("update_vault_config", section): (UpdateVaultConfigRequest, section)
        for section in _CONFIG_SECTIONS
    },
    ("verify_vault_source_files", "check_hashes"): (SourceFileIntegrityRequest, "check_hashes"),
    ("verify_vault_source_files", "document_ids"): (SourceFileIntegrityRequest, "document_ids"),
}

#: A phrase each MCP-only supplement carries, by parameter. A supplement the
#: prefix match cannot see: dropping one leaves the field's text intact.
_MCP_SUPPLEMENT_MARKERS: Final[dict[tuple[str, str], str]] = {
    ("create_vault", "config"): "get_default_vault_config",
    ("update_vault_config", "edge_type_registry"): "resolution_policy",
    ("restore_vault_source_file", "source"): "refused deliveries",
    ("restore_vault_source_file", "transfer_token"): "no second upload",
    ("restore_vault_source_file", "sha256"): "completion call",
}

#: Maintenance-surface parameters with no request-body field to derive from,
#: each with the reason. A path or query parameter is described on its own.
_MAINTENANCE_AUTHORED_PARAMETERS: Final[dict[tuple[str, str], str]] = {
    ("get_source_drift_preview", "document_id"): "a path parameter on the REST route",
    ("update_accepted_source_drift", "document_id"): "a path parameter on the REST route",
    ("export_projection", "document_id"): "a path parameter on the REST route",
    ("get_default_vault_config", "vault_id"): "names a vault that need not exist",
    ("update_vault_config", "force"): "a query parameter on the REST route",
}


@pytest.mark.parametrize(("tool_name", "parameter"), sorted(_MAINTENANCE_REQUEST_FIELDS))
def test_maintenance_parameters_publish_their_request_field(tool_name: str, parameter: str):
    """A parameter the REST operation also validates is described by that field.

    The parameter is described once, for both surfaces: the published text
    opens with the request field's own description, and anything after it is
    an MCP-only supplement.

    Anti-coincidental-pass: this is a prefix match on the field's text, not a
    similarity, so a hand-written paraphrase of the field fails. A supplement is
    held by its marker, read only after the field's text, so a supplement
    dropped while the field's text survives fails too.
    """
    model, field = _MAINTENANCE_REQUEST_FIELDS[(tool_name, parameter)]
    tool = published_tools_on("sage_maint")[tool_name]
    published = parameter_descriptions(tool.parameters)[parameter]
    expected = model.model_fields[field].description
    assert expected, f"{model.__name__}.{field} has no description"
    assert published.startswith(expected), (
        f"{tool_name}.{parameter} does not publish {model.__name__}.{field}'s description"
    )
    marker = _MCP_SUPPLEMENT_MARKERS.get((tool_name, parameter))
    if marker is not None:
        supplement = published[len(expected) :]
        assert marker in supplement, (
            f"{tool_name}.{parameter} lost its MCP-only supplement ({marker!r})"
        )
        assert marker not in expected, f"{marker!r} would be found in the field's own text"


def test_maintenance_parameter_classification_is_exhaustive():
    """Every maintenance parameter is either derived or named as authored.

    Read from the live surface, so a parameter added later, or a tool moved
    onto the surface, is classified before it can publish text written twice.
    ``vault_id`` is the shared vault parameter and is not per-tool.
    """
    live = {
        (name, parameter)
        for name, tool in published_tools_on("sage_maint").items()
        for parameter in tool.parameters.get("properties") or {}
        if parameter != "vault_id" or name == "get_default_vault_config"
    }
    assert live, "the maintenance surface publishes no parameters"
    tools = published_tools_on("sage_maint")
    supplemented = {
        (name, parameter)
        for (name, parameter), (model, field) in _MAINTENANCE_REQUEST_FIELDS.items()
        if parameter_descriptions(tools[name].parameters)[parameter]
        != model.model_fields[field].description
    }
    assert supplemented == set(_MCP_SUPPLEMENT_MARKERS), (
        f"supplements without a marker: {sorted(supplemented - set(_MCP_SUPPLEMENT_MARKERS))}; "
        f"markers without a supplement: {sorted(set(_MCP_SUPPLEMENT_MARKERS) - supplemented)}"
    )
    both = set(_MAINTENANCE_REQUEST_FIELDS) & set(_MAINTENANCE_AUTHORED_PARAMETERS)
    assert not both, f"classified as both derived and authored: {sorted(both)}"
    classified = set(_MAINTENANCE_REQUEST_FIELDS) | set(_MAINTENANCE_AUTHORED_PARAMETERS)
    assert live == classified, (
        f"unclassified: {sorted(live - classified)}; stale: {sorted(classified - live)}"
    )


def test_update_vault_config_edge_type_registry_names_every_entry_field() -> None:
    from sage.models.edge_registry import AuxiliaryEdge

    tool = published_tools_on("sage_maint")["update_vault_config"]
    name = "edge_type_registry"
    description = parameter_descriptions(tool.parameters)[name]
    field = UpdateVaultConfigRequest.model_fields[name].description
    assert field and description.startswith(field)
    supplement = description[len(field) :]
    for key in AuxiliaryEdge.model_fields:
        assert key in supplement
    for policy in get_args(AuxiliaryEdge.model_fields["resolution_policy"].annotation):
        assert policy in supplement
    schema = tool.parameters["properties"][name]
    assert schema["type"] == "object" and "properties" not in schema


def test_reload_vault_validation_refusal_names_the_stored_configuration() -> None:
    description = published_tools_on("sage_maint")["reload_vault"].description
    assert "YAML" not in description
    assert "stored configuration failed validation" in " ".join(description.split())


def test_update_vault_config_states_the_vault_id_rule_on_both_surfaces() -> None:
    from tests.sage.test_mcp_docstring_disclosure_parity import _surfaces_for

    for text in _surfaces_for("sage_core", "update_vault_config")[:2]:
        prose = " ".join(text.split())
        assert "only on create" not in prose
        assert "must include the current vault.id" in prose


def test_reviewed_source_reprocessing_decision_publishes_its_length_bound():
    tool = published_tools_on("sage_maint")["update_accepted_source_drift"]
    published = tool.parameters["properties"]["reprocessing_decision"]
    request = SourceDriftAcceptanceRequest.model_json_schema()
    rest_constraint = next(
        branch["maxLength"]
        for branch in request["properties"]["reprocessing_decision"]["anyOf"]
        if branch["type"] == "string"
    )
    assert published["maxLength"] == rest_constraint == 512
