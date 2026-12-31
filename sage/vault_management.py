"""Shared helpers for vault-config validation and persistence.

Consumed by the vault registry and per-vault config services (under
sage/services/) so vault creation and update behavior is defined in one
place. Default-config generation lives on VaultRegistryService.
"""

import os
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import jsonschema
import yaml
from pydantic import ValidationError

from sage.api.errors import (
    EdgeTypeInUseError,
    EdgeTypePolicyChangeRefusedError,
    VaultConfigValidationError,
)
from sage.config import STORED_CONFIG_CONTEXT, VaultConfig
from sage.metadata_schema_references import unresolved_references
from sage.models.edge_registry import AuxiliaryDefinitionChange, EdgeTypeRegistry
from sage.models.schemas import EdgeDefinition

_REQUIRED_SECTIONS = (
    "vault",
    "document_types",
    "lifecycle",
    "metadata_extraction",
    "edge_inference",
)
_OPTIONAL_SECTIONS = (
    "adapter_defaults",
    "abstraction",
    "retrieval_health",
    "timing",
    "edge_type_registry",
)
_ALL_SECTIONS = _REQUIRED_SECTIONS + _OPTIONAL_SECTIONS

_VAULTS_ROOT = Path("~/sage_vaults").expanduser()


def default_vault_root() -> Path:
    """Return the default vault root: ``$SAGE_VAULT_ROOT`` else ``_VAULTS_ROOT``.

    The single resolution point the filesystem vault-source binding uses when a
    caller injects no explicit root (CAS-ADR-043), mirroring the discovery root
    the transport lifespans resolve from ``--vault-root`` / ``SAGE_VAULT_ROOT`` /
    the ``~/sage_vaults`` default. The fallback is the module-level
    ``_VAULTS_ROOT`` (not a fresh literal) so the same redirect point existing
    callers and tests already use stays authoritative.

    This is the codebase's only read of ``_VAULTS_ROOT``, and deliberately so:
    every other root consumer resolves through :func:`bound_vault_root` or
    through this function, which keeps the constant a single redirect point
    rather than a location several modules can reach independently. A caller
    that needs the default root asks here; one that needs the root the process
    is actually bound to asks :func:`bound_vault_root`. Reading the constant
    directly is neither, and reintroduces the divergence between a served path
    and the process's own binding that CAS-ADR-043 exists to prevent.
    """
    env = os.environ.get("SAGE_VAULT_ROOT")
    return Path(env).expanduser() if env else _VAULTS_ROOT


def bound_vault_root() -> Path:
    """Return the vault root this process is bound to.

    Resolution order: the root the active transport lifespan published, else
    ``default_vault_root()`` (``$SAGE_VAULT_ROOT``, else the module-level
    ``_VAULTS_ROOT``). The lifespan-published root is the authority whenever one
    exists, because it is what discovery and the vault-source binding already
    resolved from ``--vault-root`` / ``SAGE_VAULT_ROOT`` / the default
    (CAS-ADR-043); falling back to the default chain covers the callers that run
    without a lifespan at all -- repo scripts, in-process mounts, and
    injected-config paths.

    The import is function-local because ``sage.mcp_init`` sits above this
    module: resolving it at call time keeps the dependency one-directional at
    import time.
    """
    from sage.mcp_init import get_vault_root

    return get_vault_root() or default_vault_root()


def config_refusal(exc: Exception) -> VaultConfigValidationError:
    """Translate a configuration parse or validation failure into a refusal.

    One translator for every caller that turns a declaration into a
    ``VaultConfig``, whether it validates a dict in hand or reads the
    declaration back through a vault-source store. Each accepted cause names
    what a caller has to correct: a field and its message, the schema path
    inside ``metadata_schema``, or the YAML parse position. Anything else is
    re-raised by the caller rather than described as a configuration error.
    """
    if isinstance(exc, ValidationError):
        return VaultConfigValidationError([_describe_error(e) for e in exc.errors()])
    if isinstance(exc, jsonschema.SchemaError):
        path_str = ".".join(str(p) for p in exc.path) or "<root>"
        return VaultConfigValidationError(
            [f"document_types.metadata_schema {path_str}: {exc.message}"]
        )
    if isinstance(exc, yaml.YAMLError):
        return VaultConfigValidationError([f"declaration is not valid YAML: {exc}"])
    raise TypeError(f"not a configuration failure: {type(exc).__name__}")


def _describe_error(error: Mapping[str, Any]) -> str:
    """Render one Pydantic error as ``<location>: <message>``.

    A model-level error has no location, so it renders as its message alone,
    and a ``ValueError`` raised there as the raised text without Pydantic's
    ``Value error,`` preamble: the text already names what it refuses.
    """
    location = ".".join(str(p) for p in error["loc"])
    if location:
        return f"{location}: {error['msg']}"
    raised = error.get("ctx", {}).get("error")
    if error["type"] == "value_error" and raised is not None:
        return str(raised)
    return error["msg"]


#: The failures :func:`config_refusal` translates. A caller catches exactly
#: these and lets anything else propagate.
CONFIG_FAILURES: tuple[type[Exception], ...] = (
    ValidationError,
    jsonschema.SchemaError,
    yaml.YAMLError,
)


def _validate_config(config_dict: dict) -> VaultConfig:
    """Validate a config dict, raising VaultConfigValidationError on failure.

    The tier3 validator cache is built by ``VaultConfig.model_post_init``
    during ``model_validate``; a malformed ``metadata_schema`` therefore
    surfaces here at vault-create / update_config time rather than at the
    first ingest call. A retired section is refused here rather than
    warned about: this path validates a request, not a stored configuration.
    So is a ``metadata_schema`` reference that resolves to nothing the schema
    may refer to.
    """
    try:
        config = VaultConfig.model_validate(config_dict, extra="forbid")
    except (ValidationError, jsonschema.SchemaError) as exc:
        raise config_refusal(exc) from exc
    unresolved = [
        f"document_types.metadata_schema of {entry.value!r}: reference {reference!r} "
        "is not part of the schema; only references within it are resolved"
        for entry in config.document_types.doc_types
        if entry.metadata_schema is not None
        for reference in unresolved_references(entry.metadata_schema)
    ]
    if unresolved:
        raise VaultConfigValidationError(unresolved)
    return config


def plan_auxiliary_definitions(
    config: VaultConfig, definitions: list[EdgeDefinition], *, replace: bool
) -> tuple[EdgeTypeRegistry, list[AuxiliaryDefinitionChange], dict[str, list[str]]]:
    """Classify changes and validate the merged configuration's references."""
    current = {item.edge_type: item for item in definitions if item.origin == "auxiliary"}
    fixed = {item.edge_type: item for item in definitions if item.origin != "auxiliary"}
    requested = (
        {item.edge_type: item for item in config.edge_type_registry.definitions()}
        if replace
        else current
    )
    shadowed = sorted(fixed.keys() & requested.keys())
    if shadowed:
        raise VaultConfigValidationError(
            [f"Standard or reserved edge type {name!r} cannot be declared" for name in shadowed]
        )
    changes = [
        AuxiliaryDefinitionChange(name, current.get(name), requested.get(name))
        for name in sorted(current.keys() | requested.keys())
        if current.get(name) != requested.get(name)
    ]
    from sage.services.edge_inference_rules import inference_rule_issue

    references = config.edge_type_references()
    registry = EdgeTypeRegistry.from_definitions([*fixed.values(), *requested.values()])
    undefined = []
    for name in sorted(references.keys() - (current.keys() - requested.keys())):
        issue = inference_rule_issue(name, registry)
        if issue is not None and issue[0] == "undeclared_edge_type":
            undefined.extend(
                f"{location}: undefined edge type {name!r}" for location in references[name]
            )
    if undefined:
        raise VaultConfigValidationError(undefined)
    return (
        registry,
        changes,
        references,
    )


def auxiliary_use_refusal(
    change: AuxiliaryDefinitionChange, edge_count: int, staged_count: int, references: list[str]
) -> EdgeTypeInUseError | EdgeTypePolicyChangeRefusedError:
    if change.current is not None and change.requested is not None:
        return EdgeTypePolicyChangeRefusedError(
            change.name,
            edge_count,
            staged_count,
            references,
            change.current.resolution_policy,
            change.requested.resolution_policy,
        )
    return EdgeTypeInUseError(change.name, edge_count, staged_count, references)


def _assert_unique_index_names_storable(
    config: VaultConfig, previous: VaultConfig | None = None
) -> None:
    """Refuse a ``unique_keys`` entry whose index name the store cannot hold.

    The store lowercases an index name and truncates it at
    :data:`MAX_STORED_INDEX_NAME_BYTES` bytes, so an entry whose name runs
    longer, or folds to the same name as another entry's, would share one
    index with a different declaration (CAS-ADR-031). Only an entry the request
    adds is held to the rule, so a vault declared before it keeps accepting
    edits. Raises :class:`VaultConfigValidationError` naming each offending
    entry, before anything is written.
    """
    from sage.storage.tier3_uniqueness import (
        MAX_STORED_INDEX_NAME_BYTES,
        stored_index_name,
        tier3_unique_index_name,
    )

    def pairs(cfg: VaultConfig) -> list[tuple[str, str]]:
        return [
            (dt.value, field)
            for dt in cfg.document_types.doc_types
            for field in dt.unique_keys or []
        ]

    before = set(pairs(previous)) if previous is not None else set()
    holders: dict[str, tuple[str, str]] = {}
    errors: list[str] = []
    for doc_type, field in pairs(config):
        name = tier3_unique_index_name(doc_type, field)
        stored = stored_index_name(name)
        added = (doc_type, field) not in before
        if added and len(name.encode()) > MAX_STORED_INDEX_NAME_BYTES:
            errors.append(
                f"document_types.{doc_type}.unique_keys: {field!r} gives the index name "
                f"{name!r}, longer than {MAX_STORED_INDEX_NAME_BYTES} bytes; shorten the "
                "doc_type or field name"
            )
        other = holders.setdefault(stored, (doc_type, field))
        if added and other != (doc_type, field):
            errors.append(
                f"document_types.{doc_type}.unique_keys: {field!r} shares its index name "
                f"with {other[0]}.{other[1]}"
            )
    if errors:
        raise VaultConfigValidationError(errors)


def _assert_roots_within_bound_root(
    config: VaultConfig, previous: VaultConfig | None = None
) -> None:
    """Require each vault root a request sets to lie under the bound vault root.

    ``storage_root`` and ``brain_root`` name where the server creates
    directories and reads source bytes, and ``timing.log_path`` names a file it
    opens and writes, so a request may only place them strictly under
    :func:`bound_vault_root`, resolved through links. Against a
    ``previous`` configuration only a root the request changes is held to the
    rule, so a vault declared before it keeps accepting edits to its other
    settings. Raises :class:`VaultConfigValidationError` naming each offending
    field, before anything is created or written.
    """
    from sage.vault_source_binding import VaultRootEscapeError, resolve_and_assert_within_root

    root = bound_vault_root()
    errors: list[str] = []

    def paths(cfg: VaultConfig) -> dict[str, str | None]:
        return {
            "vault.storage_root": cfg.vault.storage_root,
            "vault.brain_root": cfg.vault.brain_root,
            "timing.log_path": cfg.timing.log_path,
        }

    before = paths(previous) if previous is not None else {}
    for field, value in paths(config).items():
        if value is None or (field in before and value == before[field]):
            continue
        try:
            resolve_and_assert_within_root(Path(value), root, display=value)
        except VaultRootEscapeError:
            errors.append(f"{field} must lie under the server's vault root")
    if errors:
        raise VaultConfigValidationError(errors)


async def _check_destructive_changes(
    old_config: VaultConfig,
    new_config: VaultConfig,
    count_documents: Callable[[], Awaitable[list[tuple[str | None, str | None, int]]]],
) -> list[str]:
    """Return warnings for removed doc_types or states, and narrowed state scopes,
    that would affect existing documents."""
    warnings: list[str] = []

    old_doc_types = {dt.value for dt in old_config.document_types.doc_types}
    new_doc_types = {dt.value for dt in new_config.document_types.doc_types}
    removed_doc_types = old_doc_types - new_doc_types
    old_states = {s.value for s in old_config.lifecycle.states}
    new_states = {s.value for s in new_config.lifecycle.states}
    removed_states = old_states - new_states
    # A state newly scoped, or scoped more narrowly, strands the documents
    # already in it whose doc_type the new scope excludes: no transition may
    # move them, and nothing names the configuration as the cause
    # (CAS-ADR-054). The scan runs only when some kept state's scope narrowed.
    narrowed: dict[str, set[str]] = {}
    for state in new_config.lifecycle.states:
        if state.value not in old_states or state.doc_types is None:
            continue
        old_scope = old_config.lifecycle.state_scope(state.value)
        if old_scope is None or not set(old_scope) <= set(state.doc_types):
            narrowed[state.value] = set(state.doc_types)
    if not (removed_doc_types or removed_states or narrowed):
        return []
    counts = await count_documents()
    for dt in sorted(removed_doc_types):
        n = sum(n for kind, _, n in counts if kind == dt)
        if n:
            warnings.append(f"Removing doc_type '{dt}' would affect {n} document(s)")
    for st in sorted(removed_states):
        n = sum(n for _, state, n in counts if state == st)
        if n:
            warnings.append(f"Removing lifecycle state '{st}' would affect {n} document(s)")
    if narrowed:
        stranded: dict[str, int] = {}
        for kind, state, count in counts:
            if state is not None and state in narrowed and kind not in narrowed[state]:
                stranded[state] = stranded.get(state, 0) + count
        for st in sorted(stranded):
            warnings.append(
                f"Scoping lifecycle state '{st}' to doc_type(s) "
                f"{', '.join(sorted(narrowed[st]))} would strand {stranded[st]} document(s) "
                "of other doc_types in it"
            )

    return warnings


def vault_dir_for_vault(vault_id: str) -> Path:
    """Return the vault's directory under the bound root."""
    return bound_vault_root() / vault_id


async def load_vault_config_by_id(vault_id: str) -> VaultConfig | None:
    """Load a vault's configuration using the maintenance process's stack config."""
    from sage.mcp_init import load_stack_config_or_default, resolve_stack_storage_provisioner

    provisioner = resolve_stack_storage_provisioner(load_stack_config_or_default())
    row = await provisioner.read_vault_config(vault_id)
    if row is None:
        return None
    return VaultConfig.model_validate(row[0], context=STORED_CONFIG_CONTEXT)
