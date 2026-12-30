"""Shared response documentation for the typed-alias boundary refusals.

Every value a route binds through a typed alias is validated at request
binding, and a malformed one is translated into a structured per-field 400
rather than a framework-native 422 (CAS-ADR-040). The refusal is therefore a
branch the operation has always had, and one a generated client can only
handle if the published contract declares it.

The sentence for each code lives here rather than at each route because the
same refusal is reachable from every vault-scoped operation: a per-route copy
is a text that drifts one route at a time, and the OpenAPI document has to
match it word for word. One definition, composed at each route, keeps the
published contract and the router in step by construction.

Two wordings per code, chosen by where the value arrives. A path parameter has
one spelling and the sentence names it, which is what a caller reading a URL
template needs. A request body or query string may carry the shape at several
names, some of them nested in a list of items, so that sentence names the shape
instead -- naming one of the carriers would be false for the others.
"""

from sage.models.schemas import ErrorResponse

#: Sentence per code for a value bound from the path. Iteration order is the
#: order the sentences are composed in, and it follows the path template,
#: outermost segment first, so an operation declaring two of them reads in the
#: order a caller reads the URL.
PATH_400_SENTENCES: dict[str, str] = {
    "invalid_vault_id": "`invalid_vault_id`: `vault_id` is not a well-formed vault id.",
    "invalid_document_id": (
        "`invalid_document_id`: `document_id` is not a well-formed document id."
    ),
    "invalid_edge_id": "`invalid_edge_id`: `edge_id` is not a well-formed edge id.",
}

#: Sentence per code for a value bound from the request body or query string.
REQUEST_400_SENTENCES: dict[str, str] = {
    "invalid_vault_id": "`invalid_vault_id`: a vault id in the request is not well-formed.",
    "invalid_document_id": (
        "`invalid_document_id`: a document id in the request is not well-formed."
    ),
    "invalid_edge_id": "`invalid_edge_id`: an edge id in the request is not well-formed.",
    "invalid_sha256": (
        "`invalid_sha256`: a content hash in the request is not a well-formed sha256 digest."
    ),
    "invalid_document_date": (
        "`invalid_document_date`: a document date in the request is not a "
        "well-formed calendar date (`YYYY-MM-DD`)."
    ),
    "unknown_parameter": (
        "`unknown_parameter`: the request carries a body field or query parameter "
        "the operation does not declare."
    ),
    "undeclared_key": (
        "`undeclared_key`: an object nested inside the request carries a key its "
        "schema does not declare. `detail.parameter` locates the object, "
        "`detail.keys` names every undeclared key in it, sorted, with `detail.key` "
        "the first, and `detail.recognized` lists the names that object does "
        "accept; `detail.aliases`, when present, maps an accepted alias to its "
        "canonical name, and `detail.see_also`, when present, names a sibling "
        "operation that accepts an undeclared key and where it goes there. "
        "Undeclared keys in another object are reported once this one is "
        "repaired."
    ),
}


def boundary_400(
    *,
    path: tuple[str, ...] = (),
    request: tuple[str, ...] = (),
    extra: str | None = None,
) -> dict[str, object]:
    """Build the 400 ``responses`` entry for a route's boundary refusals.

    ``path`` and ``request`` name the typed-alias refusals reachable from each
    side of the request. ``extra`` carries the operation's own 400 prose, which
    is placed first: a caller reading the entry meets what is particular to
    this operation before the refusals every sibling shares. A status may be
    declared only once per operation, so an operation with both kinds of 400
    reconciles them into this single description rather than a second entry.
    """
    unknown = sorted(
        {code for code in path if code not in PATH_400_SENTENCES}
        | {code for code in request if code not in REQUEST_400_SENTENCES}
    )
    if unknown:
        raise ValueError(f"no boundary sentence declared for {unknown}")

    paragraphs = [] if extra is None else [extra]
    paragraphs.extend(s for code, s in PATH_400_SENTENCES.items() if code in path)
    paragraphs.extend(s for code, s in REQUEST_400_SENTENCES.items() if code in request)
    return {"model": ErrorResponse, "description": "\n\n".join(paragraphs)}


#: The request-validation refusal every operation binding a body, or a query,
#: header or cookie value that can fail validation, can return: a value that
#: fails validation with no more specific code to report it. FastAPI would
#: otherwise publish its own 422 schema, which names a body the server never
#: sends.
INVALID_PARAMETER_422_SENTENCE: str = (
    "`invalid_parameter`: a value in the request failed validation -- a wrong "
    "type, a bound, a malformed value -- and no more specific code reports it. "
    "`detail.parameter` locates the value as a dotted path from the top of the "
    "request, with a list position as its index, `detail.value` carries it, and "
    "`detail.constraint` states the rule it broke."
)


VAULT_UNAVAILABLE_503_SENTENCE = (
    "`vault_unavailable`: the vault exists but was skipped when the server started, so "
    "nothing was done. `detail.reason` says why. It needs repair and a server restart, "
    "not a replacement vault."
)


def vault_unavailable_503(extra: str | None = None) -> dict[str, object]:
    """Build the 503 ``responses`` entry for an operation addressed to a vault.

    ``extra`` carries the operation's own 503 prose and is placed first.
    """
    paragraphs = [] if extra is None else [extra]
    paragraphs.append(VAULT_UNAVAILABLE_503_SENTENCE)
    return {"model": ErrorResponse, "description": "\n\n".join(paragraphs)}


def invalid_parameter_422(extra: str | None = None) -> dict[str, object]:
    """Build the 422 ``responses`` entry for an operation that can refuse a value.

    ``extra`` carries the operation's own 422 prose and is placed first, as in
    ``boundary_400``, so the refusal particular to this operation is read
    before the one every body-taking sibling shares.
    """
    paragraphs = [] if extra is None else [extra]
    paragraphs.append(INVALID_PARAMETER_422_SENTENCE)
    return {"model": ErrorResponse, "description": "\n\n".join(paragraphs)}
