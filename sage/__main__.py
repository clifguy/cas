"""SAGE server entry point: python -m sage [--vault-root PATH]"""

import argparse
import copy
import os
import time
from collections.abc import Callable
from pathlib import Path
from threading import Lock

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
import uvicorn

from sage.adapters.hub_cache import prefer_offline_when_pinned_models_cached
from sage.app import MCP_HTTP_MOUNTS, admission_guarded, create_app
from sage.config import SageCoreConfig
from sage.mcp_init import load_stack_config_or_default
from sage.profiles import CLOUD_PROFILE

#: JSON-RPC endpoint path of every mounted MCP surface, derived from the
#: canonical mount list so a newly mounted surface is suppressed without a
#: second edit here.
_MCP_MOUNT_PATHS: tuple[str, ...] = tuple(path for path, _ in MCP_HTTP_MOUNTS)


def _resolve_vault_root(args: argparse.Namespace, env: dict[str, str] | None = None) -> Path:
    """Resolve the vault root directory.

    Resolution order: ``args.vault_root`` (from the ``--vault-root`` flag) →
    ``SAGE_VAULT_ROOT`` env var → ``~/sage_vaults`` default. Tilde-expansion
    is applied; the path is not required to exist (discovery treats a
    missing root as an empty vault set).

    This function names the ``~/sage_vaults`` default directly, which every
    other root consumer is forbidden to do (see
    :func:`sage.vault_management.default_vault_root`). The exception is
    structural rather than an oversight: this is where the binding is
    established, before it is published for the rest of the process to resolve
    against, so resolving it through the published root would be circular.

    Args:
        args: Parsed args namespace, expected to have a ``vault_root``
            attribute (``None`` if the flag was not given).
        env: Environment mapping. Defaults to ``os.environ``.

    Returns:
        Resolved absolute path to the vault root.
    """
    if env is None:
        env = os.environ

    flag_value = getattr(args, "vault_root", None)
    if flag_value is not None:
        return Path(flag_value).expanduser()

    env_value = env.get("SAGE_VAULT_ROOT")
    if env_value:
        return Path(env_value).expanduser()

    return Path.home() / "sage_vaults"


def _discovery_paths() -> frozenset[str]:
    """Exact metadata locations probed for the supported MCP resources."""
    root = "/.well-known/"
    families = ("oauth-protected-resource", "oauth-authorization-server", "openid-configuration")
    paths = {root + family for family in families}
    for mount in _MCP_MOUNT_PATHS:
        paths.update(root + family + mount for family in families)
        paths.update(mount + root + family for family in (families[0], families[2]))
    return frozenset(paths)


class _DropMcpAccessLogs(_logging.Filter):
    """Keep transport failures; summarize expected unauthenticated discovery.

    Two request shapes are routine on a canonical MCP path: a successful POST,
    which carries every JSON-RPC call and is dropped outright, and a standalone
    GET, which the mount declines with ``405`` and which is counted into a
    once-a-minute summary. A client may repeat the latter on every connection
    attempt, so per-attempt lines drown the console without adding a fact the
    first one did not carry.

    Everything else stays visible, and the predicates are narrow to keep it
    that way: a POST that fails negotiation, an authentication failure, an
    unexpected route, a server error, and a mount GET answering anything other
    than ``405`` all pass through. An authentication posture not supplied by
    the application defaults to visible discovery logs. Query strings never
    become diagnostic counter keys.
    """

    def __init__(
        self,
        *,
        auth_enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._auth_enabled = auth_enabled
        self._clock = clock
        self._paths = _discovery_paths()
        self._counts: dict[str, int] = {}
        self._mount_get_counts: dict[str, int] = {}
        self._last_summary: float | None = None
        self._lock = Lock()

    def flush_summary(self) -> None:
        """Emit remaining counts once, including at orderly server shutdown."""
        with self._lock:
            counts, self._counts = self._counts, {}
            mount_gets, self._mount_get_counts = self._mount_get_counts, {}
        if counts:
            _logging.getLogger("sage.discovery").info(
                "Expected discovery 404s (authentication disabled): count=%d paths=%s; "
                "individual probes available at DEBUG",
                sum(counts.values()),
                counts,
            )
        if mount_gets:
            _logging.getLogger("sage.transport").info(
                "Declined standalone event-stream GETs (405): count=%d paths=%s; "
                "individual requests available at DEBUG",
                sum(mount_gets.values()),
                mount_gets,
            )

    def _summarize(
        self, counts: dict[str, int], path: str, logger_name: str, debug_message: str
    ) -> None:
        """Count one expected request, emitting a summary at most once a minute.

        One cadence is shared across the categories so a busy minute produces a
        single burst of summary lines rather than one stream per category.
        """
        now = self._clock()
        with self._lock:
            counts[path] = counts.get(path, 0) + 1
            due = self._last_summary is None or now - self._last_summary >= 60
            if due:
                self._last_summary = now
        _logging.getLogger(logger_name).debug(debug_message, path)
        if due:
            self.flush_summary()

    def filter(self, record: _logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        _client, method, path, _version, status = args
        # ASGI transports may supply HTTPStatus or another int subclass; bool is not a status.
        if (
            not isinstance(path, str)
            or not isinstance(method, str)
            or not isinstance(status, int)
            or isinstance(status, bool)
        ):
            return True
        path = path.partition("?")[0]
        if method == "POST" and 200 <= status < 300 and path in _MCP_MOUNT_PATHS:
            return False
        # The mount's own answer to a standalone GET. Bounded rather than
        # dropped: a client that keeps asking is still worth seeing, one line a
        # minute instead of one per attempt. Pinned to 405 so a mount GET that
        # somehow answers otherwise stays fully visible as the anomaly it is.
        if method == "GET" and status == 405 and path in _MCP_MOUNT_PATHS:
            self._summarize(
                self._mount_get_counts,
                path,
                "sage.transport",
                "Declined standalone event-stream GET %s: 405",
            )
            return False
        if self._auth_enabled or method != "GET" or status != 404 or path not in self._paths:
            return True
        self._summarize(self._counts, path, "sage.discovery", "Expected discovery GET %s: 404")
        return False


# Uvicorn's default log_config with a timestamp prefix added, matching the
# `[MM/DD/YY HH:MM:SS]` style RichHandler installs for the rest of the
# process. `propagate=False` keeps these records out of the root logger so
# the timestamp does not get re-applied by Rich.
UVICORN_LOG_CONFIG: dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "drop_mcp_access": {"()": "sage.__main__._DropMcpAccessLogs"},
    },
    "formatters": {
        "default": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "[%(asctime)s] %(levelprefix)s %(message)s",
            "datefmt": "%m/%d/%y %H:%M:%S",
            "use_colors": None,
        },
        "access": {
            "()": "uvicorn.logging.AccessFormatter",
            "fmt": '[%(asctime)s] %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',  # noqa: E501 -- uvicorn log format string; breaking harms readability
            "datefmt": "%m/%d/%y %H:%M:%S",
        },
        "calls": {"format": "%(message)s"},
    },
    "handlers": {
        "default": {
            "formatter": "default",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
        },
        "access": {
            "formatter": "access",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
        },
        "calls": {
            "formatter": "calls",
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
        },
    },
    "loggers": {
        "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {
            "handlers": ["access"],
            "filters": ["drop_mcp_access"],
            "level": "INFO",
            "propagate": False,
        },
        # Surface ``sage.*`` INFO records (per-tool ``mcp tool: <name>`` line
        # in ``_LoggingFastMCP.call_tool``, embedding/abstraction model-load
        # lines, ingestion progress) through the same formatted handler
        # uvicorn uses. Without this entry, INFO records depend on the
        # RichHandler that ``mcp.server.fastmcp.utilities.logging
        # .configure_logging`` installs on the root logger via
        # ``logging.basicConfig``; that install is a third-party side effect
        # outside SAGE's substrate boundary and can be defeated by any
        # upstream change that reorders or removes it. Pinning the
        # convention here makes successful-call visibility a SAGE-owned
        # contract instead.
        "sage": {"handlers": ["default"], "level": "INFO", "propagate": False},
        # The record of who called each operation (``sage.operation_log``): the
        # bare JSON line, on standard output and nowhere else. Every other
        # ``sage.*`` line goes to standard error, where a caller's text can be
        # quoted, so a query over standard output cannot mistake one for a record.
        "sage.calls": {"handlers": ["calls"], "level": "INFO", "propagate": False},
        # Quiet the MCP SDK's per-request lifecycle chatter over the Streamable
        # HTTP transport. In stateless mode every JSON-RPC request tears down a
        # transient session, logging "Terminating session: None" on
        # ``mcp.server.streamable_http``, and is dispatched through "Processing
        # request of type <X>" on ``mcp.server.lowlevel.server`` — both at INFO,
        # both redundant with the ``mcp tool: <name>`` line
        # ``_LoggingFastMCP.call_tool`` already surfaces. Pinning these two
        # loggers to WARNING drops the INFO records at creation so nothing
        # reaches the root RichHandler; genuine WARNING/ERROR still propagate
        # and stay visible.
        "mcp.server.streamable_http": {"level": "WARNING"},
        "mcp.server.lowlevel.server": {"level": "WARNING"},
    },
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m sage",
        description=(
            "Start the SAGE Core API server. Vaults are discovered from stored "
            "PostgreSQL configurations."
        ),
    )
    parser.add_argument(
        "--vault-root",
        type=Path,
        default=None,
        help=(
            "Directory containing one subdirectory per vault. "
            "Defaults to $SAGE_VAULT_ROOT, then ~/sage_vaults."
        ),
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Uvicorn bind host (default: 127.0.0.1)."
    )
    parser.add_argument("--port", type=int, default=8000, help="Uvicorn port (default: 8000).")
    parser.add_argument(
        "--allow-unauthenticated-network",
        action="store_true",
        help=(
            "Permit a non-loopback --host while authentication is disabled. "
            "Requests must still name a loopback host and must not come from another "
            "site; nothing authenticates the network peer, so any client that can reach "
            "the bound interface can send such a request."
        ),
    )
    return parser


#: Bind hosts that listen on this machine's loopback interface only.
_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _check_startup_posture(
    stack_config: SageCoreConfig, host: str, *, allow_unauthenticated_network: bool
) -> None:
    """Refuse a startup whose authentication posture does not fit its exposure.

    The cloud profile is reached from the network by design, so it never starts
    without authentication. A process that authenticates no one listens on
    loopback unless the operator opts in to a wider bind explicitly.
    """
    auth_enabled = bool(stack_config.auth and stack_config.auth.enabled)
    if auth_enabled:
        return
    if stack_config.profile == CLOUD_PROFILE:
        raise SystemExit(
            "SAGE refuses to start: the cloud profile requires an enabled 'auth' block "
            "in the stack configuration."
        )
    if host.lower() not in _LOOPBACK_BIND_HOSTS and not allow_unauthenticated_network:
        raise SystemExit(
            f"SAGE refuses to bind {host!r}: authentication is disabled, so the server "
            "listens on loopback only. Enable authentication, bind 127.0.0.1, or pass "
            "--allow-unauthenticated-network to bind anyway."
        )


def main() -> None:
    args = _build_parser().parse_args()
    vault_root = _resolve_vault_root(args)

    stack_config = load_stack_config_or_default()
    _check_startup_posture(
        stack_config, args.host, allow_unauthenticated_network=args.allow_unauthenticated_network
    )
    # Before the app is built, which is what first imports the Hub client.
    prefer_offline_when_pinned_models_cached(stack_config)

    app = create_app(vault_root=vault_root, stack_config=stack_config)
    access_filter = _DropMcpAccessLogs(auth_enabled=app.state.auth_enabled)
    log_config = copy.deepcopy(UVICORN_LOG_CONFIG)
    log_config["filters"]["drop_mcp_access"] = {"()": lambda: access_filter}
    try:
        uvicorn.run(admission_guarded(app), host=args.host, port=args.port, log_config=log_config)
    finally:
        access_filter.flush_summary()


if __name__ == "__main__":
    main()
