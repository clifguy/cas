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

import logging
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from sage.api.errors import (
    Tier3UniqueActivationBlockedError,
    VaultAlreadyExistsError,
    VaultConfigValidationError,
    VaultMigrationInFlightError,
    VaultNotFoundError,
)
from sage.config import VaultConfig, without_null_retired_sections
from sage.models.schemas import (
    CreateVaultRequest,
    ReloadVaultResponse,
    VaultAdapterInfo,
    VaultDocTypeEntry,
    VaultLifecycleState,
    VaultListResponse,
    VaultSummary,
)
from sage.services._tier3_uniqueness import activate_unique_pairs, declared_unique_pairs
from sage.vault_management import (
    CONFIG_FAILURES,
    DeclarationWrites,
    _assert_roots_within_bound_root,
    _assert_unique_index_names_storable,
    _validate_config,
    bound_vault_root,
    config_refusal,
    protect_edge_definitions,
    replacing_vault_services,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from sage.mcp_init import SAGEServices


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
        self._creating: set[str] = set()
        self.declarations = DeclarationWrites()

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

    async def list_vaults(self) -> list[VaultSummary]:
        """Return all vaults registered with the running SAGE instance.

        Resilient per vault: a vault is skipped from the listing (and logged)
        when its backing store errors OR when the storage-presence probe says
        its durable backing is gone -- one dead vault never fails the whole
        listing. Mirrors the log-and-drop discipline of the startup discovery
        loop. The explicit probe matters because an out-of-band teardown does
        not reliably error: the per-vault search_path can resolve the store's
        unqualified table names against a later entry, so a torn-down vault's
        queries may keep succeeding against tables that are not its own.

        Self-healing: when the skipped vault is also gone from vault-source
        discovery (a completed teardown removes both the schema and the config),
        it is evicted from the live registry so the stale entry does not linger
        until the next restart. A skipped vault whose config is still present is
        left in place -- a transient error (or a half-completed teardown, which
        a restart repairs by re-bootstrapping from the surviving config) must
        not destroy the registry entry.
        """
        results: list[VaultSummary] = []
        # Computed once, lazily, only if a vault is skipped -- discovery can be
        # a remote round-trip under the document-store binding.
        discovered_ids: set[str] | None = None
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
            except Exception:
                logger.exception(
                    "Skipping vault %s from the listing: backing store error", vault_id
                )
            # Best-effort reconcile -- must never re-break the listing.
            try:
                if discovered_ids is None:
                    discovered_ids = self._discovered_vault_ids()
                if vault_id not in discovered_ids and self._registry.get(vault_id) is services:
                    await self._evict(vault_id)
                    logger.warning(
                        "Evicted vault %s from the registry: no longer present in "
                        "vault-source discovery",
                        vault_id,
                    )
            except VaultMigrationInFlightError:
                logger.warning(
                    "Vault %s is no longer present in vault-source discovery but "
                    "migrate_vault is running on it; eviction deferred to a later listing",
                    vault_id,
                )
            except Exception:
                logger.exception("Registry reconcile for vault %s failed; left in place", vault_id)
        return results

    async def vault_list(self) -> VaultListResponse:
        """Return the registered vaults as a read response.

        The answer spans every vault, so its read markers name the build that
        answered and no one vault's configuration (CAS-ADR-055).
        """
        vaults = await self.list_vaults()
        return VaultListResponse(vaults=vaults, count=len(vaults))

    def _discovered_vault_ids(self) -> set[str]:
        """Ids of the vaults the active profile's vault-source store currently holds.

        Resolves the store the same way ``create_vault`` does (CAS-ADR-043).
        ``discover()`` -- not ``config_locator`` -- is the profile-invariant
        existence signal: the document-store binding returns ``None`` from
        ``config_locator`` by design, so a config-locator check would wrongly
        report every cloud vault as gone.
        """
        from sage.mcp_init import (
            get_stack_config,
            get_vault_root,
            resolve_stack_vault_source_store,
        )

        store = resolve_stack_vault_source_store(get_stack_config(), vault_root=get_vault_root())
        return {d.vault_id for d in store.discover() if d.vault_id}

    def installed_services(self, vault_id: str) -> "SAGEServices":
        """Return the services currently installed for ``vault_id``.

        Raises:
            VaultNotFoundError: No vault with this id is registered.
        """
        services = self._registry.get(vault_id)
        if services is None:
            raise VaultNotFoundError(vault_id, available_vaults=self._registry)
        return services

    async def _evict(self, vault_id: str) -> None:
        """Drop a vault from the live registry and release its resources.

        Same teardown order the reload path uses -- stop the ingestion worker,
        close the timing flusher, release the per-vault storage pool. Pops
        first so a concurrent lister that also hit the error path gets ``None``
        and does not double-close.

        A vault on which ``migrate_vault`` is running is left in place: the
        call raises ``VaultMigrationInFlightError`` before the pop, with no
        await between the check and the pop, so the migration keeps the
        storage it writes through and a later listing completes the eviction.
        """
        services = self._registry.get(vault_id)
        if services is None:
            return
        services.ingestion_service.refuse_during_migration()
        # A recreation can start as soon as this id disappears. Exclude
        # in-flight inserts and leave any outstanding service references fenced.
        with replacing_vault_services(services.graph_store):
            self._registry.pop(vault_id, None)
            services.graph_store.configuration_replaced = True
            try:
                await services.ingestion_service.stop_worker()
            finally:
                try:
                    services.close_timing()
                finally:
                    await services.close_storage()

    async def create_vault(self, body: CreateVaultRequest) -> VaultSummary:
        """Create a new vault from a full config dict.

        Validates the config, creates the vault directories, writes
        vault_config.yaml, initializes services, and registers the vault.
        """
        # The request carries the declaration as written, so a caller echoing
        # it back reports what was stored rather than what was sent.
        body.config = without_null_retired_sections(body.config)
        config = _validate_config(body.config)
        vault_id = config.vault.id
        _refuse_reserved_vault_id(vault_id)
        _assert_roots_within_bound_root(config)
        _assert_unique_index_names_storable(config)

        # REST and MCP share this service. Reserve the id without yielding
        # before taking a snapshot or starting a build. A placeholder in the
        # registry would expose a partially initialized vault to readers.
        if vault_id in self._registry or vault_id in self._creating:
            raise VaultAlreadyExistsError(vault_id)
        self._creating.add(vault_id)
        try:
            return await self._create_reserved_vault(config, body)
        finally:
            self._creating.remove(vault_id)

    async def _create_reserved_vault(
        self, config: VaultConfig, body: CreateVaultRequest
    ) -> VaultSummary:
        vault_id = config.vault.id

        # CAS-ADR-042/043: thread the active deployment profile's abstraction
        # binding through (local profile -> the stack-built provider,
        # CAS-ADR-030), and persist the configuration declaration through the
        # profile's vault-source store so provisioning is an act against the
        # store rather than a hard-coded filesystem write.
        from sage.mcp_init import (
            get_stack_config,
            get_vault_root,
            resolve_stack_abstraction_provider,
            resolve_stack_vault_source_store,
        )

        stack_config = get_stack_config()
        stack_provider = resolve_stack_abstraction_provider(stack_config)
        vault_source_store = resolve_stack_vault_source_store(
            stack_config, vault_root=get_vault_root()
        )

        config_path = vault_source_store.config_locator(vault_id)
        # A missing filesystem locator says nothing about remote declarations.
        old_yaml_bytes = vault_source_store.read_config_bytes(vault_id)
        declarations = self.declarations
        declarations.check(vault_id, old_yaml_bytes)
        # Only the roots this call brings into existence are its to remove if
        # initialization fails; one that already existed is left as found.
        created_roots = [
            root
            for root in (
                Path(config.vault.storage_root).expanduser(),
                Path(config.vault.brain_root).expanduser(),
            )
            if not root.exists()
        ]
        for root in created_roots:
            root.mkdir(parents=True, exist_ok=True)

        try:
            # A failed remote acknowledgement may follow a successful write.
            declarations.write(vault_source_store, vault_id, old_yaml_bytes, body.config)
            services = await self._initialize_services(
                config,
                config_path=config_path,
                from_declaration=True,
                registry_service=self,
                abstraction_provider=stack_provider,
            )
            # A schema that survived an eviction can already hold rows that
            # collide; the declaration is then refused like any config write
            # that would declare an unenforceable constraint (CAS-ADR-031 §5).
            # A new vault's declarations are enforced before it is
            # registered. A load-time build that failed for a reason other
            # than a collision is retried with its error surfaced; one that
            # still cannot complete refuses the creation like a collision.
            active = {(a.doc_type, a.field) for a in services.tier3_uniqueness_activations}
            unenforced = [pair for pair in declared_unique_pairs(config) if pair not in active]
            if unenforced:
                try:
                    if services.tier3_uniqueness_collisions:
                        raise Tier3UniqueActivationBlockedError(
                            [
                                c.model_dump(mode="json")
                                for c in services.tier3_uniqueness_collisions
                            ]
                        )
                    await activate_unique_pairs(services.graph_store, unenforced)
                except BaseException:
                    try:
                        for doc_type, field in services.tier3_uniqueness_built:
                            try:
                                await services.graph_store.drop_tier3_unique_index(doc_type, field)
                            except Exception:
                                logger.exception(
                                    "could not drop the unique index for %s.%s", doc_type, field
                                )
                    finally:
                        services.close_timing()
                        await services.close_storage()
                    raise
            self._registry[vault_id] = services
        except BaseException:
            # Restore the stored declaration so the user can retry create_vault
            # cleanly. A failed initialize_services releases what it built
            # itself, and nothing can fail once the services are registered.
            # The original exception propagates; rollback failures log and
            # are swallowed.
            try:
                declarations.restore(vault_source_store, vault_id, old_yaml_bytes, body.config)
                for root in created_roots:
                    shutil.rmtree(root, ignore_errors=True)
            except BaseException:
                logger.exception(
                    "rollback of vault_config.yaml failed after create_vault "
                    "failure for vault_id=%s; stored declaration may diverge",
                    vault_id,
                )
            raise

        # Read the count rather than assume zero: creation checks only the
        # in-memory registry, so an id re-created over a schema that survived
        # an eviction may already hold documents.
        document_count = await services.graph_store.get_total_document_count()
        return self._build_vault_summary(config, services, document_count=document_count)

    async def reload(self, vault_id: str, new_config: VaultConfig) -> "SAGEServices":
        """Close old services for a vault and reinitialize from a new config.

        Delegates to mcp_init.reload_vault_in_registry; the registry-service
        wrapper threads the registry dict and the back-reference to self so
        the new VaultConfigService is wired correctly after the reload.

        Raises:
            VaultMigrationInFlightError: ``migrate_vault`` is running on the
                vault; its services are left installed and serving.
        """
        from sage.mcp_init import reload_vault_in_registry

        return await reload_vault_in_registry(
            self._registry, vault_id, new_config, registry_service=self
        )

    async def reload_vault(self, vault_id: str) -> ReloadVaultResponse:
        """Rebuild a vault's services from its declaration as it now stands.

        A vault loaded from a declaration re-reads it through the active
        profile's vault-source store (CAS-ADR-043), so an edit SAGE did not
        make takes effect; a vault built from an in-memory config reuses it.
        Which of the two a vault is was recorded when it was loaded, since a
        binding with no filesystem path carries no ``config_path`` to tell by.
        The rebuild is build-new-first: on failure the error propagates and
        the registry slot keeps the old, still-serving services.

        ``document_count`` is read after the new services are installed. A
        failure there degrades the count to ``None`` rather than reporting a
        failed reload, since a caller acting on that error would tear down
        services that are already correct. The guard is broad because the
        count reaches the store with no service layer to translate a driver
        error into a typed one.

        Raises:
            VaultNotFoundError: No vault with this id is registered.
            VaultConfigValidationError: The declaration on the store is not
                valid YAML, or does not validate as a vault configuration.
            VaultMigrationInFlightError: ``migrate_vault`` is running on the
                vault; its services are left installed and serving.
        """
        from sage.mcp_init import (
            get_stack_config,
            reload_vault_in_registry,
            resolve_stack_vault_source_store,
        )
        from sage.vault_source_binding import DiscoveredVault

        old_services = self._registry.get(vault_id)
        if old_services is None:
            raise VaultNotFoundError(vault_id, available_vaults=self._registry)
        # Storage access belongs to the installed vault, including any
        # recovery read before the ordinary declaration load.
        installed_id = old_services.config.vault.id
        if installed_id != vault_id:
            raise VaultConfigValidationError(["Requested vault does not match the loaded vault"])
        config_path = old_services.config_path
        if old_services.from_declaration:
            store = resolve_stack_vault_source_store(get_stack_config())
            self.declarations.check_reload(installed_id, store)
            try:
                config = store.load_config(
                    DiscoveredVault(config_path=config_path, vault_id=installed_id)
                )
            except CONFIG_FAILURES as exc:
                # The declaration this reload exists to pick up is the one a
                # caller just edited, so a malformed edit is an ordinary
                # outcome of the operation rather than an internal error. The
                # refusal names what to correct; the vault keeps serving from
                # the services it already has, since nothing has been torn
                # down at this point.
                raise config_refusal(exc) from exc
        else:
            if old_services.graph_store.configuration_uncertain:
                raise VaultConfigValidationError(
                    ["Reapply the vault configuration before writing edges."]
                )
            config = old_services.config

        with replacing_vault_services(old_services.graph_store):
            if old_services.config.edge_type_registry != config.edge_type_registry:
                await protect_edge_definitions(
                    old_services.config, config, old_services.graph_store
                )
            new_services = await reload_vault_in_registry(
                self._registry,
                vault_id,
                config,
                config_path=config_path,
                registry_service=self,
                from_declaration=old_services.from_declaration,
            )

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
        create path states its zero explicitly.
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
