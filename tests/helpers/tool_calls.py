"""Complete example calls for every MCP tool, and what the tools do with them.

The checks built on this module ask the running servers what a tool accepts,
refuses and builds. Each call goes through the tool's own server; the services
below it are stand-ins, so nothing here needs a database, a file or a vault.

A call shows only the branch it takes. The checks therefore pair it with
``tests.helpers.loaded_imports``, which reads the code the servers have loaded
and sees every branch that can run.

A name is matched only to the tools whose sample calls run the function that
holds it. So a helper that one tool runs and another reaches only from a branch
no sample call takes is not asked about the second: send that branch a call.

**The tables are declared on purpose.** Each is compared with what is observed,
so a tool, an argument or a model that is added or stops being seen fails a
test by name. An entry that excuses something carries its reason as its value.
Before adding one, check that the reason is true of the case at hand: an entry
in the wrong table hides a fault from every later change.

``call`` uses ``asyncio.run``, so these helpers are for synchronous tests and
for import time. They fail inside an ``async`` test.
"""

from __future__ import annotations

import asyncio
import functools
import importlib
import json
import sys
from collections.abc import Callable, Iterable
from types import CodeType, FrameType
from typing import Any, Final, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import BaseModel

from sage import mcp_server
from sage._tool_naming import SERVER_ASSIGNMENT
from sage.api.errors import VaultNotFoundError
from sage.services.batch_ingest import BatchIngestService

# ---------------------------------------------------------------------------
# Sample calls
# ---------------------------------------------------------------------------

_VAULT: Final = "example_vault"
_DOCUMENT: Final = "0a1b2c3d_example"
_OTHER_DOCUMENT: Final = "1a1b2c3d_other"
_EDGE: Final = "11111111-1111-4111-8111-111111111111"
_SHA256: Final = "a" * 64
_TIMESTAMP: Final = "2026-01-01T00:00:00Z"

_IN_VAULT: Final[dict[str, Any]] = {"vault_id": _VAULT}
_ON_DOCUMENT: Final[dict[str, Any]] = {**_IN_VAULT, "document_id": _DOCUMENT}
#: The older spelling of ``document_id`` some tools still accept.
_ON_DOC_ID: Final[dict[str, Any]] = {**_IN_VAULT, "doc_id": _DOCUMENT}
_BATCH: Final[dict[str, Any]] = {
    **_IN_VAULT,
    "response_mode": "light",
    "dry_run": True,
    "agent": "example",
}

#: Calls each tool accepts. Together a tool's calls send every argument it
#: publishes, because what a tool does with an argument is observed only when a
#: call sends it. A new tool or argument is added here; tests fail until it is.
SAMPLE_CALLS: Final[dict[str, tuple[dict[str, Any], ...]]] = {
    "bulk_ingest_document": (
        {
            **_IN_VAULT,
            "files": [
                {
                    "file_path": "/tmp/example.md",
                    "source_type": "markdown",
                    "parsed_metadata": {"title": "Example"},
                    "sha256": _SHA256,
                    "tier3_metadata": {"example_key": "value"},
                }
            ],
            "infer_edges": False,
            "needs_review": False,
            "dry_run": True,
            "agent": "example",
        },
    ),
    "chain": (
        {**_ON_DOCUMENT, "edge_type": "supersedes", "limit": 5, "offset": 0},
        {**_ON_DOC_ID, "edge_type": "supersedes", "limit": 5, "offset": 0},
    ),
    "create_edges": (
        {
            **_BATCH,
            "items": [
                {
                    "source_id": _DOCUMENT,
                    "target_id": _OTHER_DOCUMENT,
                    "edge_type": "references",
                }
            ],
        },
    ),
    "create_vault": ({"config": {"vault": {"storage_root": "/tmp/example"}}},),
    "delete_edge": ({**_IN_VAULT, "edge_id": _EDGE, "dry_run": True},),
    "export_projection": ({**_ON_DOCUMENT, "output_path": "/tmp/example.md"},),
    "get_default_vault_config": (_IN_VAULT,),
    "get_document": (
        {**_ON_DOCUMENT, "include_content": True},
        {**_ON_DOC_ID, "write_to_path": "/tmp/example.md"},
    ),
    "get_filename_metadata": ({**_IN_VAULT, "filename": "example.md", "source_type": "markdown"},),
    "get_stack_config": ({},),
    "get_vault_config": (_IN_VAULT,),
    "get_vault_stats": (_IN_VAULT,),
    "ingest_document": (
        {
            **_ON_DOCUMENT,
            "source": "example.md",
            "source_type": "markdown",
            "config": {},
            "created_by": "example",
            "agent": "example",
            "force": True,
            "predecessor_id": _OTHER_DOCUMENT,
            "expected_head_version": "v1",
            "needs_review": True,
            "metadata": {"title": "Example"},
            "tier3_metadata": {"example_key": "value"},
            "relocated_from": {
                "vault_id": "other_vault",
                "document_id": _OTHER_DOCUMENT,
                "server_address": None,
                "source_content_hash": _SHA256,
                "relocated_at": _TIMESTAMP,
            },
            "dry_run": True,
            "sha256": _SHA256,
        },
        {**_IN_VAULT, "transfer_token": "example", "source_type": "markdown"},
    ),
    "list_directory": ({**_IN_VAULT, "directory": "/nonexistent", "max_depth": 1},),
    "list_edge_types": (_IN_VAULT,),
    "list_headings": (_ON_DOCUMENT, _ON_DOC_ID),
    "list_pending_metadata": ({**_IN_VAULT, "limit": 5, "offset": 0, "response_mode": "light"},),
    "list_staging_edges": (_IN_VAULT,),
    "list_vaults": ({},),
    "migrate_vault": (_IN_VAULT,),
    "optimize_vault_content_store": ({**_IN_VAULT, "cleanup_older_than_days": 1},),
    "read_projection": (
        {**_ON_DOCUMENT, "delivery": "inline"},
        {**_ON_DOC_ID, "delivery": "inline"},
        {**_ON_DOCUMENT, "write_to_path": "/tmp/example.md"},
    ),
    "read_section": (
        {**_ON_DOCUMENT, "heading_path": "Example"},
        {**_ON_DOC_ID, "heading_path": "Example"},
    ),
    "recompute_abstract": ({**_ON_DOCUMENT, "reprocessing_decision": "accept"},),
    "recompute_deferred_vault_abstracts": ({**_IN_VAULT, "include_pdf": True},),
    "recompute_pipeline": ({**_ON_DOCUMENT, "reprocessing_decision": "accept"},),
    "recompute_views": (_IN_VAULT,),
    "reload_vault": (_IN_VAULT,),
    "restore_vault_source_file": (
        {
            **_ON_DOCUMENT,
            "source": "example.md",
            "transfer_token": "example",
            "sha256": _SHA256,
        },
    ),
    "search": (
        {
            **_IN_VAULT,
            "mode": "semantic",
            "query": "example",
            "scope": "all",
            "filters": {"doc_type": "note"},
            "limit": 5,
            "offset": 0,
            "use_hybrid": True,
            "use_abstract_prefilter": False,
            "include_abstracts": True,
            "min_relevance": 0.1,
            "target": "documents",
            "response_mode": "light",
        },
        {**_ON_DOCUMENT, "mode": "deterministic", "heading_path": "Example"},
        {**_IN_VAULT, "mode": "catalog", "sort_by": "title", "sort_order": "asc"},
        {
            **_IN_VAULT,
            "mode": "catalog",
            "target": "facets",
            "facet_fields": ["tags"],
            "facet_value_limit": 3,
        },
    ),
    "traverse": (
        {
            **_IN_VAULT,
            "start_id": _DOCUMENT,
            "edge_type": "references",
            "direction": "outbound",
            "depth": 1,
            "debug": True,
        },
        _ON_DOCUMENT,
    ),
    "update_lifecycles": ({**_BATCH, "items": [{"document_id": _DOCUMENT, "action": "archive"}]},),
    "update_metadata": ({**_BATCH, "items": [{"document_id": _DOCUMENT, "title": "Example"}]},),
    "update_staging_edge": (
        {**_IN_VAULT, "edge_id": _EDGE, "action": "confirm", "agent": "example"},
        {**_IN_VAULT, "edge_id": _EDGE, "action": "dismiss"},
    ),
    "update_vault_config": (
        {
            **_IN_VAULT,
            "vault": {},
            "document_types": {},
            "lifecycle": {},
            "adapter_defaults": {},
            "metadata_extraction": {},
            "edge_inference": {},
            "abstraction": {},
            "retrieval_health": {},
            "timing": {},
            "edge_type_registry": {},
            "expected_config_version": "1",
            "force": True,
            "dry_run": True,
        },
    ),
    "verify_hashes": ({**_IN_VAULT, "hashes": [_SHA256]},),
    "verify_preconditions": (_ON_DOCUMENT,),
    "verify_vault_drift": (_IN_VAULT,),
    "verify_vault_retrieval": (_IN_VAULT,),
    "verify_vault_source_files": (
        {
            **_IN_VAULT,
            "check_hashes": True,
            "document_ids": [_DOCUMENT],
            "include_unreferenced": True,
        },
    ),
}


# ---------------------------------------------------------------------------
# Where tool code lives
# ---------------------------------------------------------------------------

#: Every module that makes, registers or handles a tool, a shared builder and
#: its tables included. Most checks that read loaded code read only these, so a
#: module of that kind belongs here whatever else it does.
TOOL_MODULES: Final[tuple[str, ...]] = ("sage.app_tools", "sage.sage_api_tools")

#: Modules outside ``TOOL_MODULES`` that a call also runs, each with what it
#: does. None makes or handles a tool: one that does belongs in
#: ``TOOL_MODULES``, even if it serves every tool alike.
SUPPORT_MODULES: Final[dict[str, str]] = {
    "sage._mcp_param": "describes and converts published arguments",
    "sage.api.errors": "defines the refusals and their envelopes",
    "sage.config": "defines the configuration models",
    "sage.mcp_init": "opens the configured storage and adapters, and reads the stack settings",
    "sage.mcp_server": "holds the server object and dispatches each call to its tool",
    "sage.operation_log": "writes the log record of a call",
    "sage.profiles": "says what the running profile allows",
    "sage.request_identity": "says who is calling",
}

#: Support modules whose work is to open storage and adapters. Every other one is
#: held to the rule the tool modules are held to, so tool code listed as support
#: cannot bring storage in with it.
OPENS_STORAGE: Final[dict[str, str]] = {
    "sage.config": "resolves each configured source adapter against the adapter registry",
    "sage.mcp_init": "builds the storage, embedding and abstraction services at startup",
}

#: Packages whose every module is accepted beside ``TOOL_MODULES``.
SUPPORT_PACKAGES: Final[dict[str, str]] = {
    "sage.models.": "the request and answer models, which hold no tool code",
    "sage.services.": "the layer a tool is meant to call",
}


# ---------------------------------------------------------------------------
# What the tools build
# ---------------------------------------------------------------------------

#: The SAGE models each tool builds from what a caller sends. A tool absent
#: here builds none.
REQUEST_MODELS: Final[dict[str, set[str]]] = {
    "bulk_ingest_document": {"BatchIngestParsedMetadata"},
    "chain": {"ChainRequest"},
    "create_edges": {"BulkLinkItem", "BulkLinkRequest"},
    "create_vault": {"CreateVaultRequest"},
    "ingest_document": {"IngestRequest"},
    "recompute_abstract": {"ReprocessingRequest"},
    # The second is the tool's answer. It repeats the caller's document id, so
    # it can refuse a malformed one.
    "recompute_pipeline": {"RecomputePipelineStartedResponse", "ReprocessingRequest"},
    "search": {"DiscoverRequest"},
    "traverse": {"TraverseRequest"},
    "update_lifecycles": {"BulkLifecycleItem", "BulkLifecycleRequest"},
    "update_metadata": {"BulkMetadataItem", "BulkMetadataRequest"},
    "update_staging_edge": {"StagingEdgeConfirmRequest"},
    "update_vault_config": {"UpdateVaultConfigRequest"},
    "verify_hashes": {"HashCheckRequest"},
    "verify_vault_source_files": {"SourceFileIntegrityRequest"},
}

#: Models a tool builds only from the server's own values, so no caller can
#: make one refuse. Anything else a tool builds belongs in ``REQUEST_MODELS``.
ANSWER_MODELS: Final[dict[str, str]] = {
    "ReadMeta": "list_directory builds it from the vault's own configuration fingerprint",
}

#: ``(function, tool, model)`` where tool code names a model it does not build
#: when it runs for that tool. The tool is ``None`` for a function no call runs.
#:
#: Any other such entry means a branch builds a model no sample call reaches:
#: send that branch a sample call instead of adding it here. A function that
#: serves several tools and names a model only some of them build is reported
#: for each of the others. Take the model from the tool's own record, or add
#: the entry and say how that tool's branches are checked.
NAMED_NOT_BUILT: Final[dict[tuple[str, str | None, str], str]] = {
    ("_config_section", None, "UpdateVaultConfigRequest"): "reads a field's description from it",
    ("_discover_param", None, "DiscoverRequest"): "reads a field's description from it",
    ("_ingest_param", None, "IngestRequest"): "reads a field's description from it",
    (
        "register_sage_tools.<locals>.ingest_document",
        "ingest_document",
        "IngestPreview",
    ): "tests whether the service answered with one",
    (
        "register_sage_tools.<locals>.ingest_document",
        "ingest_document",
        "UploadRecipe",
    ): "tests whether the service answered with one",
}

#: Published arguments that take a list of objects and have no row in
#: ``BATCH_ITEM_MODELS``.
UNREGISTERED_OBJECT_LISTS: Final[dict[tuple[str, str], str]] = {
    ("bulk_ingest_document", "files"): "a file entry has its own field set, in sage.app_tools",
}


# ---------------------------------------------------------------------------
# Calling a tool
# ---------------------------------------------------------------------------


def _stand_in_registry(*, vault_exists: bool) -> AsyncMock:
    """A vault registry whose one vault answers every service call."""

    async def build_request(
        declaration: Any, build: Callable[[str], object], **_: object
    ) -> MagicMock:
        # The real service delivers the file, then has the tool build its request.
        build(declaration.source or "delivered.md")
        return MagicMock(warnings=[])

    vault = AsyncMock()
    vault.config = MagicMock()
    vault.config.fingerprint.return_value = f"sha256:{_SHA256}"
    vault.ingestion_service.ingest_from_caller.side_effect = build_request
    vault.ingestion_service.registered_adapters = {}
    # These two are not coroutines on the real services.
    vault.ingestion_service.parse_filename = MagicMock(return_value={})
    vault.vault_config_service.get_config = MagicMock(return_value={})
    vault.ingestion_service.recompute_pipeline.return_value = {
        "status": "recompute_pipeline_started",
        "document_id": _DOCUMENT,
        "dispatched_at": _TIMESTAMP,
    }
    vault.staging_edges_service.list_staging_edges.return_value = {"items": []}

    registry = AsyncMock()
    registry.get_default_config = MagicMock(return_value={})
    if vault_exists:
        registry.resolve.return_value = vault
    else:
        registry.resolve.side_effect = VaultNotFoundError(_VAULT, available_vaults=[])
    return registry


@functools.cache
def _server(surface: str) -> Any:
    return mcp_server.build_partitioned_server(surface)


def call(tool: str, arguments: dict[str, Any], *, vault_exists: bool = True) -> dict[str, Any]:
    """What ``tool`` answers on its own server; an answer that is no object is ``{}``.

    Without a vault, a refusal of an argument can only come from a check made
    before the vault is looked up.
    """
    registry = _stand_in_registry(vault_exists=vault_exists)
    ran = MagicMock(to_dict=dict)
    with (
        patch.object(mcp_server, "_vault_registry_service", registry),
        patch.object(BatchIngestService, "run", AsyncMock(return_value=ran)),
        patch("sage.services.scan.scan_caller_directory", AsyncMock(return_value=([], [], False))),
    ):
        content = asyncio.run(_server(SERVER_ASSIGNMENT[tool]).call_tool(tool, arguments))
    answer = json.loads(content[0].text) if content else {}
    return answer if isinstance(answer, dict) else {}


# ---------------------------------------------------------------------------
# Watching what a call does
# ---------------------------------------------------------------------------


class Built(NamedTuple):
    """One model built during a call, and the code it was built by."""

    model: type[BaseModel]
    #: The module of the code that built it, ``sage.models`` itself passed over.
    by: str
    #: All code that was running at the time.
    within: frozenset[CodeType]


def _is_sage_model(model: type[BaseModel]) -> bool:
    """Configuration models describe the server, not a request."""
    return model.__module__.startswith("sage.") and model.__module__ != "sage.config"


def models_built(run: Callable[[], object]) -> list[Built]:
    """Each SAGE model built while ``run`` executes.

    Sees ``Model(...)`` and ``Model.model_validate(...)``. A tool that builds
    its request another way drops out of ``REQUEST_MODELS``'s comparison, which
    fails by name; teach this function the new way then.
    """
    seen: list[Built] = []
    init, validate = BaseModel.__init__, BaseModel.model_validate.__func__

    def note(model: type[BaseModel], frame: FrameType | None) -> None:
        if not _is_sage_model(model):
            return
        by, within = "", set()
        while frame is not None:
            module = frame.f_globals.get("__name__") or ""
            if not by and module.startswith("sage.") and not module.startswith("sage.models."):
                by = module
            within.add(frame.f_code)
            frame = frame.f_back
        seen.append(Built(model, by, frozenset(within)))

    def watched_init(self: BaseModel, /, **data: object) -> None:
        note(type(self), sys._getframe(1))
        init(self, **data)

    # Pydantic calls a custom ``__init__`` while validating; this marks ours as
    # the base one, so nested models are not built through it.
    watched_init.__pydantic_base_init__ = True  # type: ignore[attr-defined]

    def watched_validate(cls: type[BaseModel], *args: object, **kwargs: object) -> BaseModel:
        note(cls, sys._getframe(1))
        return validate(cls, *args, **kwargs)

    with (
        patch.object(BaseModel, "__init__", watched_init),
        patch.object(BaseModel, "model_validate", classmethod(watched_validate)),
    ):
        run()
    return seen


def models_validated(run: Callable[[], object]) -> set[type[BaseModel]]:
    """The SAGE models built while ``run`` executes, answers left out."""
    return _without_answers(models_built(run))


def _without_answers(seen: Iterable[Built]) -> set[type[BaseModel]]:
    return {built.model for built in seen if built.model.__name__ not in ANSWER_MODELS}


def _run_samples(tool: str) -> None:
    for sample in SAMPLE_CALLS[tool]:
        call(tool, sample)


@functools.cache
def built_by(tool: str) -> tuple[Built, ...]:
    """Every model built while the sample calls of ``tool`` run."""
    return tuple(models_built(lambda: _run_samples(tool)))


@functools.cache
def models_validated_by(tool: str) -> frozenset[type[BaseModel]]:
    """The SAGE models ``tool`` builds from its sample calls, answers left out."""
    return frozenset(_without_answers(built_by(tool)))


@functools.cache
def _ran_for(tool: str) -> frozenset[tuple[str, CodeType]]:
    """All ``sage`` code that runs when the sample calls of ``tool`` do, by module."""
    _server(SERVER_ASSIGNMENT[tool])  # building a server is not running a tool
    ran: set[tuple[str, CodeType]] = set()

    def watch(frame: FrameType, event: str, _arg: object) -> None:
        if event == "call":
            ran.add((frame.f_globals.get("__name__") or "", frame.f_code))

    before = sys.getprofile()
    sys.setprofile(watch)
    try:
        _run_samples(tool)
    finally:
        sys.setprofile(before)
    return frozenset((name, code) for name, code in ran if name.split(".")[0] == "sage")


def modules_run_by(tool: str) -> set[str]:
    """Every ``sage`` module with code that runs when the sample calls of ``tool`` do."""
    return {module for module, _code in _ran_for(tool)}


@functools.cache
def tools_running() -> dict[CodeType, set[str]]:
    """The tools whose sample calls run each piece of code.

    Code shared by several tools is listed for each, so a check can ask what it
    does for one of them rather than what it does for any.
    """
    tools: dict[CodeType, set[str]] = {}
    for tool in SAMPLE_CALLS:
        for _module, code in _ran_for(tool):
            tools.setdefault(code, set()).add(tool)
    return tools


# ---------------------------------------------------------------------------
# Models named in loaded code
# ---------------------------------------------------------------------------


def _subclasses(cls: type) -> set[type]:
    direct = set(cls.__subclasses__())
    return direct.union(*(_subclasses(sub) for sub in direct))


def models_named_by(code: CodeType, module: str) -> set[type[BaseModel]]:
    """The SAGE models ``code`` names: a global, an attribute or a local import.

    A name the module binds means what the module binds it to, so an exception
    sharing a model's name is not that model. Any other name means every SAGE
    model that has it.
    """
    bound = vars(importlib.import_module(module))
    named = {name for name in code.co_names if name not in bound}
    candidates = {model for model in _subclasses(BaseModel) if model.__name__ in named}
    candidates |= {
        value
        for name in code.co_names
        if isinstance(value := bound.get(name), type) and issubclass(value, BaseModel)
    }
    return {model for model in candidates if _is_sage_model(model)}
