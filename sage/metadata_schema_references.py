"""References inside a doc_type's ``metadata_schema``.

A declared schema may refer to itself, to the resources it bundles under their
own ``$id``, and to the published JSON Schema dialects. Nothing else is looked
up: ``REGISTRY`` holds the dialects and has no means of retrieval, so a
reference to anything else fails to resolve wherever the schema is used.
"""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING, Any

import jsonschema
from jsonschema.validators import validator_for
from jsonschema_specifications import REGISTRY as SPECIFICATIONS
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, specification_with

if TYPE_CHECKING:
    from referencing._core import Resolver
    from referencing.jsonschema import Specification

#: The only resources a ``metadata_schema`` may refer to outside itself.
REGISTRY: Registry = SPECIFICATIONS

#: What a reference that cannot be followed raises where the schema is applied.
#: Only the first is raised on purpose. The others come from a JSON pointer that
#: does not fit what it walks through, from a target that is not a schema, and
#: from a reference that leads back to itself.
REFERENCE_FAILURES: tuple[type[Exception], ...] = (
    Unresolvable,
    AttributeError,
    LookupError,
    RecursionError,
    TypeError,
    ValueError,
)

_NOT_FOUND = "is not part of the schema; only references within it are resolved"
_NOT_A_SCHEMA = "does not lead to a valid schema"
_ENDLESS = "leads back to itself"


def _specification(dialect: Any) -> Specification:
    return specification_with(dialect.ID_OF(dialect.META_SCHEMA))


def _subschemas(contents: dict, dialect: Any) -> list[object]:
    resource = _specification(dialect).create_resource(contents)
    found = [each.contents for each in resource.subresources()]
    if "dependencies" in dialect.VALIDATORS and isinstance(contents.get("dependencies"), dict):
        found.extend(contents["dependencies"].values())
        # An entry may instead be a list of property names.
        found = [each for each in found if not isinstance(each, list)]
    return found


def _applied_in_place(contents: dict) -> list[object]:
    """The subschemas judged against the same value as ``contents`` itself."""
    found = [contents[key] for key in ("not", "if") if key in contents]
    for key in ("allOf", "anyOf", "oneOf"):
        found.extend(contents.get(key) or ())
    return found


def reference_problems(schema: dict) -> list[str]:
    """What is wrong with the references in ``schema``, one phrase for each.

    Reads the schema as the validator does: draft 2020-12 at the root whatever
    ``$schema`` says there, and a nested ``$schema`` from where it stands.
    Walks each subschema where the dialect puts one, then each reference's
    target, which may sit under a keyword that holds no subschema and so has
    not been checked against any metaschema. A ``$ref`` that is data, such as
    a property of that name or part of a ``const``, is not a reference. In
    order of first appearance, each reference once.
    """
    root = DRAFT202012.create_resource(schema)
    base = root.id() or ""
    registry = REGISTRY.with_resource(base, root)
    try:
        # Finds every anchor once; an uncrawled registry looks again each time.
        registry = registry.crawl()
    except REFERENCE_FAILURES:
        pass

    subschemas: deque[tuple[object, Any, Resolver]] = deque()
    references: deque[tuple[str, int, Any, Resolver]] = deque()
    subschemas.append((schema, jsonschema.Draft202012Validator, registry.resolver(base)))
    seen: set[tuple[int, Any]] = set()
    applies: dict[int, list[tuple[str, int]]] = {}
    problems: dict[str, str] = {}

    def visit(contents: object, dialect: Any, resolver: Resolver) -> None:
        if not isinstance(contents, dict) or (id(contents), dialect) in seen:
            return
        seen.add((id(contents), dialect))
        for keyword in ("$ref", "$dynamicRef"):
            reference = contents.get(keyword)
            if keyword in dialect.VALIDATORS and isinstance(reference, str):
                references.append((reference, id(contents), dialect, resolver))
        applies.setdefault(id(contents), []).extend(
            ("", id(each)) for each in _applied_in_place(contents)
        )
        for each in _subschemas(contents, dialect):
            inner = validator_for(each, default=dialect)
            resource = _specification(inner).create_resource(each)
            subschemas.append((each, inner, resolver.in_subresource(resource)))

    while subschemas or references:
        if subschemas:
            contents, dialect, resolver = subschemas.popleft()
            try:
                visit(contents, dialect, resolver)
            except REFERENCE_FAILURES:
                problems.setdefault("", "a subschema does not fit the dialect it declares")
            continue
        reference, holder, dialect, resolver = references.popleft()
        try:
            target = resolver.lookup(reference)
        except REFERENCE_FAILURES:
            problems.setdefault(reference, f"reference {reference!r} {_NOT_FOUND}")
            continue
        applies.setdefault(holder, []).append((reference, id(target.contents)))
        try:
            inner = validator_for(target.contents, default=dialect)
            if (id(target.contents), inner) not in seen:
                inner.check_schema(target.contents)
                visit(target.contents, inner, target.resolver)
        except (jsonschema.SchemaError, *REFERENCE_FAILURES):
            problems.setdefault(reference, f"reference {reference!r} {_NOT_A_SCHEMA}")

    for reference in _endless(applies):
        problems.setdefault(reference, f"reference {reference!r} {_ENDLESS}")
    return list(problems.values())


def _endless(applies: dict[int, list[tuple[str, int]]]) -> list[str]:
    """The references that come back to themselves without moving into the value.

    ``applies`` holds, for each schema, the schemas judged against the same
    value: by reference, or in place, which carries no name. Applying a schema
    on such a circle never ends. Names one reference for each circle met.
    """
    found: list[str] = []
    settled: set[int] = set()
    for start in applies:
        if start in settled:
            continue
        names: list[str] = [""]
        position = {start: 0}
        stack = [(start, iter(applies[start]))]
        while stack:
            at, remaining = stack[-1]
            step = next(remaining, None)
            if step is None:
                stack.pop()
                names.pop()
                del position[at]
                settled.add(at)
                continue
            name, target = step
            if target in position:
                circle = [*names[position[target] + 1 :], name]
                found.append(next(filter(None, circle)))
            elif target in applies and target not in settled:
                position[target] = len(stack)
                names.append(name)
                stack.append((target, iter(applies[target])))
    return found


def unusable_reason(schema: dict, exc: Exception) -> str | None:
    """Say why ``schema`` could not be applied, given what applying it raised.

    ``None`` where the schema's references do not explain ``exc``, which is
    then some other fault and the caller's to re-raise.
    """
    problems = reference_problems(schema)
    if problems:
        return f"the declared metadata_schema cannot be applied: {'; '.join(problems)}"
    if isinstance(exc, Unresolvable):
        return f"the declared metadata_schema refers to {exc.ref!r}, which it does not hold"
    if isinstance(exc, RecursionError):
        return "the declared metadata_schema refers to itself more deeply than can be followed"
    return None
