"""Cross-vault registry operations: list, create, reload.

Owns the work behind the cross-vault routes (GET /sage_vaults,
POST /sage_vaults), the registry-mutation step of vault reload (invoked by
VaultConfigService.update_config after a successful YAML write), and the
operator reload that re-reads a vault's declaration from its store, which
both request surfaces call.

This service is a singleton on app.state, not a per-vault service. The
registry dict it holds is the same one aliased in sage/app.py:lifespan
from sage.mcp_server._vaults so REST and MCP transports share the same
SAGEServices bundles.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, NoReturn

from psycopg.errors import UniqueViolation

from sage.api.errors import (
    PipelineWorkInFlightError,
    Tier3UniqueActivationBlockedError,
    VaultAlreadyExistsError,
    VaultConfigValidationError,
    VaultMigrationInFlightError,
    VaultNotFoundError,
    VaultUnavailableError,
)
from sage.config import STORED_CONFIG_CONTEXT, VaultConfig, without_null_retired_sections
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.enums import VaultUnavailableReason
from sage.models.schemas import (
    VAULT_ID_PATTERN,
    CreateVaultRequest,
    ReloadVaultResponse,
    UnavailableVault,
    VaultAdapterInfo,
    VaultDocTypeEntry,
    VaultLifecycleState,
    VaultListResponse,
    VaultSummary,
)
from sage.services._tier3_uniqueness import collision_models, declared_unique_pairs
from sage.storage.tier3_uniqueness import Tier3UniqueIndexBlockedError
from sage.storage_binding import stored_config_document
from sage.vault_management import (
    CONFIG_FAILURES,
    _assert_roots_within_bound_root,
    _assert_unique_index_names_storable,
    _validate_config,
    bound_vault_root,
    config_refusal,
    plan_auxiliary_definitions,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from sage.mcp_init import SAGEServices
    from sage.storage_binding import VaultStorageProvisioner


def _refuse_reserved_vault_id(vault_id: str) -> None:
    """Refuse a vault id no vault schema can be named by.

    A vault's schema is named by its id, so an id that is not a schema
    identifier, or spells a schema the database or another component owns, is
    refused before anything is created.
    """
    from sage.storage.postgres.schema import refuse_reserved_schema

    try:
        refuse_reserved_schema(vault_id)
    except ValueError as exc:
        raise VaultConfigValidationError([f"vault.id {vault_id!r}: {exc}"]) from exc


class VaultRegistryService:
    def __init__(
        self,
        registry: dict[str, "SAGEServices"],
        initialize_services: Callable[..., Awaitable["SAGEServices"]],
    ) -> None:
        self._registry = registry
        self._initialize_services = initialize_services
        self._create_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self.forget_startup()

    def forget_startup(self) -> None:
        """Drop what a startup recorded; the service outlives an app's lifespan."""
        self._skipped: dict[str, VaultUnavailableReason] = {}
        self._inventory_complete = True

    def record_unread_inventory(self) -> None:
        """Note that startup could not enumerate the vaults."""
        self._inventory_complete = False

    async def record_skipped(self, vault_id: str, failure: Exception | None = None) -> None:
        """Note that startup left ``vault_id`` out, and why.

        ``failure`` is what loading the vault raised; without one, the vault's
        schema was never a candidate for loading. A schema that holds no vault,
        or that is named as no vault can be, is not recorded.
        """
        if not re.fullmatch(VAULT_ID_PATTERN, vault_id):
            return
        if isinstance(failure, (*CONFIG_FAILURES, VaultConfigValidationError)):
            reason = VaultUnavailableReason.CONFIGURATION_INVALID
        elif failure is not None:
            reason = VaultUnavailableReason.LOAD_FAILED
        else:
            try:
                stored = await self._provisioner().read_vault_config(vault_id)
            except Exception:
                logger.exception("Could not read the configuration of vault %s", vault_id)
                reason = VaultUnavailableReason.LOAD_FAILED
            else:
                reason = (
                    VaultUnavailableReason.CONFIGURATION_MISSING
                    if stored is None
                    else VaultUnavailableReason.STORAGE_OUTDATED
                )
        self._skipped[vault_id] = reason
        if await self._skipped_reason(vault_id) is None:
            self._skipped.pop(vault_id, None)

    async def _skipped_reason(self, vault_id: str) -> VaultUnavailableReason | None:
        """Return why startup skipped ``vault_id``, if it still exists and is not served.

        Deletion and restore run in other processes, so each answer checks the
        storage. The record outlives an absence, since a vault put back is still
        not served. A check that fails does not hide the vault.
        """
        if vault_id in self._skipped and vault_id not in self._registry:
            try:
                held = await self._provisioner().holds_vault(vault_id)
            except Exception:
                logger.exception("Could not check whether vault %s still exists", vault_id)
                held = True
            if not held:
                return None
        # Read after the check, during which the vault may have been installed.
        if vault_id in self._registry:
            self._skipped.pop(vault_id, None)
        return self._skipped.get(vault_id)

    async def resolve(self, vault_id: str) -> SAGEServices:
        """Return the services for ``vault_id``, or raise the one refusal for it.

        Every request surface resolves a vault here (CAS-ADR-052). A served
        vault is returned without suspending.

        Raises:
            VaultUnavailableError: the vault exists but startup skipped it.
            VaultNotFoundError: no vault with this id is known.
        """
        if vault_id not in self._registry:
            reason = await self._skipped_reason(vault_id)
            if reason is not None:
                raise VaultUnavailableError(vault_id, reason)
        return self.installed_services(vault_id)

    @asynccontextmanager
    async def _creating(self, vault_id: str) -> AsyncIterator[None]:
        """Serialize creates on this process's shared registry. The configuration
        primary key still arbitrates between processes.
        """
        entry = self._create_locks.get(vault_id)
        lock, users = entry if entry is not None else (asyncio.Lock(), 0)
        self._create_locks[vault_id] = lock, users + 1
        try:
            async with lock:
                yield
        finally:
            # Count waiters too, including a waiter cancelled before acquisition.
            _, users = self._create_locks[vault_id]
            if users == 1:
                del self._create_locks[vault_id]
            else:
                self._create_locks[vault_id] = lock, users - 1

    @staticmethod
    def get_default_config(vault_id: str, name: str = "", owner: str = "") -> dict:
        """Build a minimal valid default config dict for a new vault.

        Callers that want to spin up a vault with sensible defaults pass
        the result of this method as the ``config`` argument to
        ``create_vault`` (or to the REST create-vault endpoint).

        ``vault_id`` shapes the storage roots and so must be supplied.
        The display name and owner default to empty strings for callers
        that do not have them yet -- the read endpoint serving this
        scaffold over HTTP fills neither, leaving both to whoever
        completes the config before creating the vault.

        The roots resolve through :func:`bound_vault_root`, the same
        authority discovery and the vault-source binding use
        (CAS-ADR-043), so a process bound to a non-default root serves a
        scaffold naming its own binding. Nothing downstream rewrites
        these values -- ``create_vault`` expands and creates exactly the
        directories named here -- so a scaffold built from a fixed
        location would provision outside the serving process's view.
        """
        root = bound_vault_root()
        return {
            "vault": {
                "id": vault_id,
                "name": name,
                "owner": owner,
                "storage_root": str(root / vault_id / "sources"),
                "brain_root": str(root / vault_id / "brain"),
                "visibility": "personal",
            },
            "document_types": {
                "doc_types": [
                    {
                        "value": "document",
                        "label": "Document",
                        "description": "General-purpose document type.",
                    },
                    {
                        "value": "reference",
                        "label": "Reference",
                        "description": "Reference material and supporting documents.",
                    },
                ],
            },
            "lifecycle": {
                "base_states_required": True,
                "states": [
                    {"value": "active", "label": "Active"},
                    {"value": "completed", "label": "Completed"},
                    {"value": "archived", "label": "Archived", "is_terminal": True},
                    {"value": "relocated", "label": "Relocated", "is_terminal": True},
                ],
                "transitions": [
                    {"from_state": "(new)", "action": "ingest", "to_state": "active"},
                    {
                        "from_state": "active",
                        "action": "supersede",
                        "to_state": "archived",
                        "creates_edge": "supersedes",
                    },
                    {
                        "from_state": "completed",
                        "action": "supersede",
                        "to_state": "archived",
                        "creates_edge": "supersedes",
                    },
                    {"from_state": "active", "action": "complete", "to_state": "completed"},
                    {"from_state": "active", "action": "archive", "to_state": "archived"},
                    {"from_state": "completed", "action": "archive", "to_state": "archived"},
                    {"from_state": "completed", "action": "reactivate", "to_state": "active"},
                    {"from_state": "archived", "action": "reactivate", "to_state": "active"},
                    {"from_state": "active", "action": "relocate", "to_state": "relocated"},
                    {"from_state": "completed", "action": "relocate", "to_state": "relocated"},
                ],
            },
            "metadata_extraction": {
                "filename_extraction": {
                    "separator": "_",
                },
            },
            "edge_inference": {
                "tier_assignments": [
                    {
                        "edge_type": "supersedes",
                        "tier": 1,
                        "inference_rules": [{"method": "version_chain"}],
                    },
                ],
            },
            "abstraction": {"enabled": False},
        }

    async def vault_list(self) -> VaultListResponse:
        """Return every vault known to the running SAGE instance.

        Resilient per vault: a vault is listed as unavailable (and logged)
        when its backing store errors OR when the storage-presence probe says
        its durable backing is gone -- one dead vault never fails the whole
        listing. Vaults that startup skipped are listed with them. The explicit
        probe matters because an out-of-band teardown does not reliably error:
        the per-vault search_path can resolve the store's unqualified table
        names against a later entry, so a torn-down vault's queries may keep
        succeeding against tables that are not its own.

        Self-healing: if durable backing is absent and there is no stored
        configuration, evict the vault and do not report it. Failures probing
        the configuration leave the services in place.

        The answer spans every vault, so its read markers name the build that
        answered and no one vault's configuration (CAS-ADR-055).
        """
        results: list[VaultSummary] = []
        unavailable: dict[str, VaultUnavailableReason] = {}
        # Snapshot: an eviction below mutates self._registry mid-iteration.
        for vault_id, services in list(self._registry.items()):
            try:
                if await services.graph_store.storage_present(vault_id):
                    project_counts = await services.graph_store.get_document_counts_by_field(
                        "project"
                    )
                    projects = sorted(project_counts.keys())
                    # The total, not a sum over the project counts: those
                    # omit documents with no project value.
                    document_count = await services.graph_store.get_total_document_count()
                    results.append(
                        self._build_vault_summary(
                            services.config, services, projects, document_count=document_count
                        )
                    )
                    continue
                logger.error("Skipping vault %s from the listing: durable backing absent", vault_id)
                reason = VaultUnavailableReason.STORAGE_ABSENT
            except Exception:
                reason = VaultUnavailableReason.STORAGE_ERROR
                logger.exception(
                    "Skipping vault %s from the listing: backing store error", vault_id
                )
            # Best-effort reconcile -- must never re-break the listing.
            try:
                if await self._provisioner().read_vault_config(vault_id) is None:
                    await self._evict(vault_id)
                    logger.warning("Evicted vault %s: no stored configuration", vault_id)
                else:
                    unavailable[vault_id] = reason
            except (VaultMigrationInFlightError, PipelineWorkInFlightError) as exc:
                logger.warning(
                    "Vault %s has no stored configuration but a call is running on it (%s); "
                    "eviction deferred to a later listing",
                    vault_id,
                    exc.code,
                )
            except Exception:
                logger.exception("Registry reconcile for vault %s failed; left in place", vault_id)
                unavailable[vault_id] = reason
        for vault_id in list(self._skipped):
            skipped = await self._skipped_reason(vault_id)
            if skipped is not None:
                unavailable[vault_id] = skipped
        return VaultListResponse(
            vaults=results,
            count=len(results),
            unavailable_vaults=[
                UnavailableVault(id=vault_id, reason=reason)
                for vault_id, reason in sorted(unavailable.items())
            ],
            inventory_complete=self._inventory_complete,
        )

    @staticmethod
    def _provisioner() -> VaultStorageProvisioner:
        from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner

        return resolve_stack_storage_provisioner(get_stack_config())

    def installed_services(self, vault_id: str) -> "SAGEServices":
        """Return the services currently installed for ``vault_id``.

        Raises:
            VaultNotFoundError: No vault with this id is registered.
        """
        services = self._registry.get(vault_id)
        if services is None:
            raise VaultNotFoundError(
                vault_id,
                available_vaults=self._registry,
                inventory_complete=self._inventory_complete,
            )
        return services

    async def _evict(self, vault_id: str) -> None:
        """Drop a vault from the live registry and release its resources.

        Same teardown order the reload path uses -- stop the ingestion worker,
        close the timing flusher, release the per-vault storage pool. Pops
        first so a concurrent lister that also hit the error path gets ``None``
        and does not double-close.

        A migration, ingest, restore, recompute, lifecycle or metadata update
        keeps the vault installed. Eviction raises ``VaultMigrationInFlightError``
        or ``PipelineWorkInFlightError`` before the pop, with no await between
        the check and the pop, so the running call keeps the storage it writes
        through and a later listing or reload completes the eviction.
        """
        services = self._registry.get(vault_id)
        if services is None:
            return
        services.ingestion_service.refuse_replacement()
        self._registry.pop(vault_id, None)
        from sage.mcp_init import close_vault_services

        await close_vault_services(services)

    async def create_vault(self, body: CreateVaultRequest) -> VaultSummary:
        """Validate and build a vault, then store and install its configuration."""
        # The request carries the declaration as written, so a caller echoing
        # it back reports what was stored rather than what was sent.
        body.config = without_null_retired_sections(body.config)
        body.config = {key: value for key, value in body.config.items() if key != "config_version"}
        config = _validate_config(body.config)
        vault_id = config.vault.id
        _refuse_reserved_vault_id(vault_id)
        _assert_roots_within_bound_root(config)
        _assert_unique_index_names_storable(config)
        builtins = [
            item for item in EdgeTypeRegistry.default().entries() if item.origin != "auxiliary"
        ]
        declared = "edge_type_registry" in body.config
        vocabulary, _, _ = plan_auxiliary_definitions(config, builtins, replace=declared)

        provisioner = self._provisioner()
        async with self._creating(vault_id):
            schemas = await provisioner.list_vault_schemas()
            if (
                vault_id in self._registry
                or schemas.get(vault_id) is False
                or await provisioner.read_vault_config(vault_id) is not None
            ):
                raise VaultAlreadyExistsError(vault_id)

            from sage.mcp_init import (
                close_vault_services_after_failure,
                get_stack_config,
                install_vault_in_registry,
                resolve_stack_abstraction_provider,
            )

            stack_provider = resolve_stack_abstraction_provider(get_stack_config())
            created_roots: list[Path] = []
            # Remove only roots we made on known pre-commit failures. A primary-key
            # winner may own them, and a lost insert reply can follow a commit.
            services = None
            try:
                # Create an enclosing root explicitly before mkdir can make it
                # as an implicit parent of the other root.
                roots = (
                    Path(config.vault.storage_root).expanduser(),
                    Path(config.vault.brain_root).expanduser(),
                )
                for root in sorted(roots, key=lambda path: len(path.resolve().parts)):
                    try:
                        root.mkdir(parents=True)
                    except FileExistsError:
                        if not root.is_dir():
                            raise
                    else:
                        created_roots.append(root)

                services = await self._initialize_services(
                    config,
                    from_declaration=True,
                    registry_service=self,
                    abstraction_provider=stack_provider,
                    **({"edge_type_registry": vocabulary} if declared else {}),
                )
                # Count while the bundle is still private, before any competing install.
                document_count = await services.graph_store.get_total_document_count()
                pairs = declared_unique_pairs(config)
            except BaseException:
                try:
                    if services is not None:
                        await close_vault_services_after_failure(services)
                finally:
                    for root in reversed(created_roots):
                        shutil.rmtree(root, ignore_errors=True)
                raise

            try:
                generation = await provisioner.insert_vault_config(
                    vault_id,
                    config,
                    **({"unique_pairs_to_build": pairs} if pairs else {}),
                    **(
                        {"auxiliary_definitions": config.edge_type_registry.definitions()}
                        if declared
                        else {}
                    ),
                )
            except Tier3UniqueIndexBlockedError as exc:
                try:
                    await close_vault_services_after_failure(services)
                finally:
                    for root in reversed(created_roots):
                        shutil.rmtree(root, ignore_errors=True)
                collisions = collision_models(
                    await provisioner.find_unique_key_collisions(vault_id, pairs), exc
                )
                raise Tier3UniqueActivationBlockedError(
                    [c.model_dump(mode="json") for c in collisions]
                ) from exc
            except UniqueViolation as exc:
                if exc.diag.constraint_name == "vault_config_pkey":
                    await close_vault_services_after_failure(services)
                    raise VaultAlreadyExistsError(vault_id) from exc
                try:
                    await close_vault_services_after_failure(services)
                finally:
                    for root in reversed(created_roots):
                        shutil.rmtree(root, ignore_errors=True)
                raise
            except BaseException:
                await close_vault_services_after_failure(services)
                raise
            await install_vault_in_registry(
                self._registry, vault_id, services, generation=generation
            )

        body.config = stored_config_document(config)
        if declared:
            body.config["edge_type_registry"] = services.config.edge_type_registry.model_dump(
                mode="json"
            )
        return self._build_vault_summary(config, services, document_count=document_count)

    async def reload(self, vault_id: str, new_config: VaultConfig) -> "SAGEServices":
        """Close old services for a vault and reinitialize from a new config.

        Delegates to mcp_init.reload_vault_in_registry; the registry-service
        wrapper threads the registry dict and the back-reference to self so
        the new VaultConfigService is wired correctly after the reload.

        Raises:
            VaultMigrationInFlightError: ``migrate_vault`` is running on the
                vault; its services are left installed and serving.
            PipelineWorkInFlightError: an ingest, a bulk ingest or a recompute
                call is running on the vault; its services are left installed.
        """
        from sage.mcp_init import reload_vault_in_registry

        return await reload_vault_in_registry(
            self._registry, vault_id, new_config, registry_service=self
        )

    async def build_config_replacement(
        self, vault_id: str, config: VaultConfig, edge_type_registry: EdgeTypeRegistry
    ) -> SAGEServices:
        from sage.mcp_init import build_vault_for_registry

        return await build_vault_for_registry(
            self._registry,
            vault_id,
            config,
            registry_service=self,
            edge_type_registry=edge_type_registry,
        )

    async def install_config_replacement(
        self,
        vault_id: str,
        services: SAGEServices,
        generation: int,
    ) -> None:
        from sage.mcp_init import install_vault_in_registry

        await install_vault_in_registry(self._registry, vault_id, services, generation=generation)

    async def refuse_missing_config(self, vault_id: str) -> NoReturn:
        await self._evict(vault_id)
        raise VaultNotFoundError(vault_id, available_vaults=self._registry)

    def is_installed(self, vault_id: str, services: SAGEServices) -> bool:
        return self._registry.get(vault_id) is services

    async def reload_vault(self, vault_id: str) -> ReloadVaultResponse:
        """Rebuild the vault from its stored configuration without writing it.

        Raises:
            VaultMigrationInFlightError: ``migrate_vault`` is running on the vault.
            PipelineWorkInFlightError: an ingest, a bulk ingest or a recompute
                call is running on the vault. Queued work does not refuse.
        """
        from sage.mcp_init import (
            build_vault_for_registry,
            close_vault_services_after_failure,
            install_vault_in_registry,
        )

        old = await self.resolve(vault_id)
        config = old.config
        generation = None
        vocabulary = None
        if old.from_declaration:
            row = await self._provisioner().read_vault_config(vault_id, include_definitions=True)
            if row is None:
                await self.refuse_missing_config(vault_id)
            document, generation, definitions = row
            vocabulary = EdgeTypeRegistry.from_definitions(definitions)
            try:
                config = VaultConfig.model_validate(document, context=STORED_CONFIG_CONTEXT)
            except CONFIG_FAILURES as exc:
                raise config_refusal(exc) from exc

        new_services = await build_vault_for_registry(
            self._registry,
            vault_id,
            config,
            registry_service=self,
            edge_type_registry=vocabulary,
        )
        try:
            await install_vault_in_registry(
                self._registry,
                vault_id,
                new_services,
                generation=generation,
            )
        except BaseException:
            if self._registry.get(vault_id) is not new_services:
                await close_vault_services_after_failure(new_services)
            raise

        try:
            document_count: int | None = await new_services.graph_store.get_total_document_count()
        except Exception:
            logger.exception(
                "Reload of vault %s succeeded but the document count could not be read",
                vault_id,
            )
            document_count = None
        return ReloadVaultResponse(vault_id=vault_id, reloaded=True, document_count=document_count)

    @staticmethod
    def _build_vault_summary(
        config: VaultConfig,
        services: Any,
        projects: list[str] | None = None,
        *,
        document_count: int,
    ) -> VaultSummary:
        """Build a VaultSummary from a config and services instance.

        Single owner of the ``VaultConfig`` -> ``VaultSummary`` projection per
        the *CAS Projection-Point Audit Conventions* steering document
        (cas vault, doc_type=steering_document). The exhaustive-fields test
        ``test_build_vault_summary_populates_every_vault_summary_field`` in
        ``tests/sage/test_vault_registry.py`` fails closed if a field is
        added to ``VaultSummary`` (or to its sub-models ``VaultDocTypeEntry``,
        ``VaultLifecycleState``, ``VaultAdapterInfo``) but not wired through
        this factory; the test exercises the sub-models transitively on the
        first element of each sub-collection rather than splitting closure
        pairs onto each sub-model individually.

        ``document_count`` is caller-supplied because the store query that
        produces it belongs inside the listing's per-vault error guard. It
        is required rather than defaulted: a summary carrying a confident
        zero for a populated vault steers callers away from it, so the
        create path supplies the count measured before publication.
        """
        vault = config.vault
        doc_types = [
            VaultDocTypeEntry(value=dt.value, label=dt.label)
            for dt in config.document_types.doc_types
        ]
        lifecycle_states = [
            VaultLifecycleState(value=s.value, label=s.label, is_terminal=s.is_terminal)
            for s in config.lifecycle.states
        ]
        adapters = [
            VaultAdapterInfo(
                source_type=source_type.value,
                extensions=adapter.EXTENSIONS,
            )
            for source_type, adapter in services.ingestion_service.registered_adapters.items()
        ]
        return VaultSummary(
            id=vault.id,
            name=vault.name,
            description=getattr(vault, "description", None),
            document_count=document_count,
            doc_types=doc_types,
            lifecycle_states=lifecycle_states,
            adapters=adapters,
            projects=projects or [],
        )
