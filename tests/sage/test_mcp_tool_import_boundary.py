"""MCP tool modules take nothing from storage or adapters, even re-exported.

CAS-ADR-052 places every capability beneath both request surfaces, so the
MCP tool modules reach storage and adapters only through the service layer.
The import-linter contract for these modules is module-granular: it sees
``from sage.mcp_init import X`` as an import of ``sage.mcp_init`` whatever
``X`` is, so a storage or adapter name re-exported by an intermediate module
passes it. This gate resolves each imported name to the module that defines
it and refuses any defined under a forbidden package.

The names come from each module's loaded code, so every branch is covered, and
so is code under ``TYPE_CHECKING``. Which modules hold tool code is a declared
table, and a tool whose code comes from anywhere else fails here.

It covers names bound by ``from ... import`` statements at any depth,
function-local imports included. It does not cover attributes reached at
runtime through an imported object, such as a service handle's fields, and
it attributes a value of a builtin type (a number or string constant) to the
module it was imported from, so a re-exported constant is not traced.
"""

import importlib
import inspect

import pytest

from tests.helpers.loaded_imports import module_code, names_imported_by
from tests.helpers.published_tool import published_tools
from tests.helpers.tool_calls import (
    SAMPLE_CALLS,
    SUPPORT_MODULES,
    SUPPORT_PACKAGES,
    TOOL_MODULES,
    modules_run_by,
)

FORBIDDEN_PACKAGES = ("sage.storage", "sage.adapters", "sage.source_adapters")

#: Support modules whose work is to open storage and adapters, each with why.
#: Every other support module is held to the rule the tool modules are held to,
#: so tool code listed as support cannot bring storage in with it.
OPENS_STORAGE = {
    "sage.config": "resolves each configured source adapter against the adapter registry",
    "sage.mcp_init": "builds the storage, embedding and abstraction services at startup",
}


def _defining_module(obj: object, imported_from: str) -> str:
    """Name the module that defines ``obj``, as imported from ``imported_from``.

    Classes and functions carry the module that defined them. A module is its
    own definition. Any other value is attributed to the module that defines
    its type, unless that type is a builtin, in which case the value is
    attributed to the module it was imported from.
    """
    if inspect.ismodule(obj):
        return obj.__name__
    if inspect.isclass(obj) or inspect.isroutine(obj):
        return obj.__module__
    type_module = type(obj).__module__
    return imported_from if type_module == "builtins" else type_module


def _is_forbidden(module_name: str) -> bool:
    return any(module_name == p or module_name.startswith(p + ".") for p in FORBIDDEN_PACKAGES)


def _imported_names(tool_module: str) -> list[tuple[str, str]]:
    """Every ``(name, defining module)`` ``tool_module`` takes from ``sage``."""
    module = importlib.import_module(tool_module)
    found: list[tuple[str, str]] = []
    for source, name in sorted(names_imported_by(module_code(tool_module), module.__package__)):
        if source != "sage" and not source.startswith("sage."):
            continue
        origin = importlib.import_module(source)
        try:
            obj = getattr(origin, name)
        except AttributeError:
            obj = importlib.import_module(f"{source}.{name}")
        found.append((name, _defining_module(obj, source)))
    return found


@pytest.mark.parametrize(
    "module", [*TOOL_MODULES, *sorted(set(SUPPORT_MODULES) - set(OPENS_STORAGE))]
)
def test_tool_module_imports_no_storage_or_adapter_name(module: str) -> None:
    violations = [
        f"{module} imports {name!r}, defined in {origin}"
        for name, origin in _imported_names(module)
        if _is_forbidden(origin)
    ]
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize("module", sorted(OPENS_STORAGE))
def test_the_import_reader_finds_storage_where_it_is_imported(module: str) -> None:
    """The control: the same reading reports names where there are some to report.

    Also keeps ``OPENS_STORAGE`` honest, since an entry with nothing to excuse
    fails here.
    """
    assert any(_is_forbidden(origin) for _name, origin in _imported_names(module))


def test_the_import_reader_finds_imports() -> None:
    """Both forms the tool modules use are read: at the top and inside a tool."""
    assert ("SAGEServices", "sage.mcp_init") in _imported_names("sage.sage_api_tools")
    assert ("BatchIngestService", "sage.services.batch_ingest") in _imported_names("sage.app_tools")


def test_every_tool_comes_from_a_declared_module() -> None:
    """All tool code is in the declared modules, wherever a tool is registered.

    Most checks that read loaded code read only these modules, so a handler in
    a module the table omits would otherwise go unread without a failure.

    A tool's own function must come from ``TOOL_MODULES``, not merely from a
    module listed as support. Its module is taken from the globals it runs in,
    because ``__module__`` is copied when one function is made to look like
    another.
    """
    registered = {name: tool.fn.__globals__["__name__"] for name, tool in published_tools().items()}
    assert {n: m for n, m in registered.items() if m not in TOOL_MODULES} == {}

    ran = {module for name in SAMPLE_CALLS for module in modules_run_by(name)}
    undeclared = {
        module
        for module in ran - set(TOOL_MODULES) - set(SUPPORT_MODULES)
        if not module.startswith(tuple(SUPPORT_PACKAGES))
    }
    assert undeclared == set()
