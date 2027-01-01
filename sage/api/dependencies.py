"""FastAPI dependency injection for vault scoping and service access.

Multi-vault: all service dependencies resolve via the vault registry
keyed by vault_id. The get_vault_id dependency validates the vault_id
and makes it available downstream. Service dependencies use it to
look up the correct SAGEServices instance.
"""

import json
from contextlib import suppress

from fastapi import Depends, Request
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_flat_dependant
from fastapi.params import Form
from fastapi.routing import APIRoute

from sage.adapters.interfaces import GraphStore
from sage.api.errors import UnknownParameterError, VaultNotFoundError, request_operation_name
from sage.config import VaultConfig
from sage.mcp_init import SAGEServices
from sage.models.schemas import VaultIdStr
from sage.request_identity import note_agent_argument
from sage.services.documents import DocumentsService
from sage.services.graph_ops import GraphOpsService
from sage.services.ingestion import IngestionService
from sage.services.lifecycle import LifecycleService
from sage.services.maintenance import MaintenanceService
from sage.services.metadata import MetadataService
from sage.services.retrieval import RetrievalService
from sage.services.staging_edges import StagingEdgesService
from sage.services.transfer import TransferStore, get_transfer_store
from sage.services.utilities import UtilitiesService
from sage.services.vault_config import VaultConfigService
from sage.services.vault_registry import VaultRegistryService
from sage.storage.locks import DocumentLockManager


async def note_request_agent(request: Request) -> None:
    """Keep the ``agent`` a request body names, for the record of the call.

    Attached ahead of every other dependency, so a request refused by any of
    them is still recorded under the agent it named. It reads only a body the
    framework has already read for the operation, never a streamed one. A
    multipart operation carries its arguments as JSON in the ``metadata`` field.
    """
    route = request.scope.get("route")
    if not isinstance(route, APIRoute):
        return
    body_params = _flat_dependant(route).body_params
    if any(isinstance(param.field_info, Form) for param in body_params):
        metadata = (await request.form()).get("metadata")
        if isinstance(metadata, str):
            note_agent_argument(_json_value(metadata))
    elif body_params:
        # Refusing an unreadable body is left to the operation's own binding.
        with suppress(ValueError, RecursionError):
            note_agent_argument(await request.json())


async def refuse_undeclared_parameters(request: Request) -> None:
    """Refuse a request name the operation a request reached does not declare.

    The framework binds the names an operation declares and passes over the
    rest, so an undeclared one -- a misspelling, a parameter from another
    operation -- would change nothing and say nothing. Refusing it here,
    before the operation runs, holds the whole request to what the operation
    declares, as the MCP surface holds its arguments (CAS-ADR-037,
    CAS-ADR-052). Two places are checked; a body field an operation's request
    model does not declare is refused by the model itself.

    * The query string, on every operation.
    * A JSON object body sent to an operation whose published contract
      declares no request body. Its parameters are its path and query, so any
      field names nothing it accepts. An operation that streams a request body
      it declares only in the published contract -- the upload leg of a byte
      transfer -- is exempt by that declaration, so its stream is never
      buffered here. An empty object names no field and is accepted.

    Attached to the Core API routers as a router-level dependency, so it runs
    ahead of each operation's own parameters: an undeclared query parameter is
    reported before an undeclared body field.
    """
    route = request.scope.get("route")
    if not isinstance(route, APIRoute):
        return
    flat = _flat_dependant(route)

    declared = frozenset(param.alias for param in flat.query_params)
    rejected = sorted({name for name in request.query_params if name not in declared})
    if rejected:
        raise UnknownParameterError(request_operation_name(request), rejected, sorted(declared))

    if flat.body_params or not _is_json(request):
        return
    published_bodies = getattr(request.app.state, "operations_declaring_a_body", frozenset())
    if (route.path_format, request.method.lower()) in published_bodies:
        return
    fields = _json_object_fields(await request.body())
    if fields:
        raise UnknownParameterError(request_operation_name(request), fields, [])


_FLAT_DEPENDANT_ATTR = "_refusal_flat_dependant"


def _flat_dependant(route: APIRoute) -> Dependant:
    """Return a route's flattened dependant, computed once and kept on the route.

    A route's declared parameters are fixed when it is built, so the walk is
    done on its first request rather than on every one, and the result lives
    exactly as long as the route that owns it.
    """
    flat = getattr(route, _FLAT_DEPENDANT_ATTR, None)
    if flat is None:
        flat = get_flat_dependant(route.dependant)
        setattr(route, _FLAT_DEPENDANT_ATTR, flat)
    return flat


def _is_json(request: Request) -> bool:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def _json_object_fields(body: bytes) -> list[str]:
    """Return the sorted field names of a JSON object body, or none for anything else."""
    payload = _json_value(body)
    return sorted(payload) if isinstance(payload, dict) else []


def _json_value(text: bytes | str) -> object:
    """Return the value a JSON text holds, or ``None`` if it is empty or unreadable."""
    try:
        return json.loads(text) if text.strip() else None
    except ValueError, RecursionError:
        return None


def _get_services(request: Request, vault_id: str) -> SAGEServices:
    """Look up SAGEServices for a vault_id that has already passed shape and registry checks."""
    registry: dict[str, SAGEServices] = request.app.state.vault_registry
    if vault_id not in registry:
        raise VaultNotFoundError(vault_id, available_vaults=registry)
    return registry[vault_id]


async def get_vault_id(
    vault_id: VaultIdStr,
    request: Request,
) -> VaultIdStr:
    """Validate vault_id against loaded vault registry.

    The ``VaultIdStr`` alias on the parameter enforces shape via Pydantic at
    request binding, before this function runs; the boundary translates that
    rejection into the structured ``invalid_vault_id`` (400) envelope rather
    than a framework-native 422 (CAS-ADR-040), and every vault-scoped
    operation declares it. The vault is then resolved here, which refuses an
    unknown one with ``VaultNotFoundError`` (404) and one that exists but was
    skipped at startup with ``VaultUnavailableError`` (503).

    This annotation is the one that runs for every vault-scoped route. A route
    binds ``vault_id`` from ``Depends(get_vault_id)``, and FastAPI does not
    validate a dependency's return value against the endpoint's own
    annotation, so an alias written there is inert.

    The bare annotation (no ``Path(...)`` default) is deliberate: FastAPI
    strips the ``AfterValidator`` from an ``Annotated`` type when a
    ``Path(...)`` factory is also present as the default value. FastAPI
    still binds ``vault_id`` from the path parameter ``{vault_id}`` in
    the route pattern via name matching.
    """
    registry: dict[str, SAGEServices] = request.app.state.vault_registry
    if vault_id not in registry:
        service: VaultRegistryService | None = getattr(
            request.app.state, "vault_registry_service", None
        )
        if service is None:
            raise VaultNotFoundError(vault_id, available_vaults=registry)
        await service.resolve(vault_id)
    return vault_id


async def get_graph_store(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> GraphStore:
    return _get_services(request, vault_id).graph_store


async def get_lock_manager(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> DocumentLockManager:
    return _get_services(request, vault_id).lock_manager


async def get_lifecycle_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> LifecycleService:
    return _get_services(request, vault_id).lifecycle_service


async def get_metadata_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> MetadataService:
    return _get_services(request, vault_id).metadata_service


async def get_documents_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> DocumentsService:
    return _get_services(request, vault_id).documents_service


async def get_staging_edges_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> StagingEdgesService:
    return _get_services(request, vault_id).staging_edges_service


async def get_ingestion_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> IngestionService:
    return _get_services(request, vault_id).ingestion_service


async def get_graph_ops_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> GraphOpsService:
    return _get_services(request, vault_id).graph_ops_service


async def get_vault_services(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> SAGEServices:
    """Return the full SAGEServices bundle for a vault.

    Used by multi-service orchestrations (e.g. the batch-ingest pipeline)
    that compose several services -- ingestion, graph store, graph ops,
    config -- in one operation rather than depending on a single
    per-service factory.
    """
    return _get_services(request, vault_id)


async def get_retrieval_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> RetrievalService:
    return _get_services(request, vault_id).retrieval_service


async def get_utilities_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> UtilitiesService:
    return _get_services(request, vault_id).utilities_service


async def get_config(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> VaultConfig:
    return _get_services(request, vault_id).config


async def get_vault_registry_service(request: Request) -> VaultRegistryService:
    return request.app.state.vault_registry_service


async def get_vault_config_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> VaultConfigService:
    return _get_services(request, vault_id).vault_config_service


async def get_maintenance_service(
    request: Request,
    vault_id: VaultIdStr = Depends(get_vault_id),
) -> MaintenanceService:
    services = _get_services(request, vault_id)
    if services.maintenance_service is None:
        raise RuntimeError(
            f"Vault {vault_id!r} was initialized without a registry_service; "
            "maintenance_service is unavailable. The production lifespan path "
            "always supplies one (CAS-ADR-029)."
        )
    return services.maintenance_service


def get_transfer_service() -> TransferStore:
    """Resolve the process-wide transfer store behind the transfer endpoints.

    The store is process-scoped, not vault-scoped -- the vault binding
    travels inside each one-time token -- so this provider takes no
    ``vault_id`` and resolves the singleton directly.
    """
    return get_transfer_store()
