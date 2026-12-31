"""References inside a doc_type's ``metadata_schema``.

A declared schema may refer to itself, to the resources it bundles under their
own ``$id``, and to the published JSON Schema dialects. Nothing else is looked
up: ``REGISTRY`` holds the dialects and has no means of retrieval, so a
reference to anything else fails to resolve wherever the schema is used.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from jsonschema_specifications import REGISTRY as SPECIFICATIONS
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

if TYPE_CHECKING:
    from referencing._core import Resolver


#: The only resources a ``metadata_schema`` may refer to outside itself.
REGISTRY: Registry = SPECIFICATIONS


def unresolved_references(schema: dict) -> list[str]:
    """The references in ``schema`` that name nothing it may refer to.

    Walks each subschema where JSON Schema puts one, and each reference's
    target, which may sit under a keyword that holds no subschema. A
    ``$ref`` that is data, such as a property of that name or part of a
    ``const``, is not a reference. In order of first appearance, each once.
    """
    root = Resource.from_contents(schema, default_specification=DRAFT202012)
    pending: list[tuple[Resource, Resolver]] = [(root, REGISTRY.resolver_with_root(root))]
    seen: set[int] = set()
    unresolved: dict[str, None] = {}
    while pending:
        resource, resolver = pending.pop(0)
        contents = resource.contents
        if not isinstance(contents, dict) or id(contents) in seen:
            continue
        seen.add(id(contents))
        for keyword in ("$ref", "$dynamicRef"):
            reference = contents.get(keyword)
            if not isinstance(reference, str):
                continue
            try:
                target = resolver.lookup(reference)
            except Unresolvable, LookupError, TypeError, ValueError:
                unresolved[reference] = None
                continue
            found = Resource.from_contents(target.contents, default_specification=DRAFT202012)
            pending.append((found, target.resolver))
        pending.extend((sub, resolver.in_subresource(sub)) for sub in resource.subresources())
    return list(unresolved)


def describe_unresolved(exc: Unresolvable) -> str:
    """Say why a payload cannot be judged against a schema with such a reference."""
    return (
        f"the declared metadata_schema refers to {exc.ref!r}, which is not part of it; "
        "only references within the schema are resolved"
    )
