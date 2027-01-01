"""FastAPI application factory for the SAGE Core API.

Supports multi-vault operation: each vault gets its own SAGEServices
instance, stored in a registry keyed by vault_id. The vault listing
endpoint operates across all vaults; all other endpoints resolve the
correct services via the vault_id path parameter.
"""

import logging
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import cache
from pathlib import Path

import psycopg
import yaml
from fastapi import Depends, FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp

from app.backend.auth.router import router as auth_router
from app.backend.router import router as app_backend_router
from sage._tool_naming import MCP_HTTP_MOUNTS
from sage.adapters.interfaces import ContentStore
from sage.api.dependencies import note_request_agent, refuse_undeclared_parameters
from sage.api.errors import register_exception_handlers
from sage.api.routers import (
    documents,
    filename_parser,
    graph_ops,
    ingestion,
    lifecycle,
    maintenance,
    metadata,
    pending_metadata,
    retrieval,
    staging_edges,
    transfer,
    utilities,
    vaults,
)
from sage.auth import AuthMiddleware, IngressKeyGuard, LoopbackOriginGuard, ingress_key_from_env
from sage.build_info import API_VERSION, BUILD_IDENTITY, RELEASE_VERSION
from sage.capabilities import ocr_capability
from sage.config import STORED_CONFIG_CONTEXT, SageCoreConfig, StackAuthConfig, VaultConfig
from sage.mcp_init import (
    close_vault_services_after_failure,
    initialize_services,
    load_stack_config_or_default,
    resolve_stack_auth_validator,
)
from sage.models.edge_registry import EdgeTypeRegistry
from sage.operation_log import OperationLogMiddleware
from sage.services.streamed_run import end_runs
from sage.services.vault_registry import VaultRegistryService
from sage.startup_banner import render_startup_banner

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Root-logger filter: suppress cosmetic notification-validation WARNING
# emitted by mcp.shared.session when a client cancels a long tool call.
# ---------------------------------------------------------------------------


class _CancelledNotificationValidationFilter(logging.Filter):
    """Suppress the cosmetic ``Failed to validate notification`` WARNING
    emitted by ``mcp.shared.session`` when an MCP client cancels a long
    ``CallToolRequest``.

    The emission site (``mcp/shared/session.py:430``) uses
    ``logging.warning(...)`` against the root logger, so the filter attaches
    to the root logger rather than to a named ``mcp.shared.session`` logger.
    Match is narrowed to records that begin with the validation prefix and
    carry both a ``notifications/cancelled`` body and an ``McpError:``
    reason. Unrelated notification-validation warnings pass through.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.WARNING:
            return True
        msg = record.getMessage()
        if not msg.startswith("Failed to validate notification:"):
            return True
        return not ("notifications/cancelled" in msg and "McpError:" in msg)


def _install_cancelled_notification_filter() -> None:
    """Attach the filter to the root logger if not already present."""
    root = logging.getLogger()
    if any(isinstance(f, _CancelledNotificationValidationFilter) for f in root.filters):
        return
    root.addFilter(_CancelledNotificationValidationFilter())


_install_cancelled_notification_filter()


def _ensure_registry_service(app: FastAPI) -> VaultRegistryService:
    """Attach the canonical VaultRegistryService singleton to app.state.

    The singleton is owned by sage.mcp_server (it wraps the same `_vaults`
    dict aliased onto app.state.vault_registry per CAS-ADR-013), so the
    MCP and REST transports operate against the same instance. This
    function exists to populate app.state for legacy test fixtures that
    bypass the lifespan and call ``_initialize_services`` directly.
    """
    from sage.mcp_server import _vaults, get_vault_registry_service

    if not hasattr(app.state, "vault_registry"):
        app.state.vault_registry = _vaults
    if not hasattr(app.state, "vault_registry_service"):
        app.state.vault_registry_service = get_vault_registry_service()
    return app.state.vault_registry_service


async def _initialize_vault(
    app: FastAPI,
    config: VaultConfig,
    generation: int | None = None,
    **overrides,
) -> None:
    """Initialize services for one vault and add to the registry."""
    registry_service = _ensure_registry_service(app)
    services = await initialize_services(
        config,
        from_declaration=generation is not None,
        registry_service=registry_service,
        **overrides,
    )
    if generation is None:
        app.state.vault_registry[config.vault.id] = services
    else:
        from sage.mcp_init import install_vault_in_registry

        await install_vault_in_registry(
            app.state.vault_registry,
            config.vault.id,
            services,
            generation=generation,
        )


async def _initialize_services(app: FastAPI, config: VaultConfig, **overrides) -> None:
    """Initialize a single vault (backward compat for tests).

    Sets up the vault registry and populates it with one vault,
    then sets legacy single-vault attributes on app.state for
    existing test compatibility.

    Keyword arguments are forwarded to initialize_services() to allow
    provider overrides (content_store, embedding_provider, abstraction_provider).
    """
    registry_service = _ensure_registry_service(app)
    services = await initialize_services(config, registry_service=registry_service, **overrides)
    app.state.vault_registry[config.vault.id] = services

    # Legacy single-vault attributes (used by existing tests)
    app.state.config = services.config
    app.state.graph_store = services.graph_store
    app.state.lock_manager = services.lock_manager
    app.state.lifecycle_service = services.lifecycle_service
    app.state.metadata_service = services.metadata_service
    app.state.ingestion_service = services.ingestion_service
    app.state.graph_ops_service = services.graph_ops_service
    app.state.retrieval_service = services.retrieval_service
    app.state.utilities_service = services.utilities_service


# ``MCP_HTTP_MOUNTS`` -- the ``(mount_path, surface)`` pairs the mounter
# below iterates -- lives in ``sage._tool_naming`` beside the surface table
# it indexes, and is re-exported here for the ``uvicorn.access``
# suppression filter in ``sage.__main__``.


#: Sent when a standalone GET arrives on a mount. Named rather than inlined so
#: a test can pin this exact answer: the transport replies 405 to other methods
#: too, so the status alone does not say which route answered.
EVENT_STREAM_DECLINED_MESSAGE = (
    "Method Not Allowed: this endpoint serves JSON-RPC over POST and offers no "
    "standalone event stream"
)


async def _decline_event_stream(request: Request) -> JSONResponse:
    """Answer a standalone GET on a mount with the protocol's own refusal.

    Shaped like the transport's other errors -- a JSON-RPC envelope carrying
    ``-32600`` -- so a client parsing the body finds what it expects rather
    than an HTML error page.
    """
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": "server-error",
            "error": {"code": -32600, "message": EVENT_STREAM_DECLINED_MESSAGE},
        },
        status_code=405,
        headers={"Allow": "POST"},
    )


def _event_stream_decline_route(server: object, path: str) -> Route:
    """Build the GET-only decline route for one mount.

    ``methods=["GET"]`` is load-bearing twice over. It keeps POST -- the method
    every JSON-RPC call travels on -- falling through to the transport route
    registered after this one, and it is the reason this route may sit first at
    the same path at all.

    The statelessness check is the licence for declining. A stateless transport
    is built per request holding no session id and no event store, so a stream
    opened on it can never be written to; a stateful server could serve that
    same stream legitimately. Failing here rather than refusing on is what
    keeps a later change to the transport settings from silently stranding a
    capability the server had regained.
    """
    if not getattr(server, "settings").stateless_http:
        raise RuntimeError(
            f"refusing to decline the event stream on {path}: the server is not "
            "stateless, so it can serve a standalone stream and this route would "
            "withhold a capability it has"
        )
    return Route(path, endpoint=_decline_event_stream, methods=["GET"])


def _mount_partitioned_mcp(app: FastAPI) -> None:
    """Serve the ordinary and maintenance MCP surfaces over Streamable HTTP.

    Realizes the CAS-ADR-034 ordinary/maintenance partition over the
    Streamable HTTP transport: ``/mcp`` carries the ``sage`` (ordinary)
    roster and ``/mcp_maint`` the ``sage_maint`` (maintenance) roster.
    Every mount is built by
    ``build_partitioned_server`` and runs in this one uvicorn process,
    sharing the app-populated ``_vaults`` registry and the single
    stack abstraction provider (CAS-ADR-030) — partitioning the transport
    adds no per-mount vault re-initialization and no second
    abstraction-model load. The full surface is reached by connecting to
    one mount of each surface.

    A standards MCP client POSTs its JSON-RPC directly to the mount URL —
    the byte-exact, slash-less path the edge's protected-resource metadata
    advertises as the OAuth resource. A Starlette ``Mount`` can never match
    that exact path (its regex requires the trailing slash), so mounting a
    sub-application would answer ``307`` via the parent router's
    ``redirect_slashes`` — a redirect MCP clients do not follow on POST.
    Each transport therefore hangs off an exact-path ``Route``: the server's
    ``streamable_http_path`` is set to the full mount path and the routes of
    the SDK-built transport app are appended to the parent router. The
    session manager each route requires is started by the app lifespan (a
    sub-application's own lifespan never runs under FastAPI). The
    partitioned server for each path is recorded on ``app.state.mcp_mounts``
    (mirroring ``app.state.vault_registry``) so the wiring is inspectable.

    Each mount also carries a GET-only route, registered ahead of the
    transport's, that declines the standalone event stream with ``405``. The
    transport would otherwise open one: its GET handler does not consult the
    stateless setting, so it answers ``200`` and holds a stream that -- built
    per request with no session id and no event store -- can never be written
    to. Declining on the method rather than on ``Accept`` gives one answer to
    every client that asks, whether it asks for an event stream or is merely
    probing the path for an authentication challenge.
    """
    from sage.mcp_server import build_partitioned_server

    mounts: dict[str, object] = {}
    for path, surface in MCP_HTTP_MOUNTS:
        server = build_partitioned_server(surface)
        server.settings.streamable_http_path = path
        # Ahead of the transport's own routes, so a GET is answered here and
        # every other method falls through to them.
        app.router.routes.append(_event_stream_decline_route(server, path))
        app.router.routes.extend(server.streamable_http_app().routes)
        mounts[path] = server
    app.state.mcp_mounts = mounts


async def _initialize_bff_auth(app: FastAPI, stack_cfg: object) -> None:
    """Assemble the backend-for-frontend auth context onto ``app.state``.

    Sets ``app.state.bff_auth`` to a ``BffAuthContext`` when the identity-
    provider coordinates are present in the environment, else ``None``. When
    configured, the externalized session store reuses the stack's Postgres
    endpoint (its own schema), reached over the same libpq connection
    composition the storage engine uses. In the cloud profile the pool
    authenticates via a managed-identity Entra token; in the local profile
    the credential is read from the environment.
    """
    from app.backend.auth.config import BffAuthContext, load_bff_auth_settings

    settings = load_bff_auth_settings(dict(os.environ))
    if settings is None:
        app.state.bff_auth = None
        return

    from psycopg.conninfo import make_conninfo

    from app.backend.auth.oidc import MsalOidcService
    from app.backend.auth.session_store import PostgresSessionStore, TokenCacheCipher
    from sage import profiles
    from sage.storage.postgres.pool import PostgresConnectionParams, build_conn_kwargs

    pg = stack_cfg.postgres
    params = PostgresConnectionParams(
        host=pg.host,
        port=pg.port,
        database=pg.database,
        user=pg.user,
        sslmode=pg.sslmode,
    )

    connection_class = None
    conn_environ: dict[str, str] | None = None
    if stack_cfg.profile == profiles.CLOUD_PROFILE:
        from sage.storage.postgres.managed_identity import (
            get_postgres_credential,
            make_token_auth_connection_class,
        )

        connection_class = make_token_auth_connection_class(get_postgres_credential())
        conn_environ = {}

    store = PostgresSessionStore(
        make_conninfo(**build_conn_kwargs(params, conn_environ)),
        cipher=TokenCacheCipher(settings.client_secret),
        idle_seconds=settings.session_idle_seconds,
        connection_class=connection_class,
    )
    await store.open()
    app.state.bff_auth = BffAuthContext(
        settings=settings,
        oidc=MsalOidcService(settings),
        store=store,
    )


async def _teardown_bff_auth(app: FastAPI) -> None:
    """Symmetric teardown for ``_initialize_bff_auth`` at lifespan shutdown.

    Closes the externalized session store (if one was built) and then releases the
    process-wide managed-identity credential. The credential close is
    unconditional -- it no-ops when none was built (the local profile) -- and is
    done last so no in-flight Postgres connection still needs it. Keeping this in
    the profile-aware application core, alongside the build, is also what lets the
    standalone backend reach it without importing the cloud managed-identity module
    directly (that import is fenced off from server-entry modules).
    """
    bff_auth = getattr(app.state, "bff_auth", None)
    if bff_auth is not None:
        await bff_auth.store.close()
    app.state.bff_auth = None
    from sage.storage.postgres.managed_identity import close_postgres_credential

    await close_postgres_credential()


# Name of the security scheme the served schema document declares. Matches the
# scheme name in docs/fs/sage/sage_core_api.openapi.yaml so a client generated
# from either document refers to the credential the same way.
_BEARER_SCHEME_NAME = "entraBearer"

# The committed API specifications (CAS-ADR-008), which are the authored source
# for operation prose. Resolved relative to the package so the layout holds both
# in a source checkout and in the container image, where the repository root is
# the install prefix. This application serves both surfaces from one process, so
# the document it publishes spans both specs.
_DOCS_FS_ROOT = Path(__file__).resolve().parents[1] / "docs" / "fs"
_SAGE_CORE_SPEC_PATH = _DOCS_FS_ROOT / "sage" / "sage_core_api.openapi.yaml"
_CAS_APP_SPEC_PATH = _DOCS_FS_ROOT / "cas_app_api.openapi.yaml"

# The specifications are large enough that the pure-Python loader takes most of
# a second over them. The C loader, present wherever PyYAML was built against
# libyaml, builds the same objects in a fraction of that.
try:
    from yaml import CSafeLoader as _SpecLoader
except ImportError:  # pragma: no cover - PyYAML built without libyaml
    from yaml import SafeLoader as _SpecLoader

# Operation fields the overlay is allowed to write. Everything else in the
# published document -- parameters, request bodies, responses, component
# schemas -- stays as the generator produced it, so the document keeps
# describing the routes this deployment is actually running. Response
# descriptions in particular are excluded deliberately: the conformance suite
# compares the published document's error envelopes against the specification,
# and overwriting them here would leave that comparison checking the
# specification against itself.
_OVERLAID_OPERATION_FIELDS = ("summary", "description", "operationId", "tags")

_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete"})


@cache
def _load_published_prose() -> dict:
    """Read the authored prose the published schema document carries.

    Returns the per-operation prose keyed by ``(path, method)``, the
    document-level description, and the tag declarations.

    A generated document describes the shape of every operation but can say
    only what the handler's own name and docstring say. The prose that
    explains the surface is authored in the specifications, so a caller
    reading the published document -- which is served without a token, and is
    therefore all an outside developer has -- would otherwise never see it.

    Deliberately unguarded: a missing or malformed specification raises rather
    than falling back to the generated text. The fallback document would look
    complete, carrying every path with every explanation silently absent.
    """
    core_spec = yaml.load(_SAGE_CORE_SPEC_PATH.read_text(), Loader=_SpecLoader) or {}
    app_spec = yaml.load(_CAS_APP_SPEC_PATH.read_text(), Loader=_SpecLoader) or {}

    operations: dict[tuple[str, str], dict] = {}
    tags: dict[str, str] = {}

    for spec in (core_spec, app_spec):
        for path, path_item in (spec.get("paths") or {}).items():
            for method, operation in (path_item or {}).items():
                if method.lower() not in _HTTP_METHODS:
                    continue
                prose = {
                    field: operation[field]
                    for field in _OVERLAID_OPERATION_FIELDS
                    if operation.get(field) is not None
                }
                if prose:
                    operations[(path, method.lower())] = prose
        for tag in spec.get("tags") or []:
            tags[tag["name"]] = tag.get("description", "")

    # The document-level description covers the whole published surface and is
    # authored in the Core API specification; the application-backend
    # specification keeps its own for the document it describes on its own.
    info_description = (core_spec.get("info") or {}).get("description", "")

    return {
        "operations": operations,
        "info_description": info_description,
        "tags": [{"name": name, "description": text} for name, text in tags.items()],
    }


@cache
def _load_operations_declaring_a_body() -> frozenset[tuple[str, str]]:
    """Return the Core API operations whose published contract declares a request body.

    Keyed by ``(path, method)``. An operation can take a body its handler reads
    as a raw stream rather than binding it, and only the specification says so;
    the request-name refusal reads this to leave such a body uninspected.
    Unguarded for the reason ``_load_published_prose`` is.
    """
    core_spec = yaml.load(_SAGE_CORE_SPEC_PATH.read_text(), Loader=_SpecLoader) or {}
    return frozenset(
        (path, method.lower())
        for path, path_item in (core_spec.get("paths") or {}).items()
        for method, operation in (path_item or {}).items()
        if method.lower() in _HTTP_METHODS
        and isinstance(operation, dict)
        and "requestBody" in operation
    )


def _overlay_prose(document: dict, prose: dict) -> dict:
    """Return ``document`` with the authored prose applied.

    Only operations the document already declares are touched. A
    specification may document an operation ahead of the code that serves it;
    injecting one here would tell a caller the deployment answers a path it
    does not route.

    ``document`` is not mutated.
    """
    enriched = dict(document)

    if prose["info_description"]:
        info = dict(enriched.get("info", {}))
        info["description"] = prose["info_description"]
        enriched["info"] = info

    if prose["tags"]:
        enriched["tags"] = prose["tags"]

    paths: dict = {}
    for path, path_item in (enriched.get("paths") or {}).items():
        new_item = dict(path_item or {})
        for method, operation in (path_item or {}).items():
            authored = prose["operations"].get((path, method.lower()))
            if authored and isinstance(operation, dict):
                new_item[method] = {**operation, **authored}
        paths[path] = new_item
    enriched["paths"] = paths

    return enriched


#: The schemas FastAPI generates for its own request-validation response.
_FRAMEWORK_VALIDATION_SCHEMAS: tuple[str, ...] = ("HTTPValidationError", "ValidationError")


def _drop_framework_422(document: dict) -> dict:
    """Return ``document`` without the generator's default 422 responses.

    The generator attaches ``422 -> HTTPValidationError`` to every operation
    that binds a parameter and declares no 422 of its own. The server never
    sends that body: every request-validation failure is translated into the
    error envelope (CAS-ADR-040), and an operation that can answer 422 declares
    it with that envelope. What remains is a response the operation cannot
    give, so it is removed, together with the framework schemas once nothing
    refers to them.

    ``document`` is not mutated.
    """
    stripped = dict(document)
    framework_refs = {f"#/components/schemas/{name}" for name in _FRAMEWORK_VALIDATION_SCHEMAS}

    paths: dict = {}
    for path, path_item in (stripped.get("paths") or {}).items():
        new_item = dict(path_item or {})
        for method, operation in (path_item or {}).items():
            if not isinstance(operation, dict):
                continue
            responses = operation.get("responses") or {}
            schema = (
                (responses.get("422") or {})
                .get("content", {})
                .get("application/json", {})
                .get("schema", {})
            )
            if schema.get("$ref") in framework_refs:
                new_item[method] = {
                    **operation,
                    "responses": {k: v for k, v in responses.items() if k != "422"},
                }
        paths[path] = new_item
    stripped["paths"] = paths

    components = dict(stripped.get("components") or {})
    schemas = dict(components.get("schemas") or {})
    # Outermost first: HTTPValidationError is what refers to ValidationError.
    for name in _FRAMEWORK_VALIDATION_SCHEMAS:
        others = {key: value for key, value in schemas.items() if key != name}
        if name in schemas and f"#/components/schemas/{name}" not in repr((paths, others)):
            schemas = others
    if "schemas" in components:
        components["schemas"] = schemas
        stripped["components"] = components
    return stripped


def _bearer_scheme_description(auth: StackAuthConfig) -> str:
    """Describe the credential this deployment accepts.

    The scope and role are read off the live configuration rather than fixed
    here: a deployment that accepts different ones publishes that fact. The
    tenant, token endpoint, and scope prefix are deliberately absent -- they
    vary per deployment, and pinning them would bind every generated client to
    one tenant, so the description names the discovery documents that resolve
    them instead.
    """
    scopes = ", ".join(f"`{scope}`" for scope in auth.required_scopes) or "(none)"
    roles = ", ".join(f"`{role}`" for role in auth.required_roles) or "(none)"
    return (
        "Access token from the deployment's identity provider, presented as "
        "`Authorization: Bearer <token>`.\n\n"
        f"The token is accepted when it carries one of the delegated scopes {scopes}, "
        f"or one of the application roles {roles}.\n\n"
        "Resolve the tenant, endpoints, and fully-qualified scope string at runtime "
        "from this deployment's unauthenticated discovery documents rather than "
        "hardcoding them:\n\n"
        "- `GET /.well-known/oauth-protected-resource` advertises `resource` and "
        "`scopes_supported`.\n"
        "- `GET /.well-known/oauth-authorization-server` advertises the "
        "`authorization_endpoint`, `token_endpoint`, and `jwks_uri`.\n\n"
        "Declared as a plain bearer credential rather than an `oauth2` flow "
        "precisely because those endpoints are per deployment."
    )


def build_openapi_document(base: dict, auth: StackAuthConfig | None) -> dict:
    """Return ``base`` with authored prose and this deployment's auth posture.

    Two things the schema generator cannot supply are added here, and one
    thing it supplies wrongly is removed: its default 422, which describes a
    body the server never sends (see ``_drop_framework_422``).

    The prose (CAS-ADR-008). The generator names each operation after its
    handler and describes it with the handler's docstring, while the authored
    summaries, descriptions, and operation ids live in the committed
    specifications. Only prose is taken from them; the paths, parameters, and
    schemas remain the generator's, so the document still describes the routes
    this deployment is running.

    The auth posture (CAS-ADR-042). Bearer validation runs in an ASGI
    middleware ahead of the router, so it is invisible to the schema generator:
    the generated document describes every operation as unauthenticated. Since
    the document is published without a token so each deployment describes
    itself, that silence would leave a caller no way to learn how to
    authenticate. A deployment that authenticates no one gets no declaration --
    the document then describes an open surface because the surface is open.

    ``base`` is not mutated; the caller keeps a clean generated document.
    """
    document = _overlay_prose(_drop_framework_422(base), _load_published_prose())

    if auth is None or not auth.enabled:
        return document

    components = dict(document.get("components", {}))
    schemes = dict(components.get("securitySchemes", {}))
    schemes[_BEARER_SCHEME_NAME] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
        "description": _bearer_scheme_description(auth),
    }
    components["securitySchemes"] = schemes
    document["components"] = components
    document["security"] = [{_BEARER_SCHEME_NAME: []}]
    return document


def admission_guarded(app: FastAPI) -> ASGIApp:
    """Return the application the server process serves for ``app``.

    Where the deployment authenticates no one, the application is wrapped in
    :class:`~sage.auth.LoopbackOriginGuard`, so only loopback-addressed, same-site
    requests reach any surface -- REST and every MCP mount alike. Where callers
    authenticate, ``app`` is served as is: the bearer token is the admission
    control, and a proxied deployment arrives under a public host name.
    """
    if app.state.auth_enabled:
        return app
    return LoopbackOriginGuard(app)


def create_app(
    vault_root: Path | None = None,
    config: VaultConfig | None = None,
    configs: list[VaultConfig] | None = None,
    *,
    content_store_factory: Callable[[Path], ContentStore] | None = None,
    stack_config: SageCoreConfig | None = None,
) -> FastAPI:
    """Create and configure the SAGE Core API application.

    Args:
        vault_root: Root for the local source and brain trees. The lifespan
            loads each vault with a stored PostgreSQL configuration and logs
            those it cannot load.
        config: Pre-loaded single VaultConfig (used in testing).
        configs: Pre-loaded VaultConfig list (used in testing).
        content_store_factory: Test-only hook. When provided, the lifespan
            invokes the callable with each vault's ``brain_root`` to build
            that vault's ``ContentStore`` instead of constructing the default
            Postgres content store. Forwarded to ``initialize_services``
            via ``_initialize_vault`` and persisted on ``SAGEServices`` so
            ``reload_vault`` reuses the same stub on disk-driven
            reload. Sibling embedding and abstraction stubs are gated by
            ``SAGE_TEST_STUB_PROVIDERS=1``; no factory parameters are
            exposed for those.

    Exactly one of ``vault_root``, ``config``, or ``configs`` should be
    provided. None is also valid: the registry stays empty (BE-002).

    ``stack_config`` overrides the stack-wide configuration the process
    would otherwise load from ``sage/config.yaml`` (or ``$SAGE_CONFIG_PATH``).
    It selects the deployment profile's bindings, including the auth
    validator the request middleware enforces; tests pass it to exercise the
    enabled-auth path without a config file on disk.

    The durable store provisions its schema externally, so there is no
    startup-time migration concern.
    """

    # Resolve the stack config once. The auth middleware (added at
    # construction, below) and the lifespan's profile-binding resolution both
    # read it, so load it here and let the lifespan reuse it rather than read
    # it a second time.
    stack_cfg = stack_config if stack_config is not None else load_stack_config_or_default()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Use the MCP server's _vaults dict as the canonical registry so
        # both the REST API and MCP HTTP transport share the same services.
        from sage.mcp_init import (
            resolve_stack_abstraction_provider,
            resolve_stack_storage_provisioner,
            set_stack_config,
            set_vault_root,
        )
        from sage.mcp_server import _vaults

        app.state.vault_registry = _vaults
        # Construct the registry service against the aliased dict so per-vault
        # VaultConfigService instances pick up the same singleton.
        registry_service = _ensure_registry_service(app)
        registry_service.forget_startup()

        # Start each MCP mount's Streamable HTTP session manager. The
        # transport routes were appended at construction time, but their
        # task groups only exist inside session_manager.run() — and FastAPI
        # never runs a sub-application's lifespan, so the parent lifespan
        # owns them. Teardown order matters: the stack is closed in the
        # finally block BEFORE vault storage closes, so an in-flight MCP
        # task is cancelled while the services it holds are still alive.
        mcp_session_stack = AsyncExitStack()
        for server in getattr(app.state, "mcp_mounts", {}).values():
            await mcp_session_stack.enter_async_context(server.session_manager.run())
        try:
            # CAS-ADR-042: publish the stack-wide config resolved at construction
            # and resolve the active deployment profile's abstraction binding once;
            # thread it through every per-vault initialize_services call. For the
            # local profile the binding is the stack-wide provider built per
            # CAS-ADR-030.
            set_stack_config(stack_cfg)
            # CAS-ADR-043: publish the resolved vault root so the config write
            # paths (create_vault / update_config) resolve the same filesystem
            # binding discovery uses, rather than the default root. None in the
            # injected-config branches (config=/configs=) is a no-op: the write
            # paths then fall through to the profile seam, unchanged.
            set_vault_root(vault_root)
            stack_provider = resolve_stack_abstraction_provider(stack_cfg)

            init_overrides: dict = {"abstraction_provider": stack_provider}
            if content_store_factory is not None:
                init_overrides["content_store_factory"] = content_store_factory

            # Backend-for-frontend auth, profile-gated on configuration presence: the
            # interactive sign-in, the delegated downstream-token acquisition, and the
            # externalized session store activate only when the identity-provider
            # coordinates are supplied through the environment. When absent, the
            # backend runs without auth and the on-box profile is unaffected.
            await _initialize_bff_auth(app, stack_cfg)

            # Vaults that fail to load are logged-and-dropped below; collect them
            # here too so the end-of-startup banner can report the skipped set.
            skipped_vaults: list[tuple[str, str]] = []

            if vault_root is not None:
                provisioner = resolve_stack_storage_provisioner(stack_cfg)
                try:
                    schemas = await provisioner.list_vault_schemas()
                except (OSError, psycopg.OperationalError) as exc:
                    logger.error("Could not list vault schemas: %s", exc)
                    schemas = {}
                    registry_service.record_unread_inventory()
                unloadable = (
                    "no stored configuration, or missing required tables or edge keys; "
                    "the vault is not served "
                    "(remove the schema with delete_vault or restore it from a backup)"
                )
                for vault_id, candidate in schemas.items():
                    if candidate is None:
                        continue
                    if not candidate:
                        logger.error("Skipping vault %s: %s", vault_id, unloadable)
                        skipped_vaults.append((vault_id, unloadable))
                        await registry_service.record_skipped(vault_id)
                        continue
                    try:
                        row = await provisioner.read_vault_config(
                            vault_id, include_definitions=True
                        )
                        if row is None:
                            # Without documents either, a create that never finished.
                            if await provisioner.holds_vault(vault_id):
                                logger.error("Skipping vault %s: %s", vault_id, unloadable)
                                skipped_vaults.append((vault_id, unloadable))
                                await registry_service.record_skipped(vault_id)
                            continue
                        document, generation, definitions = row
                        await _initialize_vault(
                            app,
                            VaultConfig.model_validate(document, context=STORED_CONFIG_CONTEXT),
                            generation=generation,
                            edge_type_registry=EdgeTypeRegistry.from_definitions(definitions),
                            **init_overrides,
                        )
                    except Exception as exc:
                        logger.error("Skipping vault %s: failed to load (%s)", vault_id, exc)
                        skipped_vaults.append((vault_id, f"{type(exc).__name__}: {exc}"))
                        await registry_service.record_skipped(vault_id, exc)
            elif configs is not None:
                for vc in configs:
                    await _initialize_vault(app, vc, **init_overrides)
            elif config is not None:
                await _initialize_vault(app, config, **init_overrides)
            else:
                # No configs = empty vault registry (valid per BE-002)
                pass

            # Re-derive abstraction work left pending by a prior crash or a stopped
            # worker, across every registered vault. The in-memory queue is not
            # itself durable; pipeline_status in the graph store is the durable
            # record the worker reconstructs from. Best-effort per vault.
            for vault_id, services in list(app.state.vault_registry.items()):
                try:
                    recovered = await services.ingestion_service.recover_incomplete_documents()
                    if recovered:
                        logger.info(
                            "Recovered %d incomplete document(s) for vault %s", recovered, vault_id
                        )
                except Exception:
                    logger.exception("Abstraction recovery failed for vault %s", vault_id)

            logger.info(
                "%s",
                render_startup_banner(
                    build_identity=BUILD_IDENTITY,
                    version=RELEASE_VERSION,
                    python_version=sys.version.split()[0],
                    pid=os.getpid(),
                    vault_root=vault_root,
                    loaded_vault_ids=sorted(app.state.vault_registry),
                    skipped_vaults=skipped_vaults,
                    mcp_mounts=sorted(getattr(app.state, "mcp_mounts", {})),
                ),
            )

            yield

        finally:
            # Unwind the MCP session managers FIRST: an in-flight MCP task is
            # cancelled while the vault services it holds are still open.
            await mcp_session_stack.aclose()
            # Shutdown neither refuses nor separately awaits migrate_vault. One
            # started over MCP was cancelled just above; one started over REST
            # runs in its request, which the server's graceful shutdown lets
            # finish before this teardown runs (a forced exit skips it). Either
            # way none is running here, and migrate_vault is idempotent, so a
            # re-call after restart finishes what a cancelled run left.
            for services in app.state.vault_registry.values():
                await end_runs(services.streamed_runs)
                await close_vault_services_after_failure(services)
            app.state.vault_registry.clear()
            registry_service.forget_startup()
            # Close the BFF session store and release the process-wide async Entra
            # credential LAST: every Postgres consumer above (per-vault storage
            # pools and the BFF session store) is now drained, so no in-flight
            # connection needs the credential when it is closed. A no-op on the
            # local profile, which never builds the aio credential.
            await _teardown_bff_auth(app)
            set_stack_config(None)
            set_vault_root(None)

    app = FastAPI(
        title="SAGE Core API",
        version=API_VERSION,
        description="Salience-Aware Graph Engine - Core API",
        lifespan=lifespan,
    )
    app.state.auth_enabled = bool(stack_cfg.auth and stack_cfg.auth.enabled)

    # Read the authored prose now rather than on the first request for the
    # schema document. A deployment missing the specifications is broken in a
    # way that should stop it starting, not surface later as a document served
    # with every explanation missing.
    prose = _load_published_prose()
    app.state.published_operation_ids = {
        operation: authored["operationId"]
        for operation, authored in prose["operations"].items()
        if "operationId" in authored
    }

    # Enrich the schema document this app serves with the authored prose and
    # the deployment's auth posture. The document is reachable without a token
    # (see the exemption below), so it is the one place a caller can learn what
    # the surface does and how to authenticate before it holds a credential;
    # the middleware that enforces auth runs ahead of the router and is
    # invisible to the generator (CAS-ADR-008, CAS-ADR-042).
    generate_openapi = app.openapi

    def _openapi() -> dict:
        # Delegate generation, then add the declaration to whatever came back.
        # Re-implementing the generator call here would silently drop every
        # top-level field this app does not set today (servers, webhooks, tag
        # metadata, license); since this document is what external callers
        # consume, a field added later must reach them without a second edit.
        if app.openapi_schema is None:
            app.openapi_schema = build_openapi_document(generate_openapi(), stack_cfg.auth)
        return app.openapi_schema

    app.openapi = _openapi

    register_exception_handlers(app)

    # Cross-vault endpoints (no vault_id prefix). The transfer routes are
    # process-scoped byte legs: the vault binding travels inside the token.
    # Every Core API operation refuses a request name it does not declare. The
    # application backend's router below is a separate contract and carries its
    # own refusal, since the standalone backend-for-frontend includes it too.
    app.state.operations_declaring_a_body = _load_operations_declaring_a_body()
    # The agent a request names is noted first, so a refused call is recorded under it.
    core_api = [Depends(note_request_agent), Depends(refuse_undeclared_parameters)]
    app.include_router(vaults.router, dependencies=core_api)
    app.include_router(transfer.router, dependencies=core_api)

    # Vault-scoped endpoints
    for vault_scoped in (
        ingestion,
        documents,
        lifecycle,
        metadata,
        graph_ops,
        retrieval,
        utilities,
        staging_edges,
        pending_metadata,
        filename_parser,
        maintenance,
    ):
        app.include_router(
            vault_scoped.router, prefix="/sage_vaults/{vault_id}", dependencies=core_api
        )

    # Application backend endpoints (BE-017 through BE-035)
    app.include_router(app_backend_router, dependencies=[Depends(note_request_agent)])

    # Backend-for-frontend interactive sign-in. The routes are always
    # registered; their behavior is gated at request time on whether auth is
    # configured (app.state.bff_auth), so the on-box profile exposes the routes
    # but answers auth_not_configured.
    app.include_router(auth_router)

    # Operational liveness probe for container health checks. A direct app
    # route (not a service-backed router) returning a constant, store-free
    # envelope, so it answers 'process up' independent of vault/store
    # readiness and answers before vaults finish loading. Kept out of the
    # documented OpenAPI surface via include_in_schema=False; the conformance
    # gate's _INFRA_PATHS allowlist covers the route.
    #
    # The envelope also advertises the OCR toolchain's runtime availability so
    # an out-of-container probe (the cloud preflight, over public HTTPS) can
    # catch an image built without it. The capability is probed once here, at
    # app construction, and captured in the closure, so the probe stays store-
    # free and O(1) per request (no re-probe, no import cost on the hot path).
    ocr_caps = ocr_capability()

    async def _health() -> dict[str, object]:
        return {"status": "ok", "version": RELEASE_VERSION, "ocr": ocr_caps}

    app.add_api_route("/health", _health, methods=["GET"], include_in_schema=False)

    # Serve the partitioned MCP surfaces (Streamable HTTP transport) for
    # external clients. Per CAS-ADR-034: /mcp = ordinary, /mcp_maint =
    # maintenance (also at its pre-rename alias path). Full surface =
    # connect to one mount of each surface.
    _mount_partitioned_mcp(app)

    # Registered before the authentication middleware so it runs inside it, with
    # the caller's identity bound and rejected tokens already turned away.
    app.add_middleware(OperationLogMiddleware)

    # CAS-ADR-042: enforce the deployment profile's bearer-token validator
    # across every HTTP surface. A pass-through validator under the on-box
    # default (no auth); an Entra JWT validator under a profile that
    # authenticates callers. One pure-ASGI middleware on the parent app guards
    # the REST routes and the mounted MCP sub-apps identically, so
    # authorization is uniform regardless of surface.
    #
    # Two surfaces are exempt because gating them is self-defeating: the
    # liveness probe, so an orchestrator can poll it without a token, and the
    # schema document, so a caller can discover how to authenticate before it
    # holds a credential -- gating the document that names the token endpoint
    # behind that same token leaves an external caller no entry point. The
    # exemption is the machine-readable document alone; /docs and /redoc render
    # it for a human and stay gated. The edge mirrors this set as dedicated
    # APIM operations whose policies omit <base />.
    app.add_middleware(
        AuthMiddleware,
        validator=resolve_stack_auth_validator(stack_cfg),
        exempt_paths=frozenset({"/health", "/upload", "/openapi.json"}),
        exempt_prefixes=frozenset({"/download/"}),
        client_names=stack_cfg.auth.client_names if stack_cfg.auth is not None else None,
    )

    # CAS-ADR-042: where the environment supplies an ingress key, the gateway
    # in front of the deployment is the only way in. Registered after the
    # authentication middleware, so it runs first: a request that did not come
    # through the gateway is refused before any token is examined.
    ingress_key = ingress_key_from_env()
    if ingress_key is not None:
        app.add_middleware(IngressKeyGuard, key=ingress_key)

    return app
