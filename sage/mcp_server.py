"""SAGE MCP server -- thin adapter translating MCP tool calls to Core API.

Supports multiple vaults loaded at startup. Each tool takes vault_id as
its first parameter to select the target vault.

Tools are defined in:
  - sage.sage_api_tools: SAGE protocol and API query tools
  - sage.app_tools: Application backend tools (scan, batch ingest)

The surface is served over the MCP Streamable HTTP transport by the SAGE
FastAPI app (``sage/app.py``), which builds one partitioned server per
mount via ``build_partitioned_server``.
"""

import json as _json
import os
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

# Quiet huggingface library noise before any sage import pulls in
# transformers/tokenizers. Env vars are read at library import
# time; setdefault preserves a debugger's explicit override.
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "warning")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# httpx and sentence_transformers do not read env vars; raise their
# loggers to WARNING explicitly so model-load HTTP fetches don't flood
# the console. SAGE's own "Loading embedding model" line in
# embedding_nomic.py covers the user-relevant signal.
import logging as _logging  # noqa: E402

for _hf_logger in ("httpx", "sentence_transformers"):
    _logging.getLogger(_hf_logger).setLevel(_logging.WARNING)

# ruff: noqa: E402 -- imports below follow the deliberate pre-import side effects above
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock, TextContent, Tool
from pydantic import BaseModel, ValidationError

# Side-effect import: monkey-patches ArgModelBase.model_config to add
# extra="forbid", so every FastMCP per-tool argument model rejects
# unknown JSON-RPC kwargs at the framework boundary. Must precede any
# tool registration (register_sage_tools, register_app_tools, the
# @mcp.tool()-decorated entries below) because Tool.from_function()
# snapshots the Pydantic config at subclass construction. Substrate
# decision: CAS-ADR-037.
import sage._fastmcp_strict_args  # noqa: F401 -- substrate side-effect import
import sage.app  # noqa: F401 -- import side-effect: installs root-logger filter
from sage._mcp_schema import publish_input_schemas
from sage._tool_naming import SERVER_ASSIGNMENT, SURFACE_MOUNT_PATHS, TOOL_ALIASES
from sage.api.errors import (
    SAGEError,
    UnknownParameterError,
    statement_timeout_error,
    unknown_parameter_names,
    validation_error_envelope,
)
from sage.app_tools import register_app_tools
from sage.build_info import SERVER_INSTRUCTIONS, VERSION_WITH_BUILD
from sage.mcp_init import (
    SAGEServices,
    initialize_services,
)
from sage.models.wire import to_wire
from sage.operation_log import UNKNOWN_TOOL, record_operation
from sage.request_identity import note_agent_argument, recorded_call
from sage.sage_api_tools import register_sage_tools
from sage.services.vault_registry import VaultRegistryService

# ---------------------------------------------------------------------------
# Vault registry
# ---------------------------------------------------------------------------

_vaults: dict[str, SAGEServices] = {}

# Cross-vault registry service singleton. Constructed once at module import
# against the `_vaults` dict so both the MCP transport (here) and the FastAPI
# transport (sage/app.py reaches into us via get_vault_registry_service())
# share the same instance, which wraps the same registry dict. See CAS-ADR-013
# for the registry-dict aliasing rationale.
_vault_registry_service: VaultRegistryService = VaultRegistryService(
    registry=_vaults,
    initialize_services=initialize_services,
)


def get_vault_registry_service() -> VaultRegistryService:
    """Return the module-level VaultRegistryService singleton."""
    return _vault_registry_service


async def _get_vault(vault_id: str) -> SAGEServices:
    """Look up services for a vault.

    Raises the refusal the REST surface raises for the same request
    (CAS-ADR-052); every tool routes it through ``_error_response``.
    """
    return await _vault_registry_service.resolve(vault_id)


def _serialize(obj: object) -> dict:
    """Convert a Pydantic model or dict to a plain dict for MCP response.

    Returns a dict so FastMCP serializes it once for the wire, avoiding
    double JSON encoding.

    Which keys survive is the published contract's call, applied per field by
    `sage.models.wire`: a required field keeps its key even when its value is
    null, an optional one does not. A dict arriving here was assembled by its
    caller and is passed through unexamined, so a caller that builds a
    response body by hand owes it the same rule.
    """
    if isinstance(obj, BaseModel):
        return to_wire(obj)
    if isinstance(obj, dict):
        return obj
    return {"value": str(obj)}


def _error_response(exc: SAGEError | ValueError) -> dict:
    """Format a SAGE error, including a vault-routing refusal, or a ValueError for MCP."""
    if isinstance(exc, SAGEError):
        payload: dict = {"error": exc.code, "message": exc.message}
        if exc.detail is not None:
            payload["detail"] = exc.detail
    elif isinstance(exc, ValidationError):
        # Every validation failure carries a structured envelope: the most
        # specific code that applies -- a malformed typed-alias boundary
        # value, an unknown filter key, an out-of-vocabulary enum -- or the
        # general invalid_parameter for a bound or coercion failure with no
        # more specific code. What a caller must never receive is the
        # rendered form of the error, which names the model class and links
        # to the validator's documentation site.
        sage_err = validation_error_envelope(exc)
        payload = {"error": sage_err.code, "message": sage_err.message}
        if sage_err.detail is not None:
            payload["detail"] = sage_err.detail
    else:
        payload = _internal_error_payload(exc)
    return payload


def _internal_error_payload(exc: BaseException, tool_name: str | None = None) -> dict:
    """The generic ``internal_error`` envelope for an exception SAGE did not raise.

    An unexpected exception's text describes the server's internals, so it is
    logged here with a traceback under a fresh reference and the caller
    receives only that reference, which an operator can find in the log. A
    database statement the statement timeout cancelled is answered with the
    typed ``statement_timeout`` envelope instead.
    """
    timeout = statement_timeout_error(exc)
    if timeout is not None:
        _logging.getLogger(__name__).warning(
            "mcp tool %s: database statement cancelled by the statement timeout",
            tool_name or "(unknown)",
        )
        return {"error": timeout.code, "message": timeout.message}
    reference = uuid.uuid4().hex
    if tool_name is None:
        _logging.getLogger(__name__).error(
            "mcp internal error (reference %s)", reference, exc_info=exc
        )
    else:
        _logging.getLogger(__name__).error(
            "mcp tool failed: %s (reference %s)", tool_name, reference, exc_info=exc
        )
    return {"error": "internal_error", "message": f"Internal error (reference {reference})."}


def _wire_payload(payload: dict) -> list[TextContent]:
    """Wrap an envelope in the ``[TextContent(json)]`` shape FastMCP returns."""
    return [TextContent(type="text", text=_json.dumps(payload))]


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(server: FastMCP) -> AsyncIterator[None]:
    # The FastAPI lifespan (sage/app.py) owns the vault lifecycle: it
    # discovers vaults, populates the shared `_vaults` registry, and tears
    # it down. The MCP server's own lifespan must therefore be a no-op —
    # any init or teardown here would fight the parent app's.
    yield


def _envelope_error_kind(result: Any) -> str | None:
    """Return the SAGE error-envelope kind from a FastMCP call_tool result, or None.

    SAGE tools return error envelopes as `{"error": "<code>", "message": "..."}`
    dicts (see `_error_response`). At the `_LoggingFastMCP.call_tool` layer the
    dict has already passed through FastMCP's `_convert_to_content`, which
    JSON-serializes it and wraps the result in
    `[TextContent(type="text", text=<json>)]`. The production return shape is
    therefore a single-element list of `TextContent`, not the raw dict — see
    `mcp.server.fastmcp.utilities.func_metadata._convert_to_content`.

    Three shapes are checked:
    - `Sequence[ContentBlock]` (production): JSON-parse each text block and
      look for the `"error"` key.
    - `dict` (defensive): direct `"error"` key — covers a future FastMCP that
      stops wrapping, and matches the unit test that mocks `super().call_tool`
      to return a raw dict.
    - `CallToolResult.isError` (defensive, per MCP spec): when a tool returns
      a `CallToolResult` directly, FastMCP passes it through unwrapped.
    """
    if getattr(result, "isError", False):
        return "is_error"
    if isinstance(result, dict) and "error" in result:
        return str(result["error"])
    if isinstance(result, Sequence) and not isinstance(result, str | bytes):
        for block in result:
            if getattr(block, "type", None) != "text":
                continue
            text = getattr(block, "text", None)
            if not isinstance(text, str):
                continue
            try:
                payload = _json.loads(text)
            except _json.JSONDecodeError, ValueError:
                continue
            if isinstance(payload, dict) and "error" in payload:
                return str(payload["error"])
    return None


def _argument_validation_envelope(
    tool_name: str,
    exc: ToolError,
    tool_manager: Any,
) -> list[TextContent] | None:
    """Translate an argument-validation ToolError into the SAGE error envelope.

    FastMCP validates incoming arguments against a model generated from
    the tool signature, before the tool body runs. A failure there wraps
    in ``ToolError`` at ``Tool.run``
    (``mcp/server/fastmcp/tools/base.py``), with the original Pydantic
    ``ValidationError`` surviving as ``ToolError.__cause__``. Because the
    body never executes, its own error handling cannot see the failure;
    this boundary is the only place the substrate can normalize it
    (CAS-ADR-037).

    Two envelopes come out of here. An ``extra_forbidden`` error — the
    signal that ``ArgModelBase``'s ``extra="forbid"`` rejected a
    caller-supplied kwarg — yields ``unknown_parameter``, whose detail
    enumerates the rejected names alongside the full set of valid ones so
    the caller can correct the invocation in one round-trip. Any other
    argument-validation failure yields whatever envelope
    ``validation_error_envelope`` selects, typically
    ``invalid_parameter``.

    ``extra_forbidden`` is checked first and wins outright: when a call
    carries both an unknown kwarg and a malformed known one, naming the
    valid parameter set is the more useful of the two answers, and which
    failure Pydantic happens to report first is not a basis for choosing.

    Returns ``None`` when the cause is not a ``ValidationError`` at all —
    a genuine tool-body failure — so the caller propagates that ToolError
    unchanged. The envelope is wrapped as ``[TextContent(text=<json>)]``
    to match the production wire shape ``_envelope_error_kind`` already
    understands, so the existing WARNING-log path covers these error
    kinds without duplication.
    """
    cause = exc.__cause__
    if not isinstance(cause, ValidationError):
        return None

    rejected = unknown_parameter_names(cause)

    if rejected:
        tool = tool_manager.get_tool(tool_name)
        if tool is not None:
            valid_params = sorted(tool.parameters.get("properties", {}).keys())
        else:  # pragma: no cover -- defensive; ToolError implies the tool exists
            valid_params = []
        sage_err: SAGEError = UnknownParameterError(tool_name, rejected, valid_params)
    else:
        sage_err = validation_error_envelope(cause)

    envelope = _error_response(sage_err)
    return [TextContent(type="text", text=_json.dumps(envelope))]


# The MCP SDK's FastMCP auto-enables DNS-rebinding Host validation whenever the
# bind host is a loopback value (its default); the resulting allow-list
# (127.0.0.1 / localhost / ::1 only) rejects every non-loopback Host with HTTP
# 421 on the handshake -- i.e. every request that reaches an HTTP-mounted
# surface through a proxy. SAGE's public edge authenticates at the JWT/identity
# layer (CAS-ADR-034), so the SDK check is disabled rather than left to 421
# legitimate proxied traffic. Where the process authenticates no one, the
# served application is wrapped in sage.auth.LoopbackOriginGuard instead, which
# applies the same loopback-host rule (and refuses cross-site requests) in
# front of every surface, REST included, rather than the MCP mounts alone.
_MCP_TRANSPORT_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)


class _LoggingFastMCP(FastMCP):
    """FastMCP subclass that distinguishes tool outcomes in the console log.

    The underlying uvicorn access log shows every tool call as
    `POST /mcp` — uninformative because the tool name lives in the
    JSON-RPC body, not the URL. Overriding the single
    dispatch point (`FastMCP.call_tool`, wired in `_setup_handlers`)
    surfaces the tool name in the console without touching individual
    `@mcp.tool()` registrations. Three outcomes get three log shapes:

    - success → one INFO line (`mcp tool: <name>`).
    - envelope-error → INFO plus one WARNING line
      (`mcp tool error: <name> (<error_kind>)`); the result is returned to the
      caller unchanged. The envelope is detected via `_envelope_error_kind`,
      which handles the production `[TextContent(text=<json>)]` shape that
      FastMCP wraps SAGE dict returns into. []
    - unexpected exception (raised directly, or wrapped by FastMCP in a
      ``ToolError`` whose cause is neither a ``ValidationError`` nor a
      ``SAGEError``) → INFO plus one ERROR line
      (`mcp tool failed: <name> (reference <id>)`) with traceback; the caller
      receives a generic `internal_error` envelope carrying only the reference,
      which then takes the envelope-error path and adds its WARNING line.

    The ``ToolError`` branch additionally checks whether the cause is an
    ``extra_forbidden`` Pydantic ``ValidationError`` — the signal that
    ``ArgModelBase``'s ``extra="forbid"`` rejected a caller-supplied
    kwarg. When it is, the translation returns the SAGE
    ``unknown_parameter`` envelope (wrapped to match the production
    ``[TextContent(text=<json>)]`` wire shape) and falls through to the
    existing ``_envelope_error_kind`` warning path; the ToolError is
    NOT re-raised. Substrate decision: CAS-ADR-037.

    Pre-dispatch alias resolution (standing, no scheduled removal):
    before dispatch, the requested ``name`` is checked against
    ``TOOL_ALIASES`` (every retired spelling of a maintenance tool per
    CAS-ADR-034). A retired name is rewritten to its canonical target in
    one lookup and a per-call WARNING names both, so callers can migrate
    at their own pace. Canonical names and every name outside the table
    dispatch verbatim.

    Cross-surface refusal (CAS-ADR-034): the partition is evaluated after
    alias resolution, so a name -- retired or canonical -- whose tool
    registers on the other surface is refused on this one exactly as an
    unknown tool would be, but with a message that says which surface and
    mount path serve it. The refusal is raised before dispatch on the
    partitioned servers only (those named for a surface); the full
    unpartitioned server registers everything and never refuses.

    Which name each record carries: the refusal names the spelling the
    caller sent, because nothing ran and the caller must recognize its
    own call. Everything after dispatch -- the per-call INFO line, an
    argument-validation envelope's ``tool`` field, a failure log -- names
    the canonical tool, because that is the tool that ran and the name a
    migrating caller should adopt. The INFO line is written only once a
    call has passed the refusal, so the access trail records dispatches
    that happened.

    Call record: every call, refused and cancelled ones included, ends in one
    record of who made it (``sage.operation_log``). It names the canonical
    tool, and a name no surface registers is not repeated in it.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Disable the SDK's loopback-host DNS-rebinding allow-list on every SAGE
        # MCP server (see _MCP_TRANSPORT_SECURITY) unless a caller pins its own
        # transport security. Covers both HTTP-mounted partitions and the
        # standalone full-surface mount.
        kwargs.setdefault("transport_security", _MCP_TRANSPORT_SECURITY)
        super().__init__(*args, **kwargs)

    async def list_tools(self) -> list[Tool]:
        from sage.models.error_contract import META_KEY, tool_error_schema

        tools = await super().list_tools()
        for tool in tools:
            tool.meta = {
                **(tool.meta or {}),
                META_KEY: tool_error_schema(tool.description or "", tool.name),
            }
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        canonical = TOOL_ALIASES.get(name, name)
        operation = canonical if canonical in SERVER_ASSIGNMENT else UNKNOWN_TOOL
        ok = False
        with recorded_call() as call:
            note_agent_argument(arguments)
            try:
                result, error_kind = await self._dispatch_tool(name, arguments)
                ok = error_kind is None
                return result
            finally:
                record_operation(call, operation, "mcp", ok=ok)

    async def _dispatch_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> tuple[Sequence[ContentBlock] | dict[str, Any], str | None]:
        """Run one tool call; return its result and the error kind it carries, if any."""
        logger = _logging.getLogger(__name__)
        # Pre-dispatch alias resolution for the maintenance tools' retired
        # names (CAS-ADR-034): a retained ``maint_*`` spelling
        # rewrites to its canonical target so existing callers keep
        # working. No removal is scheduled; the log line steers callers to
        # the canonical name without promising one.
        requested = name
        if name in TOOL_ALIASES:
            name = TOOL_ALIASES[name]
            logger.warning(
                "mcp tool alias: %r dispatched as its canonical name %r",
                requested,
                name,
            )
        # Cross-surface refusal (CAS-ADR-034): an alias grants nothing the
        # canonical name does not, so a tool the other surface registers
        # is unknown here -- but the refusal says where it lives.
        surface = self.name
        if surface in SURFACE_MOUNT_PATHS and self._tool_manager.get_tool(name) is None:
            home = SERVER_ASSIGNMENT.get(name)
            if home is not None and home != surface:
                served_at = " or ".join(SURFACE_MOUNT_PATHS[home])
                logger.warning(
                    "mcp tool %r (requested as %r) is registered on the %r surface at %s, "
                    "not on %r",
                    name,
                    requested,
                    home,
                    served_at,
                    surface,
                )
                raise ToolError(
                    f"Unknown tool: {requested!r} on the {surface!r} surface. "
                    f"{name!r} is registered on the {home!r} surface, served at "
                    f"{served_at}; connect to one of those mounts to call it."
                )
        logger.info("mcp tool: %s", name)
        try:
            result = await super().call_tool(name, arguments)
        except ToolError as e:
            envelope = _argument_validation_envelope(name, e, self._tool_manager)
            if envelope is not None:
                result = envelope
            elif isinstance(e.__cause__, SAGEError):
                result = _wire_payload(_error_response(e.__cause__))
            elif e.__cause__ is not None:
                # FastMCP wraps an exception escaping a tool body in a
                # ToolError whose text embeds the original message.
                result = _wire_payload(_internal_error_payload(e.__cause__, name))
            else:
                logger.exception("mcp tool failed: %s", name)
                raise
        except Exception as e:
            result = _wire_payload(_internal_error_payload(e, name))
        error_kind = _envelope_error_kind(result)
        if error_kind is not None:
            logger.warning("mcp tool error: %s (%s)", name, error_kind)
        return result, error_kind


# The release version and build identity captured at import are advertised on
# the MCP initialize handshake (``instructions`` and ``serverInfo.version``, the
# latter as ``<version>+<build>``) so a connecting client can read the running
# version and tell at a glance whether this long-running process is serving code
# older than the working tree. See ``sage.build_info``.
mcp = _LoggingFastMCP("SAGE", lifespan=_lifespan, instructions=SERVER_INSTRUCTIONS)
mcp._mcp_server.version = VERSION_WITH_BUILD

# ---------------------------------------------------------------------------
# Register tools from submodules
# ---------------------------------------------------------------------------

_sage_tools = register_sage_tools(
    mcp, _get_vault, _serialize, _error_response, get_vault_registry_service
)
_app_tools = register_app_tools(mcp, _get_vault, _serialize, _error_response)
publish_input_schemas(mcp)

# ---------------------------------------------------------------------------
# Re-export tool functions for backward-compatible imports
# (e.g. from sage.mcp_server import ingest_document)
# ---------------------------------------------------------------------------

ingest_document = _sage_tools["ingest_document"]
get_filename_metadata = _sage_tools["get_filename_metadata"]
recompute_abstract = _sage_tools["recompute_abstract"]
recompute_pipeline = _sage_tools["recompute_pipeline"]
get_document = _sage_tools["get_document"]
update_metadata = _sage_tools["update_metadata"]
update_lifecycles = _sage_tools["update_lifecycles"]
create_edges = _sage_tools["create_edges"]
delete_edge = _sage_tools["delete_edge"]
verify_preconditions = _sage_tools["verify_preconditions"]
traverse = _sage_tools["traverse"]
chain = _sage_tools["chain"]
search = _sage_tools["search"]
read_projection = _sage_tools["read_projection"]
read_section = _sage_tools["read_section"]
list_headings = _sage_tools["list_headings"]
recompute_views = _sage_tools["recompute_views"]
list_edge_types = _sage_tools["list_edge_types"]
list_vaults = _sage_tools["list_vaults"]
create_vault = _sage_tools["create_vault"]
get_vault_config = _sage_tools["get_vault_config"]
update_vault_config = _sage_tools["update_vault_config"]
get_vault_stats = _sage_tools["get_vault_stats"]
verify_hash = _sage_tools["verify_hashes"]
list_staging_edges = _sage_tools["list_staging_edges"]
update_staging_edge = _sage_tools["update_staging_edge"]
list_pending_metadata = _sage_tools["list_pending_metadata"]
migrate_vault = _sage_tools["migrate_vault"]
verify_vault_drift = _sage_tools["verify_vault_drift"]
verify_vault_source_files = _sage_tools["verify_vault_source_files"]
restore_vault_source_file = _sage_tools["restore_vault_source_file"]
recompute_deferred_vault_abstracts = _sage_tools["recompute_deferred_vault_abstracts"]
optimize_vault_content_store = _sage_tools["optimize_vault_content_store"]
reload_vault = _sage_tools["reload_vault"]
get_stack_config = _sage_tools["get_stack_config"]
get_default_vault_config = _sage_tools["get_default_vault_config"]
verify_vault_retrieval = _sage_tools["verify_vault_retrieval"]
export_projection = _sage_tools["export_projection"]

list_directory = _app_tools["list_directory"]
bulk_ingest_document = _app_tools["bulk_ingest_document"]

# ---------------------------------------------------------------------------
# Surface partition (CAS-ADR-034 / CAS-ADR-029)
# ---------------------------------------------------------------------------
#
# The SAGE MCP surface is split into two: ``sage`` (the ordinary surface)
# and ``sage_maint`` (the maintenance surface, opt-in additive). Per
# CAS-ADR-034 the partition is realized as Streamable HTTP mounts on
# the SAGE app (``/mcp`` = ordinary, ``/mcp_maint`` = maintenance; see
# ``sage/app.py``). Mount selection *is* the role declaration. Surface
# assignment is read from ``SERVER_ASSIGNMENT`` in ``sage._tool_naming``
# and from nothing else: a tool's name describes the operation and says
# nothing about its surface (CAS-ADR-029), so a tool can move between
# surfaces without a rename. The module-level ``mcp`` above remains the
# full, unpartitioned surface whose tool functions are re-exported for
# direct import; the partitioned servers are built by
# ``build_partitioned_server`` below.


def build_partitioned_server(surface: str) -> _LoggingFastMCP:
    """Build an MCP server registering only the tools for ``surface``.

    Both servers share the underlying tool-implementation layer
    (``register_sage_tools`` / ``register_app_tools``). The partition is
    applied after registration by dropping every tool whose
    ``SERVER_ASSIGNMENT`` row names a different surface. A registered tool
    with no row fails the build with ``LookupError`` rather than landing on
    a default surface: an omission must be visible at startup, not as a
    tool that quietly appears on the ordinary catalog. The maintenance
    server does not duplicate the shared read spine, which the table
    assigns to ``sage`` only.

    The server carries the Streamable HTTP transport settings its HTTP
    mounting requires. ``stateless_http=True``
    because the cloud runtime scales out with no session affinity — an
    in-memory per-session transport would strand a session on its minting
    replica. ``json_response=True`` so a tool response is a plain JSON body
    rather than an SSE-framed stream an intermediary may buffer. The
    per-mount ``streamable_http_path`` is a mounting coordinate, not a
    surface property, so it is set by the mounter (``sage/app.py``).
    """
    server = _LoggingFastMCP(
        surface,
        lifespan=_lifespan,
        instructions=SERVER_INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
    )
    server._mcp_server.version = VERSION_WITH_BUILD
    sage_tools = register_sage_tools(
        server, _get_vault, _serialize, _error_response, get_vault_registry_service
    )
    app_tools = register_app_tools(server, _get_vault, _serialize, _error_response)
    registered = {**sage_tools, **app_tools}
    unassigned = sorted(name for name in registered if name not in SERVER_ASSIGNMENT)
    if unassigned:
        raise LookupError(
            f"MCP tool(s) {unassigned} have no SERVER_ASSIGNMENT row; every registered "
            "tool must be assigned a surface in sage._tool_naming.SERVER_ASSIGNMENT"
        )
    for name in registered:
        if SERVER_ASSIGNMENT[name] != surface:
            server.remove_tool(name)
    publish_input_schemas(server)
    return server
