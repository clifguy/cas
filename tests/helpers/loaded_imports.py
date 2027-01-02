"""What the compiled code of a module imports, names and holds as constants.

Read from code objects, never by parsing source text. The code comes from the
loader Python itself imports the module with, so it is the code a server runs.
Every branch that can run is in it, so an import under ``TYPE_CHECKING``, or a
name used in a branch no call takes, is found as surely as one at the top of
the module. Code that can never run is not: Python drops it when it compiles,
as it does under ``if False:`` or after a ``return``.

Like any import, the loader opens the ``.py`` file only when no compiled copy
of it is cached.
"""

from __future__ import annotations

import dis
import importlib.util
import inspect
import pkgutil
from collections.abc import Iterator
from importlib.abc import InspectLoader
from types import CodeType
from typing import NamedTuple

#: Instructions that sit between two others without changing what they mean.
_FILLER = frozenset({"EXTENDED_ARG", "PUSH_NULL"})


class ImportedName(NamedTuple):
    """One name a ``from module import name`` binds, ``module`` made absolute."""

    module: str
    name: str


def module_code(name: str) -> CodeType:
    """The compiled code of module ``name``, from the loader that imports it.

    The module is not run again, so one that registers something on import is
    safe to read.
    """
    spec = importlib.util.find_spec(name)
    assert spec is not None and isinstance(spec.loader, InspectLoader), name
    code = spec.loader.get_code(name)
    assert code is not None, name
    return code


def every_code_in(code: CodeType) -> Iterator[CodeType]:
    """``code`` and all code compiled inside it, however deeply nested."""
    yield code
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            yield from every_code_in(constant)


def functions_in(name: str) -> list[CodeType]:
    """Every function compiled in module ``name``, however deeply nested."""
    return [
        code
        for code in every_code_in(module_code(name))
        if code.co_flags & inspect.CO_OPTIMIZED and code.co_name != "__annotate__"
    ]


def modules_under(package: str) -> list[str]:
    """``package`` and every module below it, by name."""
    spec = importlib.util.find_spec(package)
    assert spec is not None and spec.submodule_search_locations, package
    below = pkgutil.walk_packages(spec.submodule_search_locations, f"{package}.")
    return [package, *(found.name for found in below)]


def _instructions(code: CodeType) -> list[dis.Instruction]:
    return [step for step in dis.get_instructions(code) if step.opname not in _FILLER]


def names_imported_by(code: CodeType, package: str) -> set[ImportedName]:
    """Every name bound by a ``from`` import in ``code`` or code nested in it.

    Relative imports are resolved against ``package``.
    """
    found: set[ImportedName] = set()
    for body in every_code_in(code):
        steps = _instructions(body)
        for index, step in enumerate(steps):
            if step.opname != "IMPORT_NAME":
                continue
            level, names = steps[index - 2].argval, steps[index - 1].argval
            if names:
                source = importlib.util.resolve_name("." * level + step.argval, package)
                found.update(ImportedName(source, name) for name in names)
    return found


def strings_in(code: CodeType) -> set[str]:
    """The string constants ``code`` itself holds, those inside a tuple or set included."""
    found: set[str] = set()
    pending: list[object] = list(code.co_consts)
    while pending:
        constant = pending.pop()
        if isinstance(constant, str):
            found.add(constant)
        elif isinstance(constant, (tuple, frozenset)):
            pending.extend(constant)
    return found


def first_arguments_to(code: CodeType, name: str) -> list[dis.Instruction]:
    """What ``code`` loads straight after ``name``, for each time it loads ``name``.

    In a call ``name(x, ...)`` that is the first thing read to make the first
    argument: the constant itself, or the variable it is or is looked up in.
    ``name`` may be a method, as ``__init__`` is in ``super().__init__(x)``.
    """
    steps = _instructions(code)
    return [
        after
        for before, after in zip(steps, steps[1:], strict=False)
        if before.opname.startswith("LOAD_")
        and before.argval == name
        and before.opname != "LOAD_CONST"
    ]


def strings_keyed_by(code: CodeType, key: str) -> set[str]:
    """Each string constant ``code`` puts under ``key`` in a dict it writes out."""
    steps = _instructions(code)
    return {
        value.argval
        for before, value in zip(steps, steps[1:], strict=False)
        if before.opname == value.opname == "LOAD_CONST"
        and before.argval == key
        and isinstance(value.argval, str)
    }
