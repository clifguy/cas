"""What a doc_type's ``metadata_schema`` may refer to, and what a failure says.

A declared schema may refer to itself, to the resources it bundles under their
own ``$id``, and to the published JSON Schema dialects. Nothing else is looked
up: ``REGISTRY`` holds the dialects and has no means of retrieval, so a
reference to anything else fails to resolve wherever the schema is used.

The metaschema check at load does not see every fault. A reference may name
nothing, lead back to itself, or lead to a part of the schema that no keyword
declares to be one. Applying such a schema can raise nearly anything, so its
callers convert every exception instead of listing the ones met so far.
"""

from __future__ import annotations

from jsonschema_specifications import REGISTRY as SPECIFICATIONS
from referencing import Registry
from referencing.exceptions import Unresolvable

#: The only resources a ``metadata_schema`` may refer to outside itself.
REGISTRY: Registry = SPECIFICATIONS


def describe_inapplicable(exc: Exception) -> str:
    """Say why a declared schema could not judge a payload."""
    if not isinstance(exc, Unresolvable):
        return (
            "the declared metadata_schema could not be applied to this payload "
            f"({type(exc).__name__})"
        )
    # A failed fragment is reported apart from the resource it was sought in.
    anchor = getattr(exc, "anchor", None)
    resource = getattr(exc, "resource", None)
    if anchor is not None:
        reference = f"{exc.ref}#{anchor}"
    elif resource is not None:
        reference = f"{resource.id() or ''}#{exc.ref}"
    else:
        reference = exc.ref
    return (
        f"the declared metadata_schema refers to {reference!r}, which it does not hold; "
        "nothing outside the schema is looked up"
    )
