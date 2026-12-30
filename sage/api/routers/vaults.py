"""Vault listing, statistics, hash-check, and configuration endpoints.

GET  /sage_vaults                     -- list all configured vaults (BE-001, BE-002)
GET /sage_vaults/default-config -- the scaffold a new vault would be created with
GET /sage_vaults/maintenance/stack-config -- the stack-wide configuration
GET  /sage_vaults/{vault_id}/stats    -- vault statistics (BE-003 through BE-006)
POST /sage_vaults/{vault_id}/hash-check -- bulk hash check (BE-007 through BE-009)
GET  /sage_vaults/{vault_id}/config   -- read vault configuration
PUT  /sage_vaults/{vault_id}/config   -- update vault configuration (section-level)
POST /sage_vaults                     -- create a new vault with config
"""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError

from sage.api.dependencies import (
    get_graph_ops_service,
    get_vault_config_service,
    get_vault_id,
    get_vault_registry_service,
)
from sage.api.errors import unknown_parameter_names
from sage.api.response_docs import boundary_400, invalid_parameter_422, vault_unavailable_503
from sage.api.wire_route import WireRoute
from sage.models.schemas import (
    CreateVaultRequest,
    EdgeVocabulary,
    ErrorResponse,
    HashCheckRequest,
    HashCheckResponse,
    UpdateVaultConfigRequest,
    UpdateVaultConfigResponse,
    VaultIdStr,
    VaultListResponse,
    VaultStatsResponse,
    VaultSummary,
)
from sage.services.graph_ops import GraphOpsService
from sage.services.stack_config import get_stack_config_report
from sage.services.vault_config import VaultConfigService, config_update_request_refusal
from sage.services.vault_registry import VaultRegistryService


class _VaultWireRoute(WireRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()
        if self.name != "update_vault_config":
            return handle

        async def update(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError as exc:
                refusal = config_update_request_refusal(exc.errors(), path=("body",))
                if refusal is not None and not unknown_parameter_names(exc):
                    raise refusal from exc
                raise

        return update


router = APIRouter(route_class=_VaultWireRoute, tags=["vaults"])


@router.get(
    "/sage_vaults",
    response_model=VaultListResponse,
    responses={400: boundary_400(request=("unknown_parameter",))},
)
async def list_vaults(
    service: VaultRegistryService = Depends(get_vault_registry_service),
) -> VaultListResponse:
    """Return all vaults registered with the running SAGE instance."""
    return await service.vault_list()


# Declared ahead of the vault-scoped routes: the literal segment must be
# matched before any future /sage_vaults/{vault_id} pattern could shadow it.
@router.get(
    "/sage_vaults/default-config",
    operation_id="get_default_vault_config",
    responses={
        400: boundary_400(request=("invalid_vault_id", "unknown_parameter")),
        422: invalid_parameter_422(),
    },
)
async def get_default_vault_config(
    vault_id: VaultIdStr,
    service: VaultRegistryService = Depends(get_vault_registry_service),
) -> dict:
    """Return the default vault configuration scaffold for a vault id.

    The scaffold precedes the vault: no vault with this id need exist, and
    none is created. The id is required because it shapes the storage and
    brain roots, which the server derives rather than anything a caller can
    compute. The display name and owner come back empty for the caller to
    fill before posting the result to the create-vault endpoint.
    """
    return service.get_default_config(vault_id)


# Declared ahead of the vault-scoped routes for the same reason: the literal
# segment is matched before a vault id could be.
@router.get(
    "/sage_vaults/maintenance/stack-config",
    operation_id="get_stack_config",
    tags=["Maintenance"],
    responses={400: boundary_400(request=("unknown_parameter",))},
)
async def get_stack_config() -> dict:
    """Return the stack-wide configuration the running process loaded."""
    return get_stack_config_report()


@router.get(
    "/sage_vaults/{vault_id}/edge-types",
    operation_id="list_edge_types",
    response_model=EdgeVocabulary,
    responses={
        400: boundary_400(path=("invalid_vault_id",), request=("unknown_parameter",)),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def list_edge_types(
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: GraphOpsService = Depends(get_graph_ops_service),
) -> EdgeVocabulary:
    """Each entry carries edge_type, origin, description, resolution_policy and writable."""
    return await service.edge_types()


@router.get(
    "/sage_vaults/{vault_id}/stats",
    response_model=VaultStatsResponse,
    responses={
        400: boundary_400(path=("invalid_vault_id",), request=("unknown_parameter",)),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def vault_stats(
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: VaultConfigService = Depends(get_vault_config_service),
) -> VaultStatsResponse:
    """Return all Dashboard statistics for a vault."""
    return await service.get_stats()


@router.post(
    "/sage_vaults/{vault_id}/hash-check",
    response_model=HashCheckResponse,
    responses={
        400: boundary_400(
            path=("invalid_vault_id",), request=("invalid_sha256", "unknown_parameter")
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(),
    },
)
async def hash_check(
    body: HashCheckRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: VaultConfigService = Depends(get_vault_config_service),
) -> HashCheckResponse:
    """Bulk hash existence check against the graph store."""
    return await service.hash_check(body)


@router.get(
    "/sage_vaults/{vault_id}/config",
    responses={
        400: boundary_400(path=("invalid_vault_id",), request=("unknown_parameter",)),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        503: vault_unavailable_503(),
    },
)
async def get_vault_config(
    vault_id: VaultIdStr = Depends(get_vault_id),
    service: VaultConfigService = Depends(get_vault_config_service),
) -> dict:
    """Return the full vault configuration, including the auxiliary edge definitions."""
    return service.get_config()


@router.put(
    "/sage_vaults/{vault_id}/config",
    response_model=UpdateVaultConfigResponse,
    responses={
        400: boundary_400(
            path=("invalid_vault_id",),
            request=("unknown_parameter",),
            extra="`vault_config_validation_error`: the merged config failed "
            "schema validation, the request attempts to change `vault.id`, "
            "its `vault` section declares a retired field, "
            "or `expected_config_version` is invalid.",
        ),
        404: {
            "model": ErrorResponse,
            "description": (
                "`vault_not_found`: no vault registered with that id; `detail.available_vaults` "
                "lists the registered vaults."
            ),
        },
        409: {
            "model": ErrorResponse,
            "description": (
                "`stale_vault_config`: the expected configuration version is stale; "
                "detail carries the expected and current versions.\n\n"
                "`edge_type_in_use`: the update would remove an auxiliary type still used "
                "by edges, staging candidates or the merged configuration.\n\n"
                "`edge_type_policy_change_refused`: the update would replace the policy "
                "of an auxiliary type in use. Detail also carries the two policies. "
                "Force does not override either auxiliary type refusal.\n\n"
                "`destructive_config_change`: the update would orphan "
                "documents (removed `doc_type` or lifecycle state still has "
                "documents attached). Pass `force=true` to proceed; the "
                "warnings then appear in the success response.\n\n"
                "`tier3_unique_activation_blocked`: existing chain heads already "
                "share a value a `unique_keys` entry this update adds declares "
                "unique; nothing is written, on a dry run as on a real one. "
                "Detail carries `collisions`.\n\n"
                "`vault_migration_in_flight`: `migrate_vault` is running on this "
                "vault, so nothing is written; a dry run is still answered. "
                "Detail carries `vault_id` and the migration's ISO 8601 "
                "`start_time`; retry once it has returned.\n\n"
                "`pipeline_work_in_flight`: an ingest, a bulk ingest, a restore, "
                "`recompute_pipeline`, `recompute_abstract`, `update_lifecycles`, "
                "`update_metadata` or `recompute_deferred_vault_abstracts` is running on this "
                "vault, so nothing is written; a dry run is still answered. Queued work "
                "does not refuse. Detail carries `vault_id`; retry once the running call "
                "has returned. A covered call that starts after the "
                "configuration is stored does not refuse: the response is `updated`, with "
                "a warning to call `reload_vault`."
            ),
        },
        422: invalid_parameter_422(),
        503: vault_unavailable_503(
            "`vault_schema_busy`: the vault's storage schema needs a change that "
            "could not take its locks while the vault is in use. Nothing is written "
            "and the vault keeps serving from its current services; the same "
            "request may succeed on a later attempt. Detail carries `vault_id`."
        ),
    },
)
async def update_vault_config(
    body: UpdateVaultConfigRequest,
    vault_id: VaultIdStr = Depends(get_vault_id),
    force: bool = False,
    service: VaultConfigService = Depends(get_vault_config_service),
) -> UpdateVaultConfigResponse:
    """Update vault configuration at the section level.

    Each provided top-level section replaces the current section wholesale;
    omitted sections are preserved. Partial-section merges are not supported.

    If the merged config removes a doc_type or lifecycle state that still
    has documents attached, the request is rejected with 409 and a
    destructive_config_change error unless the caller passes
    ?force=true. With force=true, the update proceeds and the warnings
    are returned in the response.

    The complete auxiliary edge definition set is supplied in edge_type_registry.entries.
    In-use types cannot be removed or change policy, even with force.
    """
    return await service.update_config(vault_id, body, force)


@router.post(
    "/sage_vaults",
    status_code=201,
    response_model=VaultSummary,
    responses={
        400: boundary_400(
            request=("unknown_parameter",),
            extra=(
                "`vault_config_validation_error`: the supplied configuration "
                "failed schema validation or declares a retired section "
                "(detail includes the list of failed constraints)."
            ),
        ),
        409: {
            "model": ErrorResponse,
            "description": (
                "`vault_already_exists`: a vault with the requested `id` is already registered."
                "\n\n`tier3_unique_activation_blocked`: documents surviving in the "
                "vault's storage already share a value a `unique_keys` entry "
                "declares unique; the vault is not created. Detail carries "
                "`collisions`."
            ),
        },
        422: invalid_parameter_422(),
    },
)
async def create_vault(
    body: CreateVaultRequest,
    service: VaultRegistryService = Depends(get_vault_registry_service),
) -> VaultSummary:
    """Create a new vault from a full config dict.

    Builds the vault and its services, stores the configuration in PostgreSQL,
    and registers the vault in the running instance.
    """
    return await service.create_vault(body)
