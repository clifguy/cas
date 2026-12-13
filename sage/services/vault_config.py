"""Per-vault administration: stats, hash-check, config get/update.

Owns the work behind the four vault-scoped administration routes:
- GET  /sage_vaults/{vault_id}/stats       -- dashboard aggregation.
- POST /sage_vaults/{vault_id}/hash-check  -- bulk hash existence check.
- GET  /sage_vaults/{vault_id}/config      -- read full config as JSON.
- PUT  /sage_vaults/{vault_id}/config      -- update sections (with destructive
                                              -change detection and reload).

Update orchestration: validation, destructive-change detection, and YAML
write live here; the registry-mutation step (close old services, init new,
swap in the registry dict) is delegated to VaultRegistryService.reload so
registry state stays encapsulated in the registry service.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from typing import TYPE_CHECKING

from sage.adapters.interfaces import ContentStore, GraphStore
from sage.api.errors import (
    DestructiveConfigChangeError,
    Tier3UniqueActivationBlockedError,
    VaultConfigValidationError,
    VaultMigrationInFlightError,
)
from sage.config import VaultConfig, without_null_retired_sections
from sage.models.schemas import (
    HashCheckMatch,
    HashCheckRequest,
    HashCheckResponse,
    HealthIndicators,
    UpdateVaultConfigRequest,
    UpdateVaultConfigResponse,
    VaultConfigPreview,
    VaultStatsResponse,
)
from sage.services._tier3_uniqueness import (
    activate_unique_pairs,
    declared_unique_pairs,
    scan_unique_collisions,
)
from sage.services.maintenance_log import read_last_optimize_summary
from sage.vault_management import (
    _ALL_SECTIONS,
    _assert_roots_within_bound_root,
    _assert_unique_index_names_storable,
    _check_destructive_changes,
    _validate_config,
    config_path_for_vault,
    protect_edge_definitions,
    replacing_vault_services,
)

if TYPE_CHECKING:
    from sage.services.vault_registry import VaultRegistryService

logger = logging.getLogger(__name__)


class VaultConfigService:
    def __init__(
        self,
        graph_store: GraphStore,
        content_store: ContentStore,
        config: VaultConfig,
        registry_service: "VaultRegistryService | None",
        migration_started_at: Callable[[], datetime | None] | None = None,
    ) -> None:
        self._store = graph_store
        self._content_store = content_store
        self._config = config
        self._registry_service = registry_service
        # Reads when the vault's running migration began. Absent where the
        # process runs no pipeline work, so no migration can be running.
        self._migration_started_at = migration_started_at

    async def get_stats(self) -> VaultStatsResponse:
        """Return Dashboard statistics for the vault."""
        config = self._config

        total_documents = await self._store.get_total_document_count()
        by_lifecycle = await self._store.get_document_counts_by_field("lifecycle_status")
        by_doc_type = await self._store.get_document_counts_by_field("doc_type")
        by_source_type = await self._store.get_document_counts_by_field("source_type")
        total_edges = await self._store.get_total_edge_count()
        by_edge_type = await self._store.get_edge_counts_by_type()
        staging_count = await self._store.count_staging_edges()
        last_ingestion = await self._store.get_last_ingestion_at()

        # The doc-scoped health indicators are an operator worklist, so
        # they exclude documents in a terminal lifecycle state. The
        # ground is that remediating such a document is not work an
        # operator needs to take up -- not that nothing will touch it
        # again, which would be false: recover_incomplete_documents and
        # both reabstract sweeps select on pipeline_status alone and
        # reach it regardless of lifecycle. That is deliberate, because
        # a terminal state need not be permanent (the base lifecycle
        # permits archived -> reactivate), and a document that comes
        # back should not come back without an abstract.
        #
        # The surfacing case is a scanned PDF left at
        # abstraction_skipped long after a text-bearing replacement
        # superseded it and got a real abstract.
        #
        # pending_edge_count is deliberately not filtered below: a
        # staging edge is not doc-scoped and carries no lifecycle, so
        # there is no terminal state to exclude it by.
        terminal_states = tuple(sorted(config.lifecycle.terminal_states()))

        failed_count = await self._store.count_documents_by_pipeline_status(
            "failed", exclude_lifecycle_statuses=terminal_states
        )
        deferred_count = await self._store.count_documents_by_pipeline_status(
            "abstraction_skipped", exclude_lifecycle_statuses=terminal_states
        )
        interrupted_count = await self._store.count_documents_by_pipeline_status(
            "abstraction_interrupted", exclude_lifecycle_statuses=terminal_states
        )
        pending_metadata_count = await self._store.count_pending_metadata_documents(
            exclude_lifecycle_statuses=terminal_states
        )

        graph_store_size_bytes = await self._store.measured_byte_size()
        content_store_size_bytes = await self._content_store.measured_byte_size()
        content_store_row_count = await self._content_store.count_rows()
        content_store_version_count = await self._content_store.count_retained_versions()
        content_store_small_fragment_count = await self._content_store.count_small_fragments()

        vault_dir = config_path_for_vault(config.vault.id).parent
        last_optimize = read_last_optimize_summary(vault_dir)

        return VaultStatsResponse(
            total_documents=total_documents,
            by_lifecycle_status=by_lifecycle,
            by_doc_type=by_doc_type,
            by_source_type=by_source_type,
            total_edges=total_edges,
            by_edge_type=by_edge_type,
            staging_edge_count=staging_count,
            graph_store_size_bytes=graph_store_size_bytes,
            content_store_size_bytes=content_store_size_bytes,
            content_store_row_count=content_store_row_count,
            content_store_version_count=content_store_version_count,
            content_store_small_fragment_count=content_store_small_fragment_count,
            last_ingestion_at=last_ingestion,
            last_optimize=last_optimize,
            migration_started_at=(
                self._migration_started_at() if self._migration_started_at else None
            ),
            health=HealthIndicators(
                pending_metadata_count=pending_metadata_count,
                pending_edge_count=staging_count,
                deferred_abstract_count=deferred_count if config.abstraction.enabled else None,
                failed_ingestion_count=failed_count,
                interrupted_abstract_count=interrupted_count,
            ),
        )

    async def hash_check(self, body: HashCheckRequest) -> HashCheckResponse:
        """Bulk hash existence check against the graph store.

        Returns ``matches``, a dict keyed by each hash in ``body.hashes``,
        carrying a ``HashCheckMatch`` with ``exists`` and (when matched)
        the ``document_id`` of the storing document. One entry per
        distinct key; an unmatched hash is present with ``exists=False``
        rather than omitted. The answer names the configuration it was
        computed under (CAS-ADR-055), since the surviving lifecycle states
        decide which version a shared hash names.

        Canonical keys:
        ``HashCheckRequest.hashes`` carries the normalize-flavor
        ``Sha256Str`` alias, so every hash arriving here is already the
        canonical ``sha256:<64 lowercase hex>`` — the form
        ``find_documents_by_hashes`` matches on, and the form the result
        is keyed by. A caller that submitted bare or uppercase hex reads
        its result back under the canonical key, and two spellings of one
        digest collapse to a single entry.

        Empty-list short-circuit:
        ``body.hashes == []`` short-circuits to empty ``matches``
        without consulting the graph store. Every non-empty input yields
        at least one entry, so empty ``matches`` means the input was
        empty. It is not the "nothing matched" case, which returns a full
        dict of ``exists=False`` entries.

        Malformed hashes:
        Rejected at the request boundary by the alias, not here. A value
        that cannot be normalized fails with ``invalid_sha256`` (400) on
        both transports before this method is entered, so no malformed
        value reaches the store to masquerade as a miss. ``exists=False``
        therefore means exactly one thing: well-formed and absent.
        """
        response = HashCheckResponse(matches=await self._matches(body))
        response.read_meta = response.read_meta.stamped(self._config.fingerprint())
        return response

    async def _matches(self, body: HashCheckRequest) -> dict[str, HashCheckMatch]:
        if not body.hashes:
            return {}

        # Deduplicate before the lookup. Normalization collapses variant
        # spellings of one digest to a single string -- a case the contract
        # above advertises -- so without this a caller passing two spellings
        # would send one value to the store twice and read one row back twice
        # under a single key. Insertion order is preserved.
        unique_hashes = list(dict.fromkeys(body.hashes))

        matches = await self._store.find_documents_by_hashes(
            unique_hashes,
            prefer_lifecycle_statuses=self._config.lifecycle.supersession_surviving_states(),
        )

        result: dict[str, HashCheckMatch] = {}
        for h in unique_hashes:
            if h in matches:
                result[h] = HashCheckMatch(exists=True, document_id=matches[h])
            else:
                result[h] = HashCheckMatch(exists=False)
        return result

    def get_config(self) -> dict:
        """Return the full vault configuration as a plain dict."""
        return self._config.model_dump()

    async def update_config(
        self,
        vault_id: str,
        body: UpdateVaultConfigRequest,
        force: bool,
    ) -> UpdateVaultConfigResponse:
        """Update vault configuration at the section level.

        Each provided top-level section replaces the current section
        wholesale; omitted sections are preserved.

        If the merged config removes a doc_type or lifecycle state that
        still has documents attached, raises DestructiveConfigChangeError
        unless ``force`` is True.

        When ``body.dry_run`` is True, runs the merge, schema
        validation, vault.id-change check, and destructive-change
        detection, but skips ``_write_config_yaml`` and
        ``_registry_service.reload``. Dry-run NEVER raises
        ``DestructiveConfigChangeError``; warnings are always returned
        in the response body so the caller can decide whether to
        retry with ``force=True``. ``force`` is a no-op on dry-run.

        A real run raises ``VaultMigrationInFlightError`` while
        ``migrate_vault`` runs on the vault, before writing anything; a dry
        run is still answered.
        """
        if self._registry_service is None:
            raise RuntimeError(
                "VaultConfigService.update_config requires a registry service "
                "back-reference; this service was constructed in a context "
                "(e.g. a test fixture) that did not wire one."
            )

        old_config = self._config
        if vault_id != old_config.vault.id:
            raise VaultConfigValidationError(["Requested vault does not match the loaded vault"])

        merged = old_config.model_dump()
        # Exclude `dry_run` from the body dict — it's a request
        # control field, not a config section. (`_ALL_SECTIONS` filtering
        # below would skip it anyway, but excluding here keeps `merged`
        # clean for the section-diff computation.)
        body_dict = body.model_dump(exclude_none=True, exclude={"dry_run"})
        for section in _ALL_SECTIONS:
            if section in body_dict:
                merged[section] = body_dict[section]
        merged = without_null_retired_sections(merged)

        if "vault" in body_dict and body_dict["vault"].get("id") != vault_id:
            raise VaultConfigValidationError(
                ["vault.id cannot be changed; create a new vault instead"]
            )

        new_config = _validate_config(merged)
        _assert_roots_within_bound_root(new_config, previous=old_config)
        _assert_unique_index_names_storable(new_config, previous=old_config)

        guard = nullcontext() if body.dry_run else replacing_vault_services(self._store)
        with guard:
            return await self._apply_config(body, force, new_config, body_dict, merged)

    async def _apply_config(
        self,
        body: UpdateVaultConfigRequest,
        force: bool,
        new_config: VaultConfig,
        body_dict: dict,
        merged: dict,
    ) -> UpdateVaultConfigResponse:
        old_config = self._config
        # Storage and registry operations belong to this service's bound vault.
        vault_id = old_config.vault.id
        await protect_edge_definitions(old_config, new_config, self._store)
        warnings = await _check_destructive_changes(old_config, new_config, self._store)

        # A newly declared unique_keys entry is refused, on a preview as on
        # a real run, while chain heads already share a value: declaring it
        # would leave a constraint the substrate cannot enforce (CAS-ADR-031
        # §5). Entries declared before this write are not re-litigated here.
        old_pairs = declared_unique_pairs(old_config)
        new_pairs = declared_unique_pairs(new_config)
        added_pairs = [pair for pair in new_pairs if pair not in old_pairs]
        unbuilt_pairs = [
            pair for pair in added_pairs if not await self._store.tier3_unique_index_exists(*pair)
        ]
        blocking = [
            collision
            for pair in unbuilt_pairs
            for collision in await scan_unique_collisions(self._store, *pair)
        ]
        if blocking:
            raise Tier3UniqueActivationBlockedError([c.model_dump(mode="json") for c in blocking])

        # Dry-run path — compute the section-level diff and
        # return the preview without writing yaml or reloading the
        # registry. dry-run never raises DestructiveConfigChangeError;
        # warnings (if any) appear in the response body so the caller
        # can decide whether to follow up with a real-run + force.
        if body.dry_run:
            old_dump = old_config.model_dump()
            changed_sections = [
                section
                for section in _ALL_SECTIONS
                if section in body_dict and merged[section] != old_dump.get(section)
            ]
            return UpdateVaultConfigResponse(
                status="previewed",
                vault_id=vault_id,
                warnings=warnings,
                dry_run=True,
                preview=VaultConfigPreview(changed_sections=changed_sections),
            )

        if warnings and not force:
            raise DestructiveConfigChangeError(warnings)

        # The write ends in a reload, which a running migration refuses.
        # Refuse here, before anything is written, so the stored declaration
        # never runs ahead of the services that serve the vault.
        started = self._migration_started_at() if self._migration_started_at else None
        if started is not None:
            raise VaultMigrationInFlightError(vault_id, started)

        # CAS-ADR-043: persist the merged configuration through the active
        # profile's vault-source store so the write is binding-agnostic.
        from sage.mcp_init import (
            get_stack_config,
            get_vault_root,
            resolve_stack_vault_source_store,
        )

        vault_source_store = resolve_stack_vault_source_store(
            get_stack_config(), vault_root=get_vault_root()
        )
        # A missing filesystem locator says nothing about remote declarations.
        old_yaml_bytes = vault_source_store.read_config_bytes(vault_id)
        declarations = self._registry_service.declarations
        declarations.check(vault_id, old_yaml_bytes)

        # Build the new indexes before anything is persisted. The build is
        # the authority on a duplicate written since the scan: it fails, and
        # the write is refused with nothing left behind.
        try:
            raced = (await activate_unique_pairs(self._store, unbuilt_pairs)).collisions
        except BaseException:
            await _drop_unique_indexes(self._store, unbuilt_pairs)
            raise
        if raced:
            await _drop_unique_indexes(self._store, unbuilt_pairs)
            raise Tier3UniqueActivationBlockedError([c.model_dump(mode="json") for c in raced])

        try:
            # A remote write can commit before its acknowledgement is lost.
            # Keep the write itself inside the pre-publication rollback scope.
            declarations.write(vault_source_store, vault_id, old_yaml_bytes, merged)
            reloaded = await self._registry_service.reload(vault_id, new_config)
        except BaseException:
            # Publication commits the new configuration and indexes. Even
            # cancellation during old-service teardown must preserve them.
            if self._store.configuration_replaced:
                raise
            # Roll back the yaml so persisted state continues to match the
            # in-memory registry, which still holds the old services per
            # reload_vault_in_registry's build-new-first guarantee. The
            # original exception is the one that propagates -- rollback
            # failures are logged and swallowed so they cannot mask the
            # cause.
            try:
                declarations.restore(vault_source_store, vault_id, old_yaml_bytes, merged)
            except BaseException:
                # The old vocabulary may no longer match durable storage.
                # Refuse inserts until a successful replacement reconciles it.
                self._store.configuration_uncertain = True
                logger.exception(
                    "rollback of vault_config.yaml failed after update "
                    "failure for vault_id=%s; stored declaration may diverge "
                    "from in-memory state",
                    vault_id,
                )
            await _drop_unique_indexes(self._store, unbuilt_pairs)
            raise

        # A withdrawn declaration's index went with the reload, which drops
        # every index the new configuration does not declare.

        return UpdateVaultConfigResponse(
            status="updated",
            vault_id=vault_id,
            warnings=warnings,
            dry_run=False,
            preview=None,
            tier3_uniqueness_activations=reloaded.tier3_uniqueness_activations,
            tier3_uniqueness_collisions=reloaded.tier3_uniqueness_collisions,
        )


async def _drop_unique_indexes(store: GraphStore, pairs: list[tuple[str, str]]) -> None:
    """Drop the unique indexes for ``pairs``; a failure is logged, since it
    runs on a path that is already reporting another outcome."""
    for doc_type, field in pairs:
        try:
            await store.drop_tier3_unique_index(doc_type, field)
        except Exception:
            logger.exception(
                "could not drop the unique index for %s.%s; it remains enforced",
                doc_type,
                field,
            )
