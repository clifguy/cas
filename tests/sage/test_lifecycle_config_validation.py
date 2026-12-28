"""`base_states_required` is enforced, not merely declared.

`LifecycleConfig` validates two layers on construction. Unconditionally,
the ingestion pseudo-row must be well-formed: exactly one `(new)` row, its
action `ingest`, its target a declared state, and `ingest` appearing on no
other row — the invariants that keep the ingest landing state readable and
the action non-invocable. When `base_states_required` is true (the
default), the base states must be declared and each base action used by at
least one transition, which is the promise the flag's description has
always made.

Action presence is checked rather than exact base rows: a vault may route
a base action through extra or different states (extra supersede sources,
a non-`active` ingest landing state) without tripping the validator.

Strictness is contextual: direct validation (the create/update API paths)
rejects a violating configuration. Stored validation warns and loads it so
an existing vault stays available for repair. The YAML fixture helper
exercises the same stored validation context.
The structural subset of the invariants is also expressed in
`docs/fs/sage/lifecycle.schema.json`; the schema-parity tests here keep
the two surfaces from drifting apart.
"""

import copy
import json
import logging
from pathlib import Path

import jsonschema
import pytest
import yaml
from pydantic import ValidationError

from sage.config import VaultConfig, document_scope
from sage.models.displacement import Displacement
from tests.helpers.vault_config_file import load_vault_config

_LIFECYCLE_SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[2] / "docs" / "fs" / "sage" / "lifecycle.schema.json"
    ).read_text()
)


def _lifecycle_variant(config_dict: dict) -> dict:
    return copy.deepcopy(config_dict)


def test_base_required_rejects_missing_base_state(minimal_vault_config_dict):
    """Dropping a base state fails validation, naming the state."""
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["states"] = [
        s for s in mutated["lifecycle"]["states"] if s["value"] != "completed"
    ]
    mutated["lifecycle"]["transitions"] = [
        t
        for t in mutated["lifecycle"]["transitions"]
        if "completed" not in (t["from_state"], t["to_state"])
    ]
    with pytest.raises(ValidationError, match="completed"):
        VaultConfig.model_validate(mutated)


def test_base_required_rejects_missing_base_action(minimal_vault_config_dict):
    """Dropping every use of a base action fails validation, naming it."""
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["transitions"] = [
        t for t in mutated["lifecycle"]["transitions"] if t["action"] != "reactivate"
    ]
    with pytest.raises(ValidationError, match="reactivate"):
        VaultConfig.model_validate(mutated)


@pytest.mark.parametrize("base_required", [True, False])
def test_missing_new_row_rejected_under_both_flags(minimal_vault_config_dict, base_required):
    """The ingestion transition is required regardless of the flag.

    Without it the landing state is undefined, and a substituted default
    could land documents in a state the vault never declared — so the
    requirement is unconditional, not part of the base-required layer.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["base_states_required"] = base_required
    mutated["lifecycle"]["transitions"] = [
        t for t in mutated["lifecycle"]["transitions"] if t["from_state"] != "(new)"
    ]
    with pytest.raises(ValidationError, match=r"\(new\)"):
        VaultConfig.model_validate(mutated)


@pytest.mark.parametrize("base_required", [True, False])
def test_ingest_reserved_for_new_row(minimal_vault_config_dict, base_required):
    """`ingest` on any non-`(new)` row is rejected regardless of the flag.

    Such a row would make `ingest` user-invocable — enter the transition
    table and the known-action roster — which the `(new)` handling exists
    to prevent. Under `base_states_required: true` it would also satisfy
    the base-action presence check by accident, so only a dedicated rule
    excludes it.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["base_states_required"] = base_required
    mutated["lifecycle"]["transitions"].append(
        {"from_state": "archived", "action": "ingest", "to_state": "active"}
    )
    with pytest.raises(ValidationError, match="reserved"):
        VaultConfig.model_validate(mutated)


def test_on_disk_config_loads_leniently_with_warning(minimal_vault_config_dict, tmp_path, caplog):
    """A violating configuration already on disk loads with a warning.

    Rejecting it would drop the vault from the registry, unreachable by
    the surfaces that could repair it. The same dict fails direct
    validation, so the leniency is scoped to the load path — the pair of
    assertions excludes an implementation that simply stopped validating.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["transitions"] = [
        t for t in mutated["lifecycle"]["transitions"] if t["action"] != "supersede"
    ]
    with pytest.raises(ValidationError, match="supersede"):
        VaultConfig.model_validate(mutated)

    config_path = tmp_path / "vault_config.yaml"
    config_path.write_text(yaml.safe_dump(mutated))
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = load_vault_config(config_path)

    assert config.vault.id == mutated["vault"]["id"]
    assert any("supersede" in record.getMessage() for record in caplog.records), (
        "the lenient load must still surface the problem"
    )


def test_replacement_lifecycle_must_declare_a_satisfying_state(minimal_vault_config_dict):
    """`base_states_required: false` admits a full replacement lifecycle — once
    it says which of its states satisfies `depends_on`.

    A replacement lifecycle inherits no engine default: none of its states
    is `active` or `completed`, so leaving the field unset everywhere
    yields the empty set. The negative half catches that; the positive
    half excludes an implementation that rejects replacement lifecycles
    wholesale.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"] = {
        "base_states_required": False,
        "states": [
            {"value": "sentinel_state", "label": "Sentinel State", "is_terminal": True},
        ],
        "transitions": [
            {"from_state": "(new)", "action": "ingest", "to_state": "sentinel_state"},
        ],
    }
    with pytest.raises(ValidationError, match="satisfies_dependency"):
        VaultConfig.model_validate(mutated)

    mutated["lifecycle"]["states"][0]["satisfies_dependency"] = True
    config = VaultConfig.model_validate(mutated)
    assert config.lifecycle.base_states_required is False
    assert config.lifecycle.dependency_satisfying_states() == frozenset({"sentinel_state"})


@pytest.mark.parametrize("base_required", [True, False])
def test_new_row_must_land_in_declared_state(minimal_vault_config_dict, base_required):
    """The `(new)` row's target must be a declared state, whatever the flag."""
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["base_states_required"] = base_required
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "(new)":
            transition["to_state"] = "ghost"
    with pytest.raises(ValidationError, match="ghost"):
        VaultConfig.model_validate(mutated)


def test_multiple_new_rows_rejected(minimal_vault_config_dict):
    """Two `(new)` rows are ambiguous and rejected."""
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["transitions"].append(
        {"from_state": "(new)", "action": "ingest", "to_state": "archived"}
    )
    with pytest.raises(ValidationError, match=r"\(new\)"):
        VaultConfig.model_validate(mutated)


def test_new_row_action_must_be_ingest(minimal_vault_config_dict):
    """A `(new)` row carrying any action but `ingest` is rejected."""
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "(new)":
            transition["action"] = "file"
    with pytest.raises(ValidationError, match="ingest"):
        VaultConfig.model_validate(mutated)


def test_base_lifecycle_fixture_still_validates(minimal_config, extended_config):
    """The canonical fixtures pass both validator layers untouched.

    The blast-radius canary: a validator that over-reaches (exact base
    rows, forbidding extensions) trips here before it trips anywhere
    else in the suite.
    """
    assert minimal_config.lifecycle.base_states_required is True
    assert extended_config.lifecycle.base_states_required is True


def _schema_errors(lifecycle: dict) -> list[str]:
    validator = jsonschema.Draft202012Validator(_LIFECYCLE_SCHEMA)
    return [e.message for e in validator.iter_errors(lifecycle)]


def test_schema_expresses_the_new_row_invariants(minimal_vault_config_dict):
    """The JSON Schema carries the structural `(new)`-row invariants.

    Parity guard between the two authorities: the model enforces the
    invariants in Pydantic, and the schema must express the structural
    subset (exactly one `(new)` row, `ingest` reserved to it) rather than
    silently accepting what the model rejects. Each case asserts the
    schema itself fires, so a schema that dropped the constraints while
    the model kept them turns this red.
    """
    base = _lifecycle_variant(minimal_vault_config_dict)["lifecycle"]
    assert _schema_errors(base) == []

    duplicate = copy.deepcopy(base)
    duplicate["transitions"].append(
        {"from_state": "(new)", "action": "ingest", "to_state": "archived"}
    )
    assert _schema_errors(duplicate), "two '(new)' rows must fail maxContains"

    missing = copy.deepcopy(base)
    missing["transitions"] = [t for t in missing["transitions"] if t["from_state"] != "(new)"]
    assert _schema_errors(missing), "a missing '(new)' row must fail minContains"

    stray = copy.deepcopy(base)
    stray["transitions"].append(
        {"from_state": "archived", "action": "ingest", "to_state": "active"}
    )
    assert _schema_errors(stray), "'ingest' outside the '(new)' row must fail the item conditional"

    declared = copy.deepcopy(base)
    for state in declared["states"]:
        if state["value"] == "completed":
            state["satisfies_dependency"] = False
        if state["value"] == "active":
            state["satisfies_dependency"] = True
    assert _schema_errors(declared) == [], "satisfies_dependency declarations must validate"


@pytest.mark.parametrize("endpoint", ["to_state", "from_state"])
def test_transition_endpoint_must_be_declared_state(minimal_vault_config_dict, endpoint):
    """Every transition endpoint must name a declared state, not just `(new)`'s.

    Mutates a non-`(new)` row deliberately: the `(new)` row's target was
    already checked, so a test written there would pass against a
    validator that never looks past the ingestion row. A typo on any
    other row strands documents in a state with no valid actions,
    unrecoverable through the API.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "active" and transition["action"] == "archive":
            transition[endpoint] = "archved"
    with pytest.raises(ValidationError, match="archved"):
        VaultConfig.model_validate(mutated)


def test_to_state_may_not_be_the_new_pseudo_state(minimal_vault_config_dict):
    """`(new)` is sanctioned as a source only, never as a target.

    A transition landing a document in the ingestion pseudo-state would
    put it in a state the table drops on construction. An implementation
    that sanctions `(new)` on both endpoints passes the declared-state
    sweep and fails here.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "active" and transition["action"] == "archive":
            transition["to_state"] = "(new)"
    with pytest.raises(ValidationError, match=r"\(new\)"):
        VaultConfig.model_validate(mutated)


def test_endpoint_violation_loads_leniently_with_warning(
    minimal_vault_config_dict, tmp_path, caplog
):
    """An undeclared endpoint in the fixture warns under stored validation.

    Paired assertions, as with the base-action case: the same dict fails
    direct validation, so an implementation that simply stopped checking
    fails the first half and one that rejects everywhere fails the second.
    The surviving transition is asserted too: leniency means loading the
    file as written, so an implementation that warned and then quietly
    dropped or rewrote the offending row — leaving the loaded table
    different from the file the operator is about to repair — passes both
    halves and fails here.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "active" and transition["action"] == "archive":
            transition["to_state"] = "archved"
    with pytest.raises(ValidationError, match="archved"):
        VaultConfig.model_validate(mutated)

    config_path = tmp_path / "vault_config.yaml"
    config_path.write_text(yaml.safe_dump(mutated))
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = load_vault_config(config_path)

    assert config.vault.id == mutated["vault"]["id"]
    assert any(t.to_state == "archved" for t in config.lifecycle.transitions), (
        "the lenient load must keep the configuration as written, not repair it"
    )
    assert any("archved" in record.getMessage() for record in caplog.records), (
        "the lenient load must still name the offending state"
    )


def test_empty_dependency_satisfying_set_rejected(minimal_vault_config_dict):
    """A lifecycle where no state satisfies `depends_on` is rejected.

    Every `depends_on` precondition would fail permanently, with nothing
    naming the configuration as the cause — so the configuration surface
    is where it is caught.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    for state in mutated["lifecycle"]["states"]:
        if state["value"] in {"active", "completed"}:
            state["satisfies_dependency"] = False
    with pytest.raises(ValidationError, match="satisfies_dependency"):
        VaultConfig.model_validate(mutated)


def test_empty_satisfying_set_loads_leniently_with_warning(
    minimal_vault_config_dict, tmp_path, caplog
):
    """The same configuration on disk warns and loads.

    Same lenient-load posture the other layers take: a vault that cannot
    satisfy dependencies is still reachable by the surface that repairs it.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    for state in mutated["lifecycle"]["states"]:
        if state["value"] in {"active", "completed"}:
            state["satisfies_dependency"] = False

    config_path = tmp_path / "vault_config.yaml"
    config_path.write_text(yaml.safe_dump(mutated))
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = load_vault_config(config_path)

    assert config.lifecycle.dependency_satisfying_states() == frozenset()
    assert any("satisfies_dependency" in record.getMessage() for record in caplog.records), (
        "the lenient load must still name the cause"
    )


def test_schema_expresses_transition_endpoint_patterns(minimal_vault_config_dict):
    """The schema carries the endpoint shapes it can express, and no more.

    `to_state` is always a real state identifier and `from_state` is that
    or the `(new)` literal, both expressible as patterns. Whether an
    endpoint is *declared* is cross-array referential integrity, which
    JSON Schema cannot state — the final case pins that division so the
    two authorities are not read as diverging.
    """
    base = _lifecycle_variant(minimal_vault_config_dict)["lifecycle"]
    assert _schema_errors(base) == []

    landing_in_pseudo_state = copy.deepcopy(base)
    for transition in landing_in_pseudo_state["transitions"]:
        if transition["from_state"] == "active" and transition["action"] == "archive":
            transition["to_state"] = "(new)"
    assert _schema_errors(landing_in_pseudo_state), "'(new)' as a target must fail the pattern"

    malformed_source = copy.deepcopy(base)
    for transition in malformed_source["transitions"]:
        if transition["from_state"] == "active" and transition["action"] == "archive":
            transition["from_state"] = "Not A State"
    assert _schema_errors(malformed_source), "a malformed source identifier must fail the pattern"

    undeclared = copy.deepcopy(base)
    for transition in undeclared["transitions"]:
        if transition["from_state"] == "active" and transition["action"] == "archive":
            transition["to_state"] = "archved"
    assert _schema_errors(undeclared) == [], "endpoint declaration is checked by the model"


def test_schema_expresses_doc_type_scoping_shape(minimal_vault_config_dict):
    """The schema carries the shape of `doc_types` scoping, and no more.

    A state and a non-ingestion transition may each carry a non-empty,
    duplicate-free list of doc_type identifiers; the `(new)` row may not
    carry one, being the single ingest row for every doc_type. Whether a
    listed doc_type is *declared* reads the `document_types` section, which
    this schema cannot see -- the final case pins that division.
    """
    base = _lifecycle_variant(minimal_vault_config_dict)["lifecycle"]
    scoped = copy.deepcopy(base)
    scoped["states"].append({"value": "blocked", "label": "Blocked", "doc_types": ["note"]})
    scoped["transitions"].append(
        {"from_state": "active", "action": "block", "to_state": "blocked", "doc_types": ["note"]}
    )
    assert _schema_errors(scoped) == []

    def _with_scope(value) -> dict:
        variant = copy.deepcopy(scoped)
        variant["states"][-1]["doc_types"] = value
        return variant

    assert _schema_errors(_with_scope([])), "an empty scope must fail minItems"
    assert _schema_errors(_with_scope(["note", "note"])), "a duplicate must fail uniqueItems"
    assert _schema_errors(_with_scope(["Not A Type"])), "a malformed identifier must fail"

    scoped_ingest = copy.deepcopy(scoped)
    for transition in scoped_ingest["transitions"]:
        if transition["from_state"] == "(new)":
            transition["doc_types"] = ["note"]
    assert _schema_errors(scoped_ingest), "the '(new)' row must not carry doc_types"

    assert _schema_errors(_with_scope(["ghost"])) == [], (
        "doc_type declaration is checked by the model"
    )


def _draft_landing_variant(config_dict: dict) -> dict:
    """A configuration landing ingest in a state that cannot be superseded.

    Valid on every rejecting rule the validator carries — the base states
    are declared, all five base actions are used, every endpoint names a
    declared state, and the dependency-satisfying set is non-empty — so
    the landing-state advisory is the only thing it can trip.
    """
    mutated = _lifecycle_variant(config_dict)
    mutated["lifecycle"]["states"].append({"value": "draft", "label": "Draft"})
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "(new)":
            transition["to_state"] = "draft"
    mutated["lifecycle"]["transitions"].append(
        {"from_state": "draft", "action": "activate", "to_state": "active"}
    )
    return mutated


def _landing_advisories(records) -> list[str]:
    return [r.getMessage() for r in records if "ingest landing state" in r.getMessage()]


def test_landing_state_without_supersede_is_advisory_not_rejection(
    minimal_vault_config_dict, caplog
):
    """A landing state no supersede transition leaves is advised, not refused.

    The vault lands new documents in `draft`, which no `supersede` row
    leaves, so a freshly ingested document is not supersedable until it
    is transitioned out — worth surfacing, but a shape the lifecycle
    vocabulary sanctions (CAS-ADR-047), so refusing it would make
    unconstructible through the write surfaces exactly what the
    configuration is entitled to declare. That is what the two halves
    pin: strict validation *returns*, and still warns. An implementation
    that filed this among the rejecting problems passes the warning half
    and fails the first.

    Two further rivals pass this test alone and are excluded elsewhere in
    this file: one that advises unconditionally (caught by the
    base-lifecycle negative control), and one that tests the landing
    state against the `active` literal rather than against the states
    supersede leaves (caught by the review-landing case below, the only
    configuration here that lands outside `active` and still permits
    supersede).
    """
    mutated = _draft_landing_variant(minimal_vault_config_dict)
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = VaultConfig.model_validate(mutated)

    assert config.lifecycle.dependency_satisfying_states() == frozenset({"active", "completed"})
    advisories = _landing_advisories(caplog.records)
    assert advisories, "a non-supersedable landing state must be surfaced"
    assert any("draft" in message and "supersede" in message for message in advisories), (
        f"the advisory must name the landing state and the action: {advisories}"
    )


def test_landing_state_advisory_also_fires_on_the_lenient_load_path(
    minimal_vault_config_dict, tmp_path, caplog
):
    """The same configuration on disk carries the same advisory.

    The advisory is a property of the declaration, not of the surface it
    arrived through, so the lenient load path must not be the quieter
    one.
    """
    mutated = _draft_landing_variant(minimal_vault_config_dict)
    config_path = tmp_path / "vault_config.yaml"
    config_path.write_text(yaml.safe_dump(mutated))
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = load_vault_config(config_path)

    assert config.vault.id == mutated["vault"]["id"]
    advisories = _landing_advisories(caplog.records)
    assert any("draft" in message for message in advisories), (
        f"the lenient load must carry the advisory too: {advisories}"
    )


def test_base_lifecycle_emits_no_landing_state_advisory(
    minimal_vault_config_dict, extended_vault_config_dict, caplog
):
    """The canonical fixtures land in a state supersede leaves, and stay quiet.

    The negative control: an advisory appended unconditionally passes
    both positive cases above and fails here.
    """
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        VaultConfig.model_validate(minimal_vault_config_dict)
        VaultConfig.model_validate(extended_vault_config_dict)

    assert _landing_advisories(caplog.records) == []


def test_landing_state_advisory_silent_when_new_row_is_malformed(minimal_vault_config_dict, caplog):
    """With no `(new)` row there is no landing state to advise about.

    The advisory reads the `(new)` row's target, so it has to stand down
    when that row is absent rather than reaching into an empty list. The
    rejection for the missing row is what the operator gets.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["transitions"] = [
        t for t in mutated["lifecycle"]["transitions"] if t["from_state"] != "(new)"
    ]
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        with pytest.raises(ValidationError, match=r"\(new\)"):
            VaultConfig.model_validate(mutated)

    assert _landing_advisories(caplog.records) == []


def test_non_active_landing_state_that_permits_supersede_is_not_advised(
    minimal_vault_config_dict, caplog
):
    """A landing state outside the base lifecycle's choice is fine if supersede leaves it.

    The discriminating case for the advisory's predicate. Both this
    configuration and the one above land ingest somewhere other than
    `active`; only the other lacks a `supersede` row from the landing
    state. An implementation testing the landing state against the
    `active` literal — rather than against the states supersede actually
    leaves — advises on both and passes every other test in this file,
    including the base-lifecycle negative control, because that control
    does land in `active`.
    """
    mutated = _lifecycle_variant(minimal_vault_config_dict)
    mutated["lifecycle"]["states"].append({"value": "review", "label": "Review"})
    for transition in mutated["lifecycle"]["transitions"]:
        if transition["from_state"] == "(new)":
            transition["to_state"] = "review"
    mutated["lifecycle"]["transitions"].extend(
        [
            {"from_state": "review", "action": "activate", "to_state": "active"},
            {
                "from_state": "review",
                "action": "supersede",
                "to_state": "archived",
                "creates_edge": "supersedes",
            },
        ]
    )
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = VaultConfig.model_validate(mutated)

    # `relocated` survives too, and correctly: the set answers "was this
    # document retired by a newer version", and a relocated one was not.
    # What retired it is the move, which no supersession landed. A
    # re-ingest that picks it as predecessor on that basis is then refused
    # by the transition table, which permits no supersede out of the
    # state -- a refusal rather than a silent wrong pick.
    assert config.lifecycle.supersession_surviving_states() == frozenset(
        {"active", "completed", "review", "relocated"}
    )
    assert _landing_advisories(caplog.records) == []


def test_only_the_relocate_action_may_land_a_document_in_relocated(minimal_vault_config_dict):
    """A second way into `relocated` is refused, in both directions.

    The pointer is required on the transition that lands a document in
    this state, so an action reaching it by another name would land one
    there carrying nothing -- a document in a terminal state naming
    nowhere, with no way out. The reservation runs the other way too: the
    action landing elsewhere would stamp a relocation pointer onto a
    document that has not relocated and can still be reactivated.

    Both arms were reachable configurations before this refusal existed,
    and both were confirmed by probe rather than inferred. The unmodified
    table validating is what keeps this from passing on a validator that
    refuses everything.
    """
    assert VaultConfig.model_validate(minimal_vault_config_dict) is not None
    lifecycle = minimal_vault_config_dict["lifecycle"]

    aliased_entry = {
        **minimal_vault_config_dict,
        "lifecycle": {
            **lifecycle,
            "transitions": [
                *lifecycle["transitions"],
                {"from_state": "active", "action": "exile", "to_state": "relocated"},
            ],
        },
    }
    with pytest.raises(ValidationError, match="may land a document in 'relocated'"):
        VaultConfig.model_validate(aliased_entry)

    stray_landing = {
        **minimal_vault_config_dict,
        "lifecycle": {
            **lifecycle,
            "transitions": [
                *lifecycle["transitions"],
                {"from_state": "completed", "action": "relocate", "to_state": "archived"},
            ],
        },
    }
    with pytest.raises(ValidationError, match="may land only in 'relocated'"):
        VaultConfig.model_validate(stray_landing)


def test_relocated_may_not_be_declared_dependency_satisfying(minimal_vault_config_dict):
    """A vault may not opt `relocated` into satisfying a dependency.

    Every other state's dependency semantics are the vault's to declare,
    and this one is not: the document's live version is in another vault
    and nothing here resolves across that boundary, so a dependency on it
    can never actually be met. Without the refusal the flag is accepted
    and honoured, and a relocated target reports satisfied -- the opposite
    of what the decision, the specification and the tool docstring say.
    """
    lifecycle = minimal_vault_config_dict["lifecycle"]
    opted_in = {
        **minimal_vault_config_dict,
        "lifecycle": {
            **lifecycle,
            "states": [
                {**s, "satisfies_dependency": True} if s["value"] == "relocated" else s
                for s in lifecycle["states"]
            ],
        },
    }
    with pytest.raises(ValidationError, match="may not declare"):
        VaultConfig.model_validate(opted_in)

    # The same flag on a state the vault does own is still accepted, so
    # the refusal is about this state rather than about the field.
    other_state = {
        **minimal_vault_config_dict,
        "lifecycle": {
            **lifecycle,
            "states": [
                {**s, "satisfies_dependency": True} if s["value"] == "archived" else s
                for s in lifecycle["states"]
            ],
        },
    }
    config = VaultConfig.model_validate(other_state)
    assert "archived" in config.lifecycle.dependency_satisfying_states()

    # An explicit `false` on `relocated` is still accepted. Without this
    # arm a guard written `if state.satisfies_dependency is not None`
    # passes both arms above while refusing a vault that merely states
    # the engine default out loud.
    explicit_false = {
        **minimal_vault_config_dict,
        "lifecycle": {
            **lifecycle,
            "states": [
                {**s, "satisfies_dependency": False} if s["value"] == "relocated" else s
                for s in lifecycle["states"]
            ],
        },
    }
    permitted = VaultConfig.model_validate(explicit_false)
    assert "relocated" not in permitted.lifecycle.dependency_satisfying_states()


def test_terminal_states_derives_from_is_terminal(minimal_vault_config_dict):
    """The terminal set is the declared states carrying `is_terminal`.

    Derived rather than enumerated, so a vault that marks a
    domain-specific state terminal -- or declines to mark a base one --
    is read correctly. Callers that report only actionable work use this
    to exclude documents nothing further is expected of.

    Anti-coincidental-pass: the added state is deliberately one that no
    transition retires a document into, so a rival derivation reading
    the transition table -- the `supersede` landing states, which in the
    base lifecycle is also just `archived` -- returns the wrong set
    here. The removal arm closes the other side: an implementation that
    unions a hardcoded base set with the config-derived one keeps
    `archived` after its flag is cleared, and fails.
    """
    base = VaultConfig.model_validate(_lifecycle_variant(minimal_vault_config_dict))
    assert base.lifecycle.terminal_states() == frozenset({"archived", "relocated"})

    added = _lifecycle_variant(minimal_vault_config_dict)
    added["lifecycle"]["states"].append({"value": "filed", "label": "Filed", "is_terminal": True})
    added["lifecycle"]["transitions"].append(
        {"from_state": "active", "action": "file", "to_state": "filed"}
    )
    config = VaultConfig.model_validate(added)
    assert config.lifecycle.terminal_states() == frozenset({"archived", "filed", "relocated"})

    removed = _lifecycle_variant(minimal_vault_config_dict)
    for state in removed["lifecycle"]["states"]:
        if state["value"] == "archived":
            state["is_terminal"] = False
    config = VaultConfig.model_validate(removed)
    # `relocated` stays, because the engine refuses a configuration that
    # clears its flag -- so this arm now reads as "the state whose flag
    # the vault may clear leaves the set, the one it may not remains". A
    # hardcoded-base-union implementation still fails here, returning
    # `archived` alongside it, which is what the arm is for.
    assert config.lifecycle.terminal_states() == frozenset({"relocated"})


def test_displaced_states_on_the_base_lifecycle(minimal_vault_config_dict):
    """Superseded and relocated documents are displaced; finished ones are not.

    `completed` is finished work in good standing and must not read as
    displaced, while `archived` (where supersession lands) and `relocated`
    (the live version moved to another vault) both do.
    """
    lifecycle = VaultConfig.model_validate(minimal_vault_config_dict).lifecycle
    assert lifecycle.displaced_states() == frozenset({"archived", "relocated"})
    assert lifecycle.displaced_states("note") == frozenset({"archived", "relocated"})


def test_displaced_states_read_a_replacement_vocabulary(minimal_vault_config_dict):
    """A vault replacing the base lifecycle is read from its own transitions."""
    config = copy.deepcopy(minimal_vault_config_dict)
    config["lifecycle"] = {
        "base_states_required": False,
        "states": [
            {"value": "open", "label": "Open"},
            {"value": "done", "label": "Done", "satisfies_dependency": True},
            {"value": "retired", "label": "Retired", "is_terminal": True},
        ],
        "transitions": [
            {"from_state": "(new)", "action": "ingest", "to_state": "open"},
            {
                "from_state": "open",
                "action": "supersede",
                "to_state": "retired",
                "creates_edge": "supersedes",
            },
            {"from_state": "open", "action": "finish", "to_state": "done"},
        ],
    }
    lifecycle = VaultConfig.model_validate(config).lifecycle
    # No relocated state is declared, so none is reported.
    assert lifecycle.displaced_states() == frozenset({"retired"})


def test_displaced_states_are_scoped_per_doc_type(minimal_vault_config_dict):
    """A supersession scoped to one doc_type displaces only that doc_type."""
    config = copy.deepcopy(minimal_vault_config_dict)
    lifecycle_dict = config["lifecycle"]
    lifecycle_dict["states"].append({"value": "shelved", "label": "Shelved"})
    for row in lifecycle_dict["transitions"]:
        if row["action"] == "supersede":
            row["doc_types"] = ["note"]
    lifecycle_dict["transitions"].append(
        {
            "from_state": "active",
            "action": "supersede",
            "to_state": "shelved",
            "creates_edge": "supersedes",
            "doc_types": ["memo"],
        }
    )
    lifecycle = VaultConfig.model_validate(config).lifecycle
    assert lifecycle.displaced_states("memo") == frozenset({"shelved", "relocated"})
    assert lifecycle.displaced_states("note") == frozenset({"archived", "relocated"})
    # No doc_type asks for the vault as a whole.
    assert lifecycle.displaced_states() == frozenset({"archived", "shelved", "relocated"})
    # A search takes every doc_type's reading at once. A doc_type no supersession
    # names, and a document with none, are held to what every doc_type shares.
    displacement = lifecycle.displacement()
    assert displacement == Displacement(
        states=frozenset({"relocated"}),
        scoped=frozenset({("memo", "shelved"), ("note", "archived")}),
    )
    for doc_type in ("memo", "note", "unnamed", None):
        for state in lifecycle.states:
            assert displacement.covers(doc_type, state.value) == (
                state.value in lifecycle.displaced_states(document_scope(doc_type))
            ), (doc_type, state.value)


def test_displaced_states_ignore_terminality(extended_vault_config_dict):
    """Displacement is not terminality: `sealed` is terminal but no
    supersession lands in it, so it is not displaced."""
    lifecycle = VaultConfig.model_validate(extended_vault_config_dict).lifecycle
    assert "sealed" in lifecycle.terminal_states()
    assert lifecycle.displaced_states() == frozenset({"archived", "relocated"})
