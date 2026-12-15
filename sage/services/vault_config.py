"""Per-vault administration: stats, hash-check, config get/update.

Owns the work behind the four vault-scoped administration routes:
- GET  /sage_vaults/{vault_id}/stats       -- dashboard aggregation.
- POST /sage_vaults/{vault_id}/hash-check  -- bulk hash existence check.
- GET  /sage_vaults/{vault_id}/config      -- read full config as JSON.
- PUT  /sage_vaults/{vault_id}/config      -- update sections (with destructive
                                              -change detection and reload).

Update validation and persistence live here. VaultRegistryService builds and
installs replacement services around the configuration transaction.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import MISSING

from sage.adapters.interfaces import ContentStore, GraphStore
from sage.api.errors import (
    DestructiveConfigChangeError,
    EdgeTypeInUseError,
    EdgeTypePolicyChangeRefusedError,
    StaleVaultConfigError,
    Tier3UniqueActivationBlockedError,
    VaultConfigValidationError,
    VaultMigrationInFlightError,
)
from sage.config import STORED_CONFIG_CONTEXT, VaultConfig, without_null_retired_sections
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
    auxiliary_use_refusal,
    plan_auxiliary_definitions,
    vault_dir_for_vault,
)

if TYPE_CHECKING:
    from sage.services.vault_registry import VaultRegistryService

logger = logging.getLogger(__name__)


def config_update_request_refusal(
    errors: list[dict], *, path: tuple[str, ...] = ()
) -> VaultConfigValidationError | None:
    """Translate configuration field shape errors on either request surface."""
    if any(tuple(error["loc"]) == (*path, "expected_config_version") for error in errors):
        return VaultConfigValidationError(
            ["expected_config_version must be a positive decimal string"]
        )
    if any(tuple(error["loc"]) == (*path, "edge_type_registry") for error in errors):
        return VaultConfigValidationError(["edge_type_registry must be an object with entries"])
    return None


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
        self.config_generation: int | None = None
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

        vault_dir = vault_dir_for_vault(config.vault.id)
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
        document = self._config.model_dump()
        if self.config_generation is not None:
            document["config_version"] = str(self.config_generation)
        return document

    async def update_config(
        self,
        vault_id: str,
        body: UpdateVaultConfigRequest,
        force: bool,
    ) -> UpdateVaultConfigResponse:
        """Merge and build a candidate before committing its stored configuration."""
        from sage.mcp_init import close_vault_services

        registry = self._registry_service
        if registry is None:
            raise RuntimeError("Updating a vault configuration requires a bound registry")

        supplied_version = body.expected_config_version
        expected = None if supplied_version is MISSING else supplied_version

        provisioner = registry._provisioner()
        row = await provisioner.read_vault_config(vault_id)
        if row is None:
            await registry.refuse_missing_config(vault_id)
        document, generation = row
        stored_version = str(generation)
        version_warnings: list[str] = []
        if expected is not None and expected != stored_version:
            if not body.dry_run:
                raise StaleVaultConfigError(expected, stored_version)
            version_warnings.append(
                f"Expected vault configuration version {expected}; current version is "
                f"{stored_version}; force does not override this"
            )
        old_config = VaultConfig.model_validate(document, context=STORED_CONFIG_CONTEXT)
        merged = old_config.model_dump(mode="json")
        body_dict = body.model_dump(
            exclude_none=True,
            exclude={"dry_run", "expected_config_version", "edge_type_registry"},
        )
        if body.edge_type_registry is not MISSING:
            body_dict["edge_type_registry"] = body.edge_type_registry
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

        definitions = await self._store.list_edge_type_definitions()
        vocabulary, changes, references = plan_auxiliary_definitions(
            new_config, definitions, replace="edge_type_registry" in body_dict
        )
        findings: list[EdgeTypeInUseError | EdgeTypePolicyChangeRefusedError] = []
        for change in changes:
            if change.removes_row:
                edges, staged = await self._store.count_edge_type_uses(change.name)
                locations = references.get(change.name, [])
                if edges or staged or locations:
                    findings.append(auxiliary_use_refusal(change, edges, staged, locations))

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
                if section in body_dict
                and section != "edge_type_registry"
                and merged[section] != old_dump.get(section)
            ]
            if changes:
                changed_sections.append("edge_type_registry")
            return UpdateVaultConfigResponse(
                status="previewed",
                vault_id=vault_id,
                warnings=version_warnings
                + warnings
                + [f"{finding.message}; force does not override this" for finding in findings],
                config_version=stored_version,
                dry_run=True,
                preview=VaultConfigPreview(changed_sections=changed_sections),
            )

        if warnings and not force:
            raise DestructiveConfigChangeError(warnings)
        if findings:
            raise findings[0]

        # The write ends in a reload, which a running migration refuses.
        # Refuse here, before anything is written, so the stored declaration
        # never runs ahead of the services that serve the vault.
        started = self._migration_started_at() if self._migration_started_at else None
        if started is not None:
            raise VaultMigrationInFlightError(vault_id, started)

        replacement = None
        try:
            raced = (await activate_unique_pairs(self._store, unbuilt_pairs)).collisions
            if raced:
                raise Tier3UniqueActivationBlockedError([c.model_dump(mode="json") for c in raced])
            replacement = await registry.build_config_replacement(vault_id, new_config, vocabulary)
            registry.installed_services(vault_id).ingestion_service.refuse_during_migration()
            committed, current = await provisioner.update_vault_config(
                vault_id,
                new_config,
                generation,
                **({"definition_changes": changes} if changes else {}),
            )
            if not committed:
                if current is None:
                    await registry.refuse_missing_config(vault_id)
                raise StaleVaultConfigError(expected or stored_version, str(current))
        except BaseException:
            try:
                if unbuilt_pairs:
                    current_row = await provisioner.read_vault_config(vault_id)
                    if current_row is not None or await provisioner.schema_exists(vault_id):
                        surviving_pairs = (
                            declared_unique_pairs(
                                VaultConfig.model_validate(
                                    current_row[0], context=STORED_CONFIG_CONTEXT
                                )
                            )
                            if current_row is not None
                            else ()
                        )
                        # A winning update may have closed this service's store.
                        # Keep the replacement open until its index cleanup is done.
                        live = replacement or registry.installed_services(vault_id)
                        await _drop_unique_indexes(
                            live.graph_store,
                            [pair for pair in unbuilt_pairs if pair not in surviving_pairs],
                        )
            except Exception:
                logger.exception("could not reconcile indexes after an unsuccessful config update")
            finally:
                if replacement is not None:
                    await close_vault_services(replacement)
            raise

        try:
            await registry.install_config_replacement(vault_id, replacement, current)
        except VaultMigrationInFlightError:
            await close_vault_services(replacement)
            warnings.append("stored; call reload_vault when migrate_vault completes")
        except BaseException:
            if not registry.is_installed(vault_id, replacement):
                await close_vault_services(replacement)
            raise

        return UpdateVaultConfigResponse(
            status="updated",
            vault_id=vault_id,
            warnings=warnings,
            dry_run=False,
            preview=None,
            config_version=str(current),
            tier3_uniqueness_activations=replacement.tier3_uniqueness_activations,
            tier3_uniqueness_collisions=replacement.tier3_uniqueness_collisions,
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
