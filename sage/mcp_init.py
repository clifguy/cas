"""Shared SAGE service initialization for FastAPI and MCP entry points."""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from sage import profiles
from sage.adapters.embedding_nomic import get_nomic_embedding_provider
from sage.adapters.interfaces import (
    AbstractionProvider,
    ContentStore,
    EmbeddingProvider,
    GraphStore,
)
from sage.adapters.stubs import StubAbstractionProvider
from sage.auth import TokenValidator, build_auth_validator
from sage.config import SageCoreConfig, StackAbstractionConfig, VaultConfig
from sage.instrumentation.timing import (
    NULL_QUERY_TIMER,
    NullQueryTimer,
    QueryTimer,
    TimingConfig,
    VaultTimingThread,
)
from sage.models.schemas import Tier3UniquenessActivation, Tier3UniquenessCollision
from sage.services._tier3_uniqueness import (
    Activation,
    activate_unique_pairs,
    collision_models,
    declared_unique_pairs,
    drop_undeclared_unique_indexes,
)
from sage.services.documents import DocumentsService
from sage.services.graph_ops import GraphOpsService
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.services.maintenance import MaintenanceService
from sage.services.metadata import MetadataService
from sage.services.retrieval import RetrievalService
from sage.services.staging_edges import StagingEdgesService
from sage.services.utilities import UtilitiesService
from sage.services.vault_config import VaultConfigService
from sage.source_adapters.registry import build_source_adapter_registry
from sage.storage.locks import DocumentLockManager
from sage.storage_binding import (
    VaultStorageHandle,
    VaultStorageProvisioner,
    build_stack_storage_provisioner,
)
from sage.vault_source_binding import (
    VaultSourceStore,
    build_stack_vault_source_store,
)

_logger = logging.getLogger(__name__)

# Loggers wired to the per-vault rotating file handler. Mostly latency
# records; the abstraction faithfulness record rides the same sink so a
# breach it reports survives past the process console.
_TIMING_LOGGER_NAMES = (
    "sage.storage.timing",
    "sage.content.timing",
    "sage.retrieval.timing",
    "sage.abstraction.timing",
    "sage.abstraction.faithfulness",
)


@dataclass
class _TimingHandlerRef:
    """Reference-count entry for a process-global timing-log handler.

    The timing loggers are process-global, but the
    ``RotatingFileHandler`` behind them is per-vault — keyed by the resolved
    ``timing.log`` path. Several ``SAGEServices`` can map to one path (a vault
    reload reuses its ``brain_root``), so the handler outlives any single
    services instance. Reference counting closes the open file handle exactly
    once, when the last holder of the path tears down.
    """

    handler: logging.handlers.RotatingFileHandler
    refcount: int


# Guards ``_timing_handlers``; install/release run inside synchronous critical
# sections so concurrent vault initialization (startup fan-out) stays correct.
_timing_handler_lock = threading.Lock()
# Reference-counted timing-log handlers, keyed by resolved (str) log path. The
# handlers attach to the process-global timing loggers, so their lifecycle
# spans more than one SAGEServices and needs cross-call coordination; this
# registry is that coordination point. Entries are created on first install
# and removed when the last reference is released.
_timing_handlers: dict[str, _TimingHandlerRef] = {}
# Resting ``propagate`` state of the timing loggers, captured when the first
# handler in the process attaches and restored when the last one detaches.
# Installing disables propagation, so without this the loggers would stay
# non-propagating for the life of the process even after every handler is
# gone. Keyed by logger name; empty whenever ``_timing_handlers`` is empty.
_saved_propagate: dict[str, bool] = {}


def _install_timing_handler(
    log_path: Path,
) -> logging.handlers.RotatingFileHandler:
    """Attach (or reuse) the per-vault timing handler under a reference count.

    The first caller for ``log_path`` opens a ``RotatingFileHandler`` on the
    file and attaches it to the timing loggers; later callers reuse that
    handler and bump its reference count. ``propagate`` is disabled on the
    timing loggers so records don't bubble up to the root logger (which would
    mix them into the normal app stream); the state it displaces is saved on
    the process's first install and restored by its last release. That
    snapshot is process-global rather than per-path because the loggers are
    shared: restoring when one vault detaches would re-enable propagation
    while another vault's handler is still attached.

    The open file handle is released only by the matching
    ``_release_timing_handler`` call that drops the count to zero, so a vault
    reload (which reuses the path) keeps logging across the swap and a failed
    reload leaves the surviving vault's handler intact.
    """
    key = str(log_path)
    with _timing_handler_lock:
        if not _timing_handlers:
            _saved_propagate.clear()
            _saved_propagate.update(
                {name: logging.getLogger(name).propagate for name in _TIMING_LOGGER_NAMES}
            )
        ref = _timing_handlers.get(key)
        if ref is None:
            handler = logging.handlers.RotatingFileHandler(
                key,
                maxBytes=50_000_000,
                backupCount=3,
            )
            handler.setLevel(logging.DEBUG)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            for name in _TIMING_LOGGER_NAMES:
                logger = logging.getLogger(name)
                logger.setLevel(logging.DEBUG)
                logger.addHandler(handler)
                logger.propagate = False
            ref = _TimingHandlerRef(handler=handler, refcount=0)
            _timing_handlers[key] = ref
        ref.refcount += 1
        return ref.handler


def _release_timing_handler(handler: logging.Handler | None) -> None:
    """Drop one reference to a per-vault timing handler; close it on the last.

    Inverse of ``_install_timing_handler``. Decrements the reference count for
    the entry holding ``handler``; on reaching zero it detaches the handler
    from the timing loggers and closes it, releasing the ``timing.log`` file
    handle. Detaching the process's last handler also restores the propagation
    state the first install displaced, so a logger does not stay
    non-propagating once nothing is writing it to a file any more.

    A ``None`` handler (timing disabled) or one already fully released is a
    no-op, so this is safe on any teardown path and safe to call more than
    once.
    """
    if handler is None:
        return
    with _timing_handler_lock:
        key = next(
            (k for k, ref in _timing_handlers.items() if ref.handler is handler),
            None,
        )
        if key is None:
            return
        ref = _timing_handlers[key]
        ref.refcount -= 1
        if ref.refcount > 0:
            return
        del _timing_handlers[key]
        for name in _TIMING_LOGGER_NAMES:
            logging.getLogger(name).removeHandler(handler)
        handler.close()
        if not _timing_handlers:
            for name, propagate in _saved_propagate.items():
                logging.getLogger(name).propagate = propagate
            _saved_propagate.clear()


def _build_vault_timers(
    timing: TimingConfig,
    brain_root: Path,
    vault_id: str,
) -> tuple[
    QueryTimer | NullQueryTimer,
    QueryTimer | NullQueryTimer,
    QueryTimer | NullQueryTimer,
    VaultTimingThread | None,
    logging.handlers.RotatingFileHandler | None,
]:
    """Construct the three per-layer QueryTimers and the flusher thread.

    Returns ``(storage, content, retrieval, thread, handler)``. When
    ``timing.enabled`` is False, all three are ``NULL_QUERY_TIMER`` and
    the thread/handler are ``None``.
    """
    if not timing.enabled:
        return NULL_QUERY_TIMER, NULL_QUERY_TIMER, NULL_QUERY_TIMER, None, None

    log_path = Path(timing.log_path) if timing.log_path else brain_root / "timing.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = _install_timing_handler(log_path)

    storage_timer = QueryTimer("sage.storage.timing", timing, "storage", vault_id)
    content_timer = QueryTimer("sage.content.timing", timing, "content", vault_id)
    retrieval_timer = QueryTimer("sage.retrieval.timing", timing, "retrieval", vault_id)
    flusher = VaultTimingThread(
        timers=[storage_timer, content_timer, retrieval_timer],
        interval_seconds=timing.summary_interval_seconds,
    )
    flusher.start()
    return storage_timer, content_timer, retrieval_timer, flusher, handler


if TYPE_CHECKING:
    from sage.models.edge_registry import EdgeTypeRegistry
    from sage.services.vault_registry import VaultRegistryService


@dataclass
class SAGEServices:
    """All initialized SAGE services for a single vault."""

    config: VaultConfig
    graph_store: GraphStore
    content_store: ContentStore
    lock_manager: DocumentLockManager
    lifecycle_service: LifecycleService
    metadata_service: MetadataService
    documents_service: DocumentsService
    ingestion_service: IngestionService
    graph_ops_service: GraphOpsService
    retrieval_service: RetrievalService
    utilities_service: UtilitiesService
    staging_edges_service: StagingEdgesService
    vault_config_service: VaultConfigService
    # CAS-ADR-029 pilot maintenance operation. None when initialize_services
    # was called without a registry_service (test paths that bypass the
    # lifespan); the production lifespan always supplies one.
    maintenance_service: MaintenanceService | None = None
    # Declared ``unique_keys`` values the load found already shared by more
    # than one chain head, so their indexes were not built (CAS-ADR-031 §5).
    # Writes those declarations govern are refused until they are resolved.
    tier3_uniqueness_collisions: list[Tier3UniquenessCollision] = field(default_factory=list)
    # The declarations whose index this load found or built, observed rather
    # than inferred from the absence of a collision.
    tier3_uniqueness_activations: list[Tier3UniquenessActivation] = field(default_factory=list)
    # Whether a reload reads the vault's stored configuration.
    from_declaration: bool = False
    # Test-only hook: when set, reload paths (reload_vault,
    # reload_vault_in_registry) re-invoke this factory with the vault's
    # brain_root instead of consulting the storage provisioner. Carried on
    # the services tuple so the factory survives across reloads without
    # adding module-level mutable state. None in production.
    content_store_factory: Callable[[Path], ContentStore] | None = None
    # Mirror of content_store_factory for the graph store: when set, reload
    # paths re-invoke this factory with the vault's brain_root instead of
    # consulting the storage provisioner. Carried on the services tuple so
    # the factory survives across reloads without module-level mutable state.
    # None in production.
    graph_store_factory: Callable[[Path], GraphStore] | None = None
    # Per-vault background flusher for query-timing summary records.
    # None when timing is disabled or when the content store was injected
    # without going through _build_vault_timers (test paths).
    timing_thread: VaultTimingThread | None = None
    # Per-vault rotating file handler behind the timing loggers. Held so
    # close_timing() can release the per-path reference and let the last holder
    # close the timing.log file handle on teardown. Shares the timing_thread's
    # lifecycle (both built by _build_vault_timers); None when timing is
    # disabled.
    timing_handler: logging.Handler | None = None
    # Handle for the durable-storage pair the storage provisioner opened for
    # this vault (CAS-ADR-042). Owns the backing resource — the per-vault
    # Postgres connection pool. None when the caller filled both store slots
    # itself, in which case the provisioner was never consulted.
    storage: "VaultStorageHandle | None" = None
    # Runs started by a streamed response, each held here until it ends: a run
    # finishes what it began after its client has gone.
    streamed_runs: set[asyncio.Task[None]] = field(default_factory=set)

    async def close_storage(self) -> None:
        """Close the graph store, then release the storage handle's resource.

        The graph-store close preserves the pre-seam teardown contract
        (injected stores included — every teardown path closed
        ``graph_store`` unconditionally); the handle close then releases the
        backing resource the provisioner opened (the pool, on the Postgres
        binding). Both closes are idempotent. Invoked from every vault
        teardown path in place of the former bare ``graph_store.close()``.
        """
        await self.graph_store.close()
        if self.storage is not None:
            await self.storage.close()

    @property
    def config_generation(self) -> int | None:
        """Generation of the configuration these services were built from."""
        return self.vault_config_service.config_generation

    @config_generation.setter
    def config_generation(self, value: int | None) -> None:
        self.vault_config_service.config_generation = value

    def close_timing(self) -> None:
        """Stop the timing flusher and release this vault's timing.log handle.

        Stops the per-vault ``VaultTimingThread`` (when running) and drops this
        vault's reference to the shared per-path timing handler, which closes
        the underlying ``timing.log`` file once the last referencing vault
        tears down. Idempotent: the handler reference is cleared after release,
        so a second call is a no-op. Invoked from every vault-teardown path —
        production lifespan shutdown, registry reload and create-rollback, the
        migration CLI, and the test context manager — so the file handle never
        outlives the services that opened it.
        """
        if self.timing_thread is not None:
            self.timing_thread.stop(timeout=1.0)
        _release_timing_handler(self.timing_handler)
        self.timing_handler = None


# Stack-wide SAGE Core API config (CAS-ADR-030). Loaded once at
# lifespan startup; nullable to support callers (tests, in-process FastAPI
# mounts) that construct services without invoking the standalone lifespan.
_stack_config: SageCoreConfig | None = None


def get_stack_config() -> SageCoreConfig:
    """Return the loaded stack config, or an empty default if none is set.

    Used by `get_stack_config` (MCP) and by FastAPI lifespan paths
    that need to thread the stack config into per-vault initialization.
    Returns the module-level singleton when set; otherwise a default
    SageCoreConfig (defaults are stack-stub-effective when combined with
    `SAGE_TEST_STUB_PROVIDERS=1`).
    """
    return _stack_config if _stack_config is not None else SageCoreConfig()


def set_stack_config(cfg: SageCoreConfig | None) -> None:
    """Set or clear the module-level stack config. Used by lifespan paths."""
    global _stack_config
    _stack_config = cfg


def caller_local_filesystem_reachable() -> bool:
    """Whether the active profile lets the server see the caller's filesystem.

    Reads the active deployment profile and defers to
    :func:`sage.profiles.caller_local_filesystem_available`. Path-bearing tools
    consult this to decide whether a caller-supplied local path can be honored
    (local profile) or must be refused in favor of the in-request byte channel
    (cloud profile).
    """
    return profiles.caller_local_filesystem_available(get_stack_config().profile)


def require_caller_local_filesystem(operation: str, remedy: str) -> None:
    """Refuse an operation that needs a filesystem the caller and server share.

    Under a profile where SAGE cannot see the calling client's filesystem (the
    cloud profile: a remote container), neither side can see the other's tree.
    A caller-supplied local path would silently resolve against the server's
    own tree -- the usability gap and the container-walk disclosure in one --
    and an output written into the server's vault tree would land where no
    caller can reach it. Operations of either shape call this first, so they
    are refused with a structured error naming the sanctioned in-request
    mechanism instead of reading, writing, or enumerating the container. A
    no-op under the local profile.

    ``operation`` names the refused affordance and ``remedy`` names the
    in-request mechanism to use instead; both land in the error envelope.
    """
    if not caller_local_filesystem_reachable():
        from sage.api.errors import CallerFilesystemUnavailableError

        raise CallerFilesystemUnavailableError(operation, remedy)


# Process-bound vault root (CAS-ADR-043). The transport lifespans resolve it from
# ``--vault-root`` / ``SAGE_VAULT_ROOT`` / the default and publish it here, so the
# vault-config write paths resolve the same filesystem binding discovery used.
# Nullable: mirrors ``_stack_config`` for callers (in-process FastAPI mounts,
# injected-config test paths) that construct services without a transport lifespan.
_vault_root: Path | None = None


def get_vault_root() -> Path | None:
    """Return the process-bound vault root the active transport lifespan resolved.

    The mirror of ``get_stack_config`` for the filesystem vault-source binding's
    root: the standalone MCP lifespan and the FastAPI lifespan publish the root
    they resolved from ``--vault-root`` / ``SAGE_VAULT_ROOT`` / the default so the
    config write paths (``create_vault``, ``update_config``) resolve the same
    binding discovery used. ``None`` when no lifespan has run (injected-config or
    in-process test paths) or when the active profile's vault-source backend is
    not the filesystem (the cloud document store publishes no filesystem root); in
    both cases the write paths fall through to the profile seam, unchanged.
    """
    return _vault_root


def set_vault_root(root: Path | None) -> None:
    """Set or clear the process-bound vault root. Used by lifespan paths."""
    global _vault_root
    _vault_root = root


_DEFAULT_STACK_CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"

#: Environment variable that overrides the stack-config source path when the
#: caller passes no explicit ``path``. A repo-less deployment (e.g. a container
#: image) sets this to a Linux-safe stack config so the lifespan loads it
#: instead of the packaged ``sage/config.yaml`` -- no edit to the committed
#: file required.
_STACK_CONFIG_PATH_ENV: str = "SAGE_CONFIG_PATH"


def load_stack_config_or_default(path: Path | None = None) -> SageCoreConfig:
    """Load the stack config, resolving the source path by precedence.

    Source precedence: an explicit ``path`` argument (test injection) -> the
    ``SAGE_CONFIG_PATH`` environment variable (the repo-less / container
    override seam) -> the packaged ``sage/config.yaml``
    (:data:`_DEFAULT_STACK_CONFIG_PATH`).

    A missing *default* file returns a default :class:`SageCoreConfig` so test
    fixtures that exercise the lifespan without writing the file (and rely on
    ``SAGE_TEST_STUB_PROVIDERS=1`` to short-circuit the provider build) keep
    working. A missing file named by an *explicit override* (the ``path``
    argument or ``SAGE_CONFIG_PATH``) fails loud with ``FileNotFoundError``
    rather than silently degrading to defaults: a typo'd override must not
    boot a deployment on the wrong configuration unnoticed. The provider
    builder remains the gate that fails loudly when a real Qwen3 dispatch is
    requested without a model identifier.
    """
    from sage.config import load_sage_core_config

    if path is not None:
        resolved, is_override = path, True
    else:
        env_value = os.environ.get(_STACK_CONFIG_PATH_ENV)
        if env_value:
            resolved, is_override = Path(env_value), True
        else:
            resolved, is_override = _DEFAULT_STACK_CONFIG_PATH, False

    if not resolved.exists():
        if is_override:
            raise FileNotFoundError(
                f"{_STACK_CONFIG_PATH_ENV} (or an explicit config path) points at "
                f"{resolved}, which does not exist."
            )
        return SageCoreConfig()
    return load_sage_core_config(resolved)


def bind_process_stack_config(path: Path | None = None) -> SageCoreConfig:
    """Publish the configured stack for a process without a transport lifespan.

    Bind before reading vault configuration or building services so both use
    the same stack (CAS-ADR-030, CAS-ADR-042).
    """
    stack = load_stack_config_or_default(path)
    set_stack_config(stack)
    return stack


def _reject_context_window_for_non_local(abstraction: StackAbstractionConfig) -> None:
    """Fail loud when ``context_window`` is set against a non-local provider.

    The field is consumed only by the local MLX provider, which truncates its
    prompt to fit a window it owns. A hosted provider derives its input limit
    from its own configured model and has nothing to do with the field, so a
    configuration that sets it against one is rejected rather than silently
    ignored -- the difference between a visible misconfiguration and a knob
    that appears to work and does nothing.
    """
    if abstraction.context_window is None or abstraction.provider == "local-mlx":
        return
    raise ValueError(
        "sage_core_config.abstraction.context_window is consumed only by the "
        "'local-mlx' provider, but abstraction.provider is "
        f"{abstraction.provider!r} (CAS-ADR-030). A hosted provider derives its "
        "input limit from its own configured model. Remove the context_window "
        "field from the stack config, or set abstraction.provider to 'local-mlx'."
    )


def _reject_opener_constraint_for_non_local(abstraction: StackAbstractionConfig) -> None:
    """Fail loud when ``opener_constraint`` is enabled for a non-local provider.

    The constraint applies a mask inside the sampling loop, which only the
    local MLX provider has. A hosted provider exposes no equivalent
    surface, so a stack that enabled it there would keep the prompt
    directive and the post-generation check it already had and gain
    nothing -- while the config asserted otherwise. CAS-ADR-020 clause (f)
    is therefore prevented locally and only detected elsewhere, which is a
    property of the stack worth reading off its config rather than
    inferring from an abstract that breached anyway.

    Only an enabled constraint is rejected: a config that spells out the
    default must stay loadable on every provider.
    """
    if not abstraction.opener_constraint or abstraction.provider == "local-mlx":
        return
    raise ValueError(
        "sage_core_config.abstraction.opener_constraint is consumed only by the "
        "'local-mlx' provider, but abstraction.provider is "
        f"{abstraction.provider!r} (CAS-ADR-030). The constraint masks tokens in "
        "the sampling loop, which a hosted provider does not expose; clause (f) "
        "there is covered by the prompt directive and the post-generation check. "
        "Remove the opener_constraint field from the stack config, or set "
        "abstraction.provider to 'local-mlx'."
    )


def _reject_foundry_fields_for_other_providers(abstraction: StackAbstractionConfig) -> None:
    """Fail loud when a Foundry-only field is set against another provider.

    Only the Foundry provider reads them, so a configuration that sets one
    elsewhere asserts a limit or a destination that is not in force.
    """
    if abstraction.provider == "foundry":
        return
    for name in ("foundry_resource", "max_input_tokens"):
        if getattr(abstraction, name) is not None:
            raise ValueError(
                f"sage_core_config.abstraction.{name} is consumed only by the "
                f"'foundry' provider, but abstraction.provider is "
                f"{abstraction.provider!r} (CAS-ADR-030). Remove the field, or set "
                "abstraction.provider to 'foundry'."
            )


def build_stack_abstraction_provider(stack_config: SageCoreConfig) -> AbstractionProvider:
    """Construct the SAGE-stack-wide abstraction provider (CAS-ADR-030).

    Called once at SAGE process startup, before any vault is registered.
    The resulting provider is shared across every vault that does not
    opt out via ``vault.abstraction.enabled = False``.

    Dispatch contract:
      1. SAGE_TEST_STUB_PROVIDERS=1               -> Stub (env override)
      2. stack.abstraction.provider == "stub"      -> Stub (explicit opt-out)
      3. stack.abstraction.provider == "local-mlx"
         and stack.abstraction.model is None       -> raise ValueError
      4. stack.abstraction.provider == "local-mlx"
         and stack.abstraction.model is not None -> local MLX provider (factory),
         unless the model names a Hub repository and
         stack.abstraction.revision is None      -> raise ValueError
      5. stack.abstraction.provider == "anthropic"
         and stack.abstraction.model is None -> raise ValueError
      6. stack.abstraction.provider == "anthropic"
         and stack.abstraction.model is not None -> hosted Claude provider
      7. stack.abstraction.context_window is not None
         and provider is not "local-mlx" -> raise ValueError
      8. stack.abstraction.opener_constraint is True
         and provider is not "local-mlx" -> raise ValueError
      9. stack.abstraction.foundry_resource or max_input_tokens is set
         and provider is not "foundry" -> raise ValueError
      10. stack.abstraction.provider == "foundry" -> raise ValueError; it
         authorizes by managed identity, which only the cloud profile binds

    The env override remains the topmost short-circuit so that tests
    cannot load the local MLX model alongside the running MCP server.
    Provider/model live at stack scope because the local MLX provider is a
    process-wide singleton; co-locating the config with the resource
    boundary resolves the layering contradiction (ADR-030). The hosted
    'anthropic' provider is constructed without loading any local model and
    carries no unified-memory budget, so it is not serialized behind the
    local provider's generation lock.
    """
    if os.environ.get("SAGE_TEST_STUB_PROVIDERS") == "1":
        return StubAbstractionProvider()

    abstraction = stack_config.abstraction
    _reject_context_window_for_non_local(abstraction)
    _reject_opener_constraint_for_non_local(abstraction)
    _reject_foundry_fields_for_other_providers(abstraction)
    if abstraction.provider == "stub":
        return StubAbstractionProvider()
    if abstraction.provider == "local-mlx":
        if abstraction.model is None:
            raise ValueError(
                "sage_core_config.abstraction.model is required when "
                "abstraction.provider is 'local-mlx' (CAS-ADR-030). Set "
                "the model identifier in sage/config.yaml, or set "
                "abstraction.provider to 'stub' to opt the whole stack "
                "out of semantic abstract generation."
            )
        if abstraction.revision is None and not Path(abstraction.model).is_dir():
            raise ValueError(
                "sage_core_config.abstraction.revision is required when "
                "abstraction.provider is 'local-mlx' and abstraction.model "
                "names a Hugging Face repository. Set it to the full commit "
                "hash of the repository to load in sage/config.yaml."
            )
        from sage.adapters.abstraction_qwen3 import get_qwen3_abstraction_provider

        return get_qwen3_abstraction_provider(
            model_id=abstraction.model,
            context_window=abstraction.context_window,
            opener_constraint=abstraction.opener_constraint,
            revision=abstraction.revision,
        )
    if abstraction.provider == "anthropic":
        if abstraction.model is None:
            raise ValueError(
                "sage_core_config.abstraction.model is required when "
                "abstraction.provider is 'anthropic' (CAS-ADR-030). Set "
                "the Claude model identifier in sage/config.yaml, or set "
                "abstraction.provider to 'stub' to opt the whole stack "
                "out of semantic abstract generation."
            )
        from sage.adapters.abstraction_anthropic import AnthropicAbstractionProvider

        return AnthropicAbstractionProvider(model_id=abstraction.model)
    if abstraction.provider == "foundry":
        raise ValueError(
            "sage_core_config.abstraction.provider 'foundry' authorizes by managed "
            "identity and is available in the cloud profile only (CAS-ADR-042). "
            "Use 'local-mlx' or 'anthropic' in the local profile."
        )
    raise ValueError(  # pragma: no cover - schema-validated upstream
        f"Unknown stack abstraction provider: {abstraction.provider!r}"
    )


def _local_abstraction_binding(stack_config: SageCoreConfig) -> AbstractionProvider:
    """Late-binding factory for the local profile's abstraction seam.

    Delegates to the module-level ``build_stack_abstraction_provider`` by name
    rather than by captured reference, so a test that monkeypatches
    ``sage.mcp_init.build_stack_abstraction_provider`` is honored through the
    resolver path (the registry would otherwise pin the original function object
    captured at import and silently bypass the patch).
    """
    return build_stack_abstraction_provider(stack_config)


# Register the abstraction-provider binding for the local deployment profile
# (CAS-ADR-042). The abstraction provider is the keystone seam, and its binding
# is the whole stack-provider factory above: a future profile attaches its own
# abstraction binding by registering a different factory here, not by branching
# this dispatch. ``sage.profiles`` imports no SAGE runtime wiring, so the
# dependency is one-directional (mcp_init -> profiles) with no import cycle.
profiles.register_binding(
    profiles.LOCAL_PROFILE,
    profiles.ABSTRACTION_SEAM,
    _local_abstraction_binding,
)


def _local_storage_binding(stack_config: SageCoreConfig) -> VaultStorageProvisioner:
    """Late-binding factory for the local profile's durable-storage seam.

    Delegates to ``build_stack_storage_provisioner`` by module-global name
    rather than by captured reference, for the same reason as
    ``_local_abstraction_binding``: a test that monkeypatches
    ``sage.mcp_init.build_stack_storage_provisioner`` must be honored through
    the resolver path.
    """
    return build_stack_storage_provisioner(stack_config)


# Register the durable-storage binding for the local deployment profile
# (CAS-ADR-042). The binding is the Postgres provisioner in
# sage.storage_binding, authenticating from the environment or a peer-
# authenticated unix socket. A future profile attaches its own storage
# binding by registering a different factory here.
profiles.register_binding(
    profiles.LOCAL_PROFILE,
    profiles.STORAGE_SEAM,
    _local_storage_binding,
)


def _local_vault_source_binding(stack_config: SageCoreConfig) -> VaultSourceStore:
    """Late-binding factory for the local profile's vault-source seam.

    Delegates to ``build_stack_vault_source_store`` by module-global name (the
    same late-binding reason as ``_local_storage_binding``: a test that
    monkeypatches the builder must be honored through the resolver path). With
    no explicit root the builder defaults to ``default_vault_root()`` -- the
    on-box ``~/sage_vaults`` (or ``$SAGE_VAULT_ROOT``); the transport lifespans
    inject the root they already resolved (CAS-ADR-043).
    """
    return build_stack_vault_source_store(stack_config)


# Register the vault-source-store binding for the local deployment profile
# (CAS-ADR-043). The binding is the backend dispatch in
# sage.vault_source_binding: the filesystem store under the vault root by
# default, with the tenant document store selectable as the cloud-oriented
# alternative. A future profile attaches its own binding by registering a
# different factory here.
profiles.register_binding(
    profiles.LOCAL_PROFILE,
    profiles.VAULT_SOURCE_SEAM,
    _local_vault_source_binding,
)


def _local_auth_binding(stack_config: SageCoreConfig) -> TokenValidator:
    """Late-binding factory for the local profile's auth seam.

    Delegates to ``build_auth_validator`` by module-global name rather than
    by captured reference, for the same reason as ``_local_storage_binding``:
    a test that monkeypatches ``sage.mcp_init.build_auth_validator`` must be
    honored through the resolver path.
    """
    return build_auth_validator(stack_config.auth)


# Register the OAuth resource-server binding for the local deployment profile
# (CAS-ADR-042). The binding is the validator dispatch in sage.auth: a
# pass-through validator when the auth block is absent or disabled (the on-box
# default authenticates no one), an issuer/audience-bound JWT validator when
# it is enabled. A future profile attaches its own auth binding by registering
# a different factory here.
profiles.register_binding(
    profiles.LOCAL_PROFILE,
    profiles.AUTH_SEAM,
    _local_auth_binding,
)


async def _foundry_token() -> str:
    """A current Entra token for Foundry, from the workload's managed identity.

    Asks the process-wide credential on every call, which caches the token
    until it nears expiry.
    """
    from sage.adapters.abstraction_foundry import FOUNDRY_SCOPE
    from sage.storage.postgres.managed_identity import get_postgres_credential

    return (await get_postgres_credential().get_token(FOUNDRY_SCOPE)).token


def _foundry_abstraction_provider(abstraction: StackAbstractionConfig) -> AbstractionProvider:
    """Build the Foundry provider, refusing an incomplete configuration."""
    model, resource, limit = (
        abstraction.model,
        abstraction.foundry_resource,
        abstraction.max_input_tokens,
    )
    if model is None or resource is None or limit is None:
        missing = [
            name
            for name in ("model", "foundry_resource", "max_input_tokens")
            if getattr(abstraction, name) is None
        ]
        raise ValueError(
            "sage_core_config.abstraction is missing "
            f"{', '.join(missing)}, required when abstraction.provider is "
            "'foundry' (CAS-ADR-030)."
        )
    from sage.adapters.abstraction_foundry import FoundryAbstractionProvider

    return FoundryAbstractionProvider(
        model,
        resource=resource,
        max_input_tokens=limit,
        token_provider=_foundry_token,
    )


def _cloud_abstraction_binding(stack_config: SageCoreConfig) -> AbstractionProvider:
    """Cloud-profile abstraction binding: hosted Claude, by key or by identity.

    Same dispatch as the local binding -- the ``SAGE_TEST_STUB_PROVIDERS`` env
    override stays topmost (the F-8 guard, so the suite never loads a real
    provider or reaches the secret store), then the explicit ``stub`` opt-out --
    except the hosted ``anthropic`` provider receives its API key from the
    managed secret store via managed identity rather than from the environment.
    The key is passed to the provider directly so it never transits the process
    environment. The hosted ``foundry`` provider needs no key: it is authorized
    by the workload's managed identity and reads nothing from the secret store.
    The hosted target ships no local MLX runtime, so a non-hosted provider fails
    closed with a clear error.
    """
    if os.environ.get("SAGE_TEST_STUB_PROVIDERS") == "1":
        return StubAbstractionProvider()
    abstraction = stack_config.abstraction
    _reject_context_window_for_non_local(abstraction)
    _reject_opener_constraint_for_non_local(abstraction)
    _reject_foundry_fields_for_other_providers(abstraction)
    if abstraction.provider == "stub":
        return StubAbstractionProvider()
    if abstraction.provider == "foundry":
        return _foundry_abstraction_provider(abstraction)
    if abstraction.provider == "anthropic":
        if abstraction.model is None:
            raise ValueError(
                "sage_core_config.abstraction.model is required for the cloud "
                "profile's hosted abstraction provider (CAS-ADR-030). Set the "
                "Claude model identifier in the cloud stack config."
            )
        from sage.secrets.key_vault import (
            ANTHROPIC_SECRET_NAME,
            fetch_secret,
            resolve_vault_uri,
        )

        api_key = fetch_secret(resolve_vault_uri(), ANTHROPIC_SECRET_NAME)
        from sage.adapters.abstraction_anthropic import AnthropicAbstractionProvider

        return AnthropicAbstractionProvider(model_id=abstraction.model, api_key=api_key)
    raise ValueError(
        "the cloud profile's abstraction binding supports the hosted "
        f"'anthropic' and 'foundry' providers (or 'stub'), not {abstraction.provider!r}: the "
        "hosted target ships no local MLX runtime."
    )


def _cloud_storage_binding(stack_config: SageCoreConfig) -> VaultStorageProvisioner:
    """Cloud-profile durable-storage binding: Postgres over managed-identity auth.

    Delegates to ``build_stack_storage_provisioner`` (by module-global name, the
    same late-binding reason as the local bindings) with ``managed_identity=True``
    so the per-vault pool authenticates with a managed-identity Entra token: the
    cloud endpoint is Entra-only, with password auth disabled.
    """
    return build_stack_storage_provisioner(stack_config, managed_identity=True)


def _cloud_vault_source_binding(stack_config: SageCoreConfig) -> VaultSourceStore:
    """Cloud-profile vault-source binding: the document store under managed identity.

    Delegates to ``build_stack_vault_source_store`` (by module-global name, the
    same late-binding reason as the local bindings) with
    ``managed_identity=True`` so the document-store binding authenticates with
    the workload's managed identity. The backend dispatch still honors the
    config: a cloud stack that has not yet flipped ``vault_source_backend`` to
    ``document_store`` resolves the filesystem binding and keeps booting, so this
    registration does not by itself force the (stubbed) document store on a cloud
    deployment (CAS-ADR-043).
    """
    return build_stack_vault_source_store(stack_config, managed_identity=True)


def _cloud_auth_binding(stack_config: SageCoreConfig) -> TokenValidator:
    """Cloud-profile auth binding: the issuer/audience-bound JWT validator.

    The cloud profile authenticates every caller with an Entra-issued bearer
    token. The validator is the same one the local binding builds from the auth
    block -- non-secret issuer/audience coordinates only, no secret material --
    so this delegates to ``build_auth_validator`` by module-global name.
    """
    return build_auth_validator(stack_config.auth)


# Register the cloud deployment profile's three bindings (CAS-ADR-042). The
# cloud profile differs from the local profile only in where its secrets come
# from: the abstraction key is read from the managed secret store and the
# Postgres pool authenticates by managed-identity token, while the auth seam
# reuses the same JWT validator. The roster lives in the SAGE Deployment Profile
# Bindings steering document.
profiles.register_binding(
    profiles.CLOUD_PROFILE,
    profiles.ABSTRACTION_SEAM,
    _cloud_abstraction_binding,
)
profiles.register_binding(
    profiles.CLOUD_PROFILE,
    profiles.STORAGE_SEAM,
    _cloud_storage_binding,
)
profiles.register_binding(
    profiles.CLOUD_PROFILE,
    profiles.VAULT_SOURCE_SEAM,
    _cloud_vault_source_binding,
)
profiles.register_binding(
    profiles.CLOUD_PROFILE,
    profiles.AUTH_SEAM,
    _cloud_auth_binding,
)


def resolve_stack_profile(stack_config: SageCoreConfig) -> profiles.ResolvedProfile:
    """Resolve the active deployment profile from the stack config.

    Reads ``stack_config.profile`` and assembles its registered bindings once.
    The schema enum has already rejected an out-of-range profile value at
    config load, so the unknown-profile guard inside ``resolve_profile`` is the
    second line of defense.
    """
    return profiles.resolve_profile(stack_config.profile, stack_config)


def resolve_stack_abstraction_provider(stack_config: SageCoreConfig) -> AbstractionProvider:
    """Resolve the abstraction provider for the active deployment profile.

    Thin typed accessor over ``resolve_stack_profile``: returns the binding the
    active profile assembles for the abstraction seam. For the ``local`` profile
    that binding is ``build_stack_abstraction_provider``, so the result matches
    the direct-call behavior exactly while routing the construction path through
    the profile seam (CAS-ADR-042).
    """
    resolved = resolve_stack_profile(stack_config)
    return cast(AbstractionProvider, resolved.binding(profiles.ABSTRACTION_SEAM))


def resolve_stack_storage_provisioner(stack_config: SageCoreConfig) -> VaultStorageProvisioner:
    """Resolve the durable-storage provisioner for the active deployment profile.

    Thin typed accessor over ``resolve_stack_profile``, mirroring
    ``resolve_stack_abstraction_provider``: returns the binding the active
    profile assembles for the storage seam. For the ``local`` profile that
    binding is ``build_stack_storage_provisioner``'s backend dispatch
    (CAS-ADR-042).
    """
    resolved = resolve_stack_profile(stack_config)
    return cast(VaultStorageProvisioner, resolved.binding(profiles.STORAGE_SEAM))


def resolve_stack_vault_source_store(
    stack_config: SageCoreConfig, *, vault_root: Path | None = None
) -> VaultSourceStore:
    """Resolve the vault-source store for the active deployment profile (CAS-ADR-043).

    Thin typed accessor over ``resolve_stack_profile``, mirroring
    ``resolve_stack_storage_provisioner`` -- with one addition the storage seam
    does not need: a ``vault_root`` the transport lifespans inject. Vault
    discovery is a stack-level operation that runs before any per-vault call, and
    the filesystem root the lifespans resolved (from ``--vault-root`` /
    ``SAGE_VAULT_ROOT`` / the default) is a filesystem-binding-specific input the
    profile seam's ``(SageCoreConfig) -> binding`` factory signature cannot
    carry. When a root is injected, the binding is built directly so the
    explicitly-resolved root is honored (the filesystem path the lifespans take);
    the backend is still chosen by the config/env dispatch. The lifespans publish
    the resolved root to :func:`get_vault_root`, and every caller that needs the
    process-bound root -- discovery and the create-vault / update-config write
    paths alike -- injects it here. When no root is injected (in-process /
    injected-config paths, or a non-filesystem backend such as the cloud document
    store, which has no filesystem root), the binding resolves through the profile
    seam with the default root.

    Both branches return the binding wrapped so its source-byte refusals reach
    a caller as typed errors (CAS-ADR-043). Here rather than at each call site:
    resolution is the one thing every caller of the store does, so wrapping it
    covers them all, including a caller added later that would not have known
    to translate. The config half is deliberately left untranslated -- see
    :mod:`sage.services.vault_source_errors` for that scope decision.
    """
    from sage.services.vault_source_errors import wrap_vault_source_store

    if vault_root is not None:
        return wrap_vault_source_store(
            build_stack_vault_source_store(stack_config, vault_root=vault_root)
        )
    resolved = resolve_stack_profile(stack_config)
    return wrap_vault_source_store(
        cast(VaultSourceStore, resolved.binding(profiles.VAULT_SOURCE_SEAM))
    )


def resolve_stack_auth_validator(stack_config: SageCoreConfig) -> TokenValidator:
    """Resolve the token validator for the active deployment profile.

    Thin typed accessor over ``resolve_stack_profile``, mirroring
    ``resolve_stack_abstraction_provider``: returns the binding the active
    profile assembles for the auth seam. For the ``local`` profile that
    binding is ``build_auth_validator``'s dispatch -- a pass-through
    validator unless the stack config's auth block is enabled (CAS-ADR-042).
    """
    resolved = resolve_stack_profile(stack_config)
    return cast(TokenValidator, resolved.binding(profiles.AUTH_SEAM))


# Closure-pair invariant: the canonical declaration of kwargs that
# every transport-reachable production call site of ``initialize_services``
# must thread. ``tests/sage/test_initialize_services_conformance.py`` walks
# every call site (the FastAPI lifespan in sage/app.py, the reload tool, and
# the create-vault and reload feature-operation paths in
# sage/services/vault_registry.py / sage/mcp_init.reload_vault_in_registry)
# and asserts each captured kwargs dict has every key listed here. Adding a
# new must-thread kwarg is a deliberate one-line edit to this set, not an
# automatic consequence of growing the signature -- most signature kwargs are
# test-injection defaults that no transport-reachable code must override.
# Presence is the contract: an explicit ``registry_service=None`` satisfies
# the gate because the key is present; silent omission does not.
REQUIRED_TRANSPORT_KWARGS: frozenset[str] = frozenset({"from_declaration", "registry_service"})


async def initialize_services(
    config: VaultConfig,
    *,
    graph_store: GraphStore | None = None,
    graph_store_factory: Callable[[Path], GraphStore] | None = None,
    content_store: ContentStore | None = None,
    content_store_factory: Callable[[Path], ContentStore] | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    abstraction_provider: AbstractionProvider | None = None,
    migrate: bool = False,
    from_declaration: bool = False,
    registry_service: "VaultRegistryService | None" = None,
    edge_type_registry: "EdgeTypeRegistry | None" = None,
) -> SAGEServices:
    """Initialize all SAGE services for a vault configuration.

    Transactional: if any construction step raises, partially-allocated
    resources (timing thread, graph store, internally-constructed content
    store) are released on a best-effort basis before the original
    exception propagates. Cleanup-time exceptions are logged but never
    re-raised — the caller sees only the original failure. This is the
    structural counterpart to AC2's atomicity guarantee in
    ``reload_vault_in_registry``.

    Args:
        config: Loaded and validated vault configuration.
        graph_store: Optional override (default: built by the active
            profile's storage provisioner per the stack config's
            storage_backend key). When supplied, the caller owns the
            lifecycle and the store is assumed already initialized —
            cleanup on failure does NOT close it.
        graph_store_factory: Optional callable invoked with the vault's
            ``brain_root`` to build a GraphStore. Used by hermetic tests to
            substitute ``StubGraphStore`` without mutating module state.
            Ignored if ``graph_store`` is also passed; stored on the returned
            ``SAGEServices`` so reload paths reuse the same factory. When this
            factory builds the graph store, the caller owns the lifecycle —
            cleanup on failure does NOT close it.
        content_store: Optional override (default: built by the active
            profile's storage provisioner per the stack config's
            storage_backend key). When supplied, the caller owns the
            lifecycle — cleanup on failure does NOT close it.
        content_store_factory: Optional callable invoked with the vault's
            ``brain_root`` to build a ContentStore. Used by hermetic
            lifespan tests to substitute ``StubContentStore`` without
            mutating module state. Ignored if ``content_store`` is also
            passed; stored on the returned ``SAGEServices`` so reload
            paths reuse the same factory. When this factory builds the
            content store, the caller owns the lifecycle — cleanup on
            failure does NOT close it.
        embedding_provider: Optional override (default: NomicEmbeddingProvider).
        abstraction_provider: Optional override (default: from config).
        migrate: Threaded into the graph and content store initializers for
            port symmetry; the Postgres bindings provision their schema
            externally and treat every initialization statement as
            replace-or-create, so the flag does not change behavior.
        from_declaration: Whether ``config`` was loaded from a declaration
            in the vault-source store. Stored on the returned
            ``SAGEServices`` so that ``reload_vault`` re-reads the
            declaration under every binding.
        registry_service: Singleton VaultRegistryService used by
            VaultConfigService.update_config to perform the registry-mutation
            step of a config reload. Optional in test fixtures that never
            mutate the registry; required in normal app startup.

    Returns:
        SAGEServices dataclass with all services ready to use.
    """
    # Transactional cleanup handles for the build-fails-midway path.
    # Only resources THIS function constructed are tracked here; resources
    # passed in by the caller (explicit content_store, factory-built
    # content_store) are owned by the caller and not closed on cleanup.
    timing_thread: VaultTimingThread | None = None
    timing_handler: logging.Handler | None = None
    graph_store_owned_here: GraphStore | None = None
    content_store_owned_here: ContentStore | None = None
    storage_handle: VaultStorageHandle | None = None

    try:
        brain_root = Path(config.vault.brain_root).expanduser()
        brain_root.mkdir(parents=True, exist_ok=True)

        storage_timer, content_timer, retrieval_timer, timing_thread, timing_handler = (
            _build_vault_timers(config.timing, brain_root, config.vault.id)
        )

        # Durable stores: explicit instance > factory > the provisioner the
        # active deployment profile binds for the storage seam (CAS-ADR-042) —
        # Postgres adapters over a per-vault connection pool.
        # Only provisioner-built stores (no external handle) are tracked for
        # cleanup; caller-supplied and factory-supplied stores remain the
        # caller's responsibility and are assumed ready for use. The
        # provisioner is consulted only for the slots injection leaves empty,
        # so a fully-injected call never pays a backend connection.
        if graph_store is None and graph_store_factory is not None:
            graph_store = graph_store_factory(brain_root)
        if content_store is None and content_store_factory is not None:
            content_store = content_store_factory(brain_root)

        need_graph = graph_store is None
        need_content = content_store is None
        if need_graph or need_content:
            provisioner = resolve_stack_storage_provisioner(get_stack_config())
            from sage.api.errors import VaultSchemaBusyError
            from sage.storage.postgres.schema import SchemaLockUnavailableError

            try:
                storage_handle = await provisioner.open_vault_storage(
                    config.vault.id,
                    brain_root,
                    need_graph=need_graph,
                    need_content=need_content,
                    storage_timer=storage_timer,
                    content_timer=content_timer,
                    migrate=migrate,
                )
            except SchemaLockUnavailableError as exc:
                raise VaultSchemaBusyError(config.vault.id, exc.attempts) from exc
            if need_graph:
                graph_store = storage_handle.graph_store
                graph_store_owned_here = graph_store
            if need_content:
                content_store = storage_handle.content_store
                content_store_owned_here = content_store
        if graph_store is None or content_store is None:
            raise RuntimeError(
                "storage provisioner returned no store for a requested slot "
                f"(graph={graph_store!r}, content={content_store!r})"
            )

        lock_manager = DocumentLockManager()

        # Embedding provider: injected or production Nomic. CI sets
        # SAGE_TEST_STUB_PROVIDERS=1 so the ~700 tests that construct
        # services via this path don't each load the ~270MB nomic model
        # into a 7 GB Linux runner. Tests that exercise the real
        # adapter (@requires_embedding in test_adapters.py) construct
        # NomicEmbeddingProvider directly and are unaffected.
        if embedding_provider is None:
            if os.environ.get("SAGE_TEST_STUB_PROVIDERS") == "1":
                from sage.adapters.stubs import StubEmbeddingProvider

                embedding_provider = StubEmbeddingProvider()
            else:
                embedding_provider = get_nomic_embedding_provider()

        # Abstraction provider: post CAS-ADR-030, the factory dispatch
        # lives in build_stack_abstraction_provider (stack scope). The per-vault
        # path here only consults the vault-scope opt-out. Precedence:
        #   1. vault.abstraction.enabled is False        -> Stub (ADR-011 opt-in)
        #   2. abstraction_provider injected             -> use injection
        #   3. SAGE_TEST_STUB_PROVIDERS=1                -> Stub (belt-and-suspenders
        #      for tests that don't go through stack startup)
        #   4. no injection, env var unset               -> raise (production path
        #      must thread the stack-built provider through)
        if not config.abstraction.enabled:
            abstraction_provider = StubAbstractionProvider()
        elif abstraction_provider is None:
            if os.environ.get("SAGE_TEST_STUB_PROVIDERS") == "1":
                abstraction_provider = StubAbstractionProvider()
            else:
                raise ValueError(
                    "initialize_services requires an `abstraction_provider` "
                    "injection in production (post CAS-ADR-030: the provider "
                    "is built once at SAGE process startup via "
                    "build_stack_abstraction_provider and passed into every "
                    "vault's initialize_services call). Tests that want a "
                    "Stub may set SAGE_TEST_STUB_PROVIDERS=1 or pass "
                    "StubAbstractionProvider() explicitly."
                )

        # Source adapters
        source_adapters = build_source_adapter_registry()

        # Services
        from sage.models.edge_registry import EdgeTypeRegistry

        registry = edge_type_registry or EdgeTypeRegistry.from_definitions(
            await graph_store.list_edge_type_definitions()
        )
        auxiliary_section = registry.auxiliary_section()
        if auxiliary_section != config.edge_type_registry:
            config = config.model_copy(update={"edge_type_registry": auxiliary_section})
        lifecycle_service = LifecycleService(graph_store, lock_manager, config, content_store)
        documents_service = DocumentsService(graph_store, config)
        # GraphOpsService is constructed before IngestionService so the
        # ingestion pipeline can run identifier_mention inference (which writes
        # edges via _create_edge) inside its Stage-2 → Stage-3 transition.
        graph_ops_service = GraphOpsService(graph_store, config, registry)
        ingestion_service = IngestionService(
            graph_store=graph_store,
            lock_manager=lock_manager,
            content_store=content_store,
            embedding_provider=embedding_provider,
            abstraction_provider=abstraction_provider,
            config=config,
            source_adapters=source_adapters,
            lifecycle_service=lifecycle_service,
            graph_ops_service=graph_ops_service,
        )
        metadata_service = MetadataService(
            graph_store, lock_manager, config, content_store, ingestion_service.embed_edited_title
        )
        retrieval_service = RetrievalService(
            graph_store=graph_store,
            content_store=content_store,
            embedding_provider=embedding_provider,
            config=config,
            query_timer=retrieval_timer,
        )
        utilities_service = UtilitiesService(
            graph_store=graph_store,
            content_store=content_store,
            embedding_provider=embedding_provider,
            config=config,
        )
        staging_edges_service = StagingEdgesService(graph_store, config, graph_ops_service)
        vault_config_service = VaultConfigService(
            graph_store,
            content_store,
            config,
            registry_service,
            migration_started_at=lambda: ingestion_service.migration_started_at,
        )
        # CAS-ADR-029: only construct the maintenance service when a registry
        # service is available, since migrate_vault closes-and-reopens via
        # registry_service.reload(...).
        # Ingestion_service is wired through so reabstract_deferred can
        # reuse the in-process AbstractionProvider (F-8 budget rule); ordering
        # matters -- ingestion_service is constructed above this block.
        maintenance_service: MaintenanceService | None = None
        if registry_service is not None:
            maintenance_service = MaintenanceService(
                vault_id=config.vault.id,
                graph_store=graph_store,
                config=config,
                registry_service=registry_service,
                content_store=content_store,
                ingestion_service=ingestion_service,
            )

        # Stored declarations are reconciled at install under the configuration
        # lock. A generation-less reader must leave their indexes alone.
        provisioned = storage_handle is not None and storage_handle.graph_store is not None
        use_store = not provisioned or (
            not from_declaration and await provisioner.read_vault_config(config.vault.id) is None
        )
        activation = Activation()
        if use_store:
            activation = await activate_unique_pairs(
                graph_store, declared_unique_pairs(config), tolerate_errors=True
            )
            _log_collisions(config.vault.id, activation.collisions)

        services = SAGEServices(
            tier3_uniqueness_collisions=activation.collisions,
            tier3_uniqueness_activations=activation.activations,
            config=config,
            graph_store=graph_store,
            content_store=content_store,
            lock_manager=lock_manager,
            lifecycle_service=lifecycle_service,
            metadata_service=metadata_service,
            documents_service=documents_service,
            ingestion_service=ingestion_service,
            graph_ops_service=graph_ops_service,
            retrieval_service=retrieval_service,
            utilities_service=utilities_service,
            staging_edges_service=staging_edges_service,
            vault_config_service=vault_config_service,
            maintenance_service=maintenance_service,
            from_declaration=from_declaration,
            content_store_factory=content_store_factory,
            graph_store_factory=graph_store_factory,
            timing_thread=timing_thread,
            timing_handler=timing_handler,
            storage=storage_handle,
        )
        if not from_declaration and use_store:
            await reconcile_vault_unique_indexes(services)
        return services
    except BaseException:
        # Release partially-allocated resources without
        # masking the original exception. BaseException (not Exception) is
        # deliberate — KeyboardInterrupt and asyncio.CancelledError between
        # _build_vault_timers and the return statement would otherwise leak
        # the timing thread and graph store. Each cleanup is wrapped in its
        # own try/except so a cleanup-time failure does not skip the rest
        # nor mask the original. The original exception propagates via the
        # bare `raise` at the end.
        if timing_thread is not None:
            try:
                timing_thread.stop(timeout=1.0)
            except Exception:
                _logger.exception("initialize_services cleanup: failed to stop timing_thread")
        try:
            _release_timing_handler(timing_handler)
        except Exception:
            _logger.exception("initialize_services cleanup: failed to release timing handler")
        if graph_store_owned_here is not None:
            try:
                await graph_store_owned_here.close()
            except Exception:
                _logger.exception("initialize_services cleanup: failed to close graph_store")
        if content_store_owned_here is not None:
            try:
                close = getattr(content_store_owned_here, "close", None)
                if close is not None:
                    result = close()
                    if hasattr(result, "__await__"):
                        await result
            except Exception:
                _logger.exception("initialize_services cleanup: failed to close content_store")
        if storage_handle is not None:
            try:
                await storage_handle.close()
            except Exception:
                _logger.exception("initialize_services cleanup: failed to close storage handle")
        raise


async def build_vault_for_registry(
    registry: dict[str, SAGEServices],
    vault_id: str,
    config: VaultConfig,
    registry_service: "VaultRegistryService | None" = None,
    from_declaration: bool | None = None,
    edge_type_registry: "EdgeTypeRegistry | None" = None,
) -> SAGEServices:
    """Build replacement services without installing them."""
    old = registry.get(vault_id)
    content_store_factory = None
    graph_store_factory = None
    if old is not None:
        if from_declaration is None:
            from_declaration = old.from_declaration
        old.ingestion_service.refuse_replacement()
        content_store_factory = old.content_store_factory
        graph_store_factory = old.graph_store_factory

    # CAS-ADR-042: resolve the active deployment profile and thread its
    # abstraction binding through. For the local profile this is the same
    # stack-built provider as before (CAS-ADR-030). Falls back to the default
    # stack config when no lifespan has run (test paths that exercise reload
    # directly).
    stack_provider = resolve_stack_abstraction_provider(get_stack_config())

    # Build new BEFORE touching old. If initialize_services raises,
    # ``old`` remains installed in the registry and fully functional. The
    # exception propagates; partial-allocation cleanup inside
    # initialize_services releases timing_thread / graph_store /
    # internally-constructed content_store on the failed path.
    return await initialize_services(
        config,
        from_declaration=bool(from_declaration),
        registry_service=registry_service,
        graph_store_factory=graph_store_factory,
        content_store_factory=content_store_factory,
        abstraction_provider=stack_provider,
        **({"edge_type_registry": edge_type_registry} if edge_type_registry is not None else {}),
    )


def _log_collisions(vault_id: str, collisions: list[Tier3UniquenessCollision]) -> None:
    for collision in collisions:
        _logger.warning(
            "vault %s: unique_keys %s.%s is not enforced; value %r is held by %s",
            vault_id,
            collision.doc_type,
            collision.field,
            collision.value,
            ", ".join(collision.document_ids),
        )


async def reconcile_declared_unique_indexes(services: SAGEServices, generation: int | None) -> None:
    """Observe indexes, repairing only the stored generation being installed."""
    storage = getattr(services, "storage", None)
    if storage is None or storage.graph_store is not services.graph_store:
        if generation is not None:
            await reconcile_vault_unique_indexes(services)
        return
    vault_id = services.config.vault.id
    try:
        provisioner = resolve_stack_storage_provisioner(get_stack_config())
        pairs = declared_unique_pairs(services.config)
        result = await provisioner.reconcile_unique_indexes(vault_id, generation, pairs)
        services.tier3_uniqueness_activations = [
            Tier3UniquenessActivation(doc_type=dt, field=key) for dt, key in result.active
        ]
        for name in result.dropped:
            _logger.info("vault %s: dropped undeclared index %s", vault_id, name)
        services.tier3_uniqueness_collisions = collision_models(
            await provisioner.find_unique_key_collisions(vault_id, pairs)
        )
        _log_collisions(vault_id, services.tier3_uniqueness_collisions)
    except Exception as exc:
        _logger.warning(
            "vault %s: undeclared unique indexes were not reconciled: %s", vault_id, exc
        )


async def reconcile_vault_unique_indexes(services: SAGEServices) -> None:
    """Drop undeclared indexes for injected stores or a vault without a stored row."""
    config = services.config
    try:
        withdrawn = await drop_undeclared_unique_indexes(services.graph_store, services.config)
    except Exception as exc:
        _logger.warning(
            "vault %s: undeclared unique indexes were not reconciled: %s",
            config.vault.id,
            exc,
        )
    else:
        for name in withdrawn:
            _logger.info("vault %s: dropped undeclared index %s", config.vault.id, name)


async def close_vault_services(services: SAGEServices, *, restamp: bool = True) -> None:
    """Attempt every step. Cancellation takes precedence over ordinary errors.

    ``restamp`` is passed to the ingestion worker's ``stop_worker``.
    """
    first: BaseException | None = None
    try:
        await services.ingestion_service.stop_worker(restamp=restamp)
    except BaseException as exc:
        first = exc
    try:
        services.close_timing()
    except BaseException as exc:
        if first is None:
            first = exc
        elif isinstance(first, Exception) and not isinstance(exc, Exception):
            _logger.error("Worker stop failed before interruption", exc_info=first)
            first = exc
        else:
            _logger.exception("Failed to close timing log during vault teardown")
    try:
        await services.close_storage()
    except BaseException as exc:
        if first is None:
            raise
        if isinstance(first, Exception) and not isinstance(exc, Exception):
            _logger.error("Vault teardown failed before interruption", exc_info=first)
            raise
        _logger.exception("Failed to close storage during vault teardown")
    if first is not None:
        raise first


async def close_vault_services_after_failure(services: SAGEServices) -> None:
    """Log cleanup errors without replacing the caller's failure."""
    try:
        await close_vault_services(services)
    except Exception:
        _logger.exception("Failed to release vault services")


async def install_vault_in_registry(
    registry: dict[str, SAGEServices],
    vault_id: str,
    new_services: SAGEServices,
    *,
    generation: int | None,
) -> None:
    """Install a built vault and close its predecessor after the swap."""
    old = registry.get(vault_id)
    if old is not None:
        old.ingestion_service.refuse_replacement()
    new_services.config_generation = generation
    if (
        generation is not None
        and old is not None
        and old.config_generation is not None
        and old.config_generation > generation
    ):
        await close_vault_services(new_services)
        return
    registry[vault_id] = new_services
    try:
        await reconcile_declared_unique_indexes(new_services, generation)
    except BaseException:
        if old is not None:
            await close_vault_services_after_failure(old)
        raise
    else:
        if old is not None:
            await close_vault_services(old)


async def reload_vault_in_registry(
    registry: dict[str, SAGEServices],
    vault_id: str,
    config: VaultConfig,
    registry_service: "VaultRegistryService | None" = None,
    from_declaration: bool | None = None,
) -> SAGEServices:
    """Rebuild the current configuration without writing it."""
    old = registry.get(vault_id)
    generation = old.config_generation if old is not None else None
    services = await build_vault_for_registry(
        registry,
        vault_id,
        config,
        registry_service,
        from_declaration,
    )
    try:
        await install_vault_in_registry(registry, vault_id, services, generation=generation)
    except BaseException:
        if registry.get(vault_id) is not services:
            await close_vault_services_after_failure(services)
        raise
    return services
