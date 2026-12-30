"""Microsoft Graph / SharePoint adapter for the document-store vault-source binding (CAS-ADR-043).

The cloud vault-source binding persists each vault's retained sources to
a Microsoft 365 SharePoint document library, reached over the Microsoft Graph API
under the workload's managed identity. This module owns the two cloud-only
dependencies that adapter needs -- the ``azure-identity`` credential and the raw
Graph REST calls over ``httpx`` -- so the port module (``sage.vault_source_binding``)
stays free of any Azure import and the import-boundary guardrails can confine the
Azure SDK to this module and the other cloud-owner leaves.

The access model is least-privilege: every request addresses the single
configured site and drive (``.../sites/{site}/drives/{drive}/root:/...``), never a
tenant-wide path, matching the site-scoped application permission CAS-ADR-043
mandates. Adapter mechanics land thin per that ADR's "established thin and extended
as the binding lands" clause: a streamed create-or-replace upload (SAGE is the
sole writer of the tree, so write contention is not a concern) that opens an upload
session for a large source, a single retry on a throttling / transient response,
and a flat folder enumeration; richer mechanics (change feeds, locks) are deferred
to the binding's later slices.

The ``azure-identity`` import is deferred to credential-build time so an on-box
local-profile process that never selects the document store never loads it.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import math
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote

import httpx

from sage.adapters.interfaces import source_path_key
from sage.config import StackDocumentStoreConfig
from sage.instrumentation.performance import current_trace
from sage.vault_source_binding import OpenedSource

logger = logging.getLogger(__name__)

# Microsoft Graph v1.0 service root. Not an environment URL: it is the fixed,
# worldwide Graph endpoint, identical across tenants.
_GRAPH_BASE = "https://graph.microsoft.com/v1.0"

# The throttle/transient statuses that earn the one retry this slice lands. 429
# is Graph's explicit throttle; 503 is a transient backend signal. A single
# retry is the thin mechanic; a full backoff curve is deferred (CAS-ADR-043).
_RETRY_STATUSES = frozenset({429, 503})
# The longest single wait, in seconds, a throttled reply may ask for inside a
# call. A longer one is left to the caller, who is told to try again.
_MAX_INLINE_RETRY_DELAY = 10.0

# A refusal carrying one of these statuses is worth retrying later: the store
# did not decline the request on its merits, it declined to serve it now. 504
# joins the two retried statuses because it says the same thing one hop out; it
# earns no in-band retry of its own because a gateway timeout has already spent
# the caller's patience once.
_TRANSIENT_STATUSES = frozenset({429, 503, 504})

# The statuses that mean an upload session is no longer there to write to --
# the store expired it, or it was interrupted. Transient only at a fragment
# ``PUT``: the same codes against an item path say the item is missing or
# conflicted, which retrying does not fix.
_SESSION_GONE_STATUSES = frozenset({404, 409, 410})

# The statuses that can answer a create-only upload because of its condition:
# the name is taken (409, 412), or the condition itself was not understood (400).
_CONDITION_STATUSES = frozenset({400, 409, 412})

# Files the library is expected to keep byte for byte, so that the hash it
# reports for an upload can be compared with the hash of what was sent.
_HASH_COMPARED_SUFFIXES = frozenset({".md", ".markdown"})

# quickXorHash is a 160-bit circular XOR: each byte lands 11 bits past the one
# before it, so byte positions repeat every 160 bytes.
_XOR_PERIOD = 160
_XOR_SHIFT = 11
_XOR_BITS = 160
_XOR_READ_BYTES = _XOR_PERIOD * 4096


def quick_xor_hash(path: Path) -> str:
    """Return a file's quickXorHash, base64-encoded as Microsoft Graph reports it."""
    folded = length = 0
    with path.open("rb") as stream:
        while block := stream.read(_XOR_READ_BYTES):
            length += len(block)
            for at in range(0, len(block), _XOR_PERIOD):
                folded ^= int.from_bytes(block[at : at + _XOR_PERIOD], "little")
    spread = 0
    for index, byte in enumerate(folded.to_bytes(_XOR_PERIOD, "little")):
        spread ^= byte << (index * _XOR_SHIFT % _XOR_BITS)
    digest = (spread & ((1 << _XOR_BITS) - 1)) ^ (spread >> _XOR_BITS)
    # The length is folded into the last 64 bits.
    digest ^= length << (_XOR_BITS - 64)
    return base64.b64encode(digest.to_bytes(_XOR_BITS // 8, "little")).decode("ascii")


def _reply_item(response: httpx.Response) -> dict:
    """The item an upload reply describes, or an empty one when it describes none."""
    try:
        item = response.json()
    except ValueError:
        return {}
    return item if isinstance(item, dict) else {}


def _reported_hash(item: dict) -> str | None:
    """The quickXorHash an item carries, if the library has worked one out."""
    for key in ("file", "hashes", "quickXorHash"):
        item = item.get(key) if isinstance(item, dict) else None
    return item if isinstance(item, str) and item else None


def _count_upload_hash(item: dict, source_path: str, source_file: Path) -> None:
    """Count whether the library's hash of an upload agrees with the file sent.

    An observation only: whatever it finds, the upload stands.
    """
    trace = current_trace()
    if trace is None or Path(source_path).suffix.lower() not in _HASH_COMPARED_SUFFIXES:
        return
    reported = _reported_hash(item)
    if reported is None:
        trace.count("store.upload_hash.absent", 1)
        return
    try:
        sent = quick_xor_hash(source_file)
    except OSError:
        return
    trace.count(f"store.upload_hash.{'match' if reported == sent else 'mismatch'}", 1)


# Read size for streamed source hashing, so a large source is never loaded whole
# into memory to compute its digest. Matches the filesystem binding's chunk size.
_HASH_CHUNK_BYTES = 65536

# Chunk size for streamed source delivery, matching the filesystem binding's
# delivery chunk size so both bindings hand equal-bounded chunks upward.
_SOURCE_CHUNK_BYTES = 65536

# Graph's simple upload (``PUT ...:/content``) accepts a file of up to 250 MB;
# anything larger needs an upload session. The session is opened well below
# that ceiling, at the 10 MiB from which Graph's documentation recommends a
# resumable transfer, so the single-request path never carries a large body.
# Both paths stream the file from disk; neither holds it whole.
_UPLOAD_SESSION_THRESHOLD_BYTES = 10 * 1024 * 1024

# A session fragment must be a multiple of 320 KiB and under 60 MiB per request
# (Graph's documented rules -- a fragment that is not a multiple fails only when
# the final range is committed, which no offline test can reproduce). 10 MiB is
# 32 quanta, the size the documentation recommends for a stable connection.
_UPLOAD_FRAGMENT_QUANTUM = 327_680
_UPLOAD_FRAGMENT_BYTES = 32 * _UPLOAD_FRAGMENT_QUANTUM


class SourceStoreRefusalError(Exception):
    """The document store refused an operation the binding asked of it.

    Raised in place of a bare ``RuntimeError`` so a refusal reaches the service
    layer as a fact with a shape -- which operation, against what target, under
    which status, and whether retrying is worth the caller's time -- rather
    than as a message to be parsed. Deliberately *not* a ``RuntimeError``
    subclass: this module sits below the API layer and may not import its error
    hierarchy, so the service boundary has to translate, and a base that an
    existing ``except RuntimeError`` would swallow would let that translation
    be skipped without anything noticing.

    ``str(exc)`` carries the store's own response body, which names the cause
    far more precisely than a fixed message here could. That text is for the
    log: it is the store's rather than SAGE's, and can carry tenant
    coordinates, so the translation composes its own public message instead of
    forwarding this one.
    """

    def __init__(
        self,
        message: str,
        *,
        operation: str,
        target: str,
        status: int | None = None,
        retryable: bool = False,
        removal_refused: bool = False,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.target = target
        #: The store's HTTP status, or ``None`` where the refusal carried none
        #: -- a reply the store answered 2xx for but did not populate, or a
        #: session it drove outside the protocol.
        self.status = status
        #: Whether the same request, sent later, could succeed.
        self.retryable = retryable
        # A positive refusal of a conditional delete, independent of whether
        # a later request could succeed. An uncertain reply is never proof.
        self.removal_refused = removal_refused


@contextlib.contextmanager
def _source_request(operation: str, target: str) -> Iterator[None]:
    """Refuse a request the connection failed, as one worth sending again.

    Covers a connection that could not be made, one that timed out and a reply
    cut short of its declared length. For a write the store may have finished
    before the reply was lost, so the message does not say what it holds.
    """
    try:
        yield
    except httpx.RequestError as exc:
        raise SourceStoreRefusalError(
            f"the connection to the document store failed during {operation} for "
            f"{target!r}: {type(exc).__name__}",
            operation=operation,
            target=target,
            retryable=True,
        ) from exc


def _file_range(source_file: Path, start: int, length: int) -> Iterator[bytes]:
    """Yield ``length`` bytes of ``source_file`` from ``start`` in bounded chunks.

    The body of every upload request, whether the whole file or one session
    fragment: a fresh generator per request, so a retried request re-reads its
    range from disk rather than replaying an exhausted iterator.
    """
    remaining = length
    with source_file.open("rb") as f:
        f.seek(start)
        while remaining > 0:
            chunk = f.read(min(_SOURCE_CHUNK_BYTES, remaining))
            if not chunk:
                return
            remaining -= len(chunk)
            yield chunk


def _declared_size(resp: httpx.Response) -> int | None:
    """The size of ``resp``'s content as its headers state it, if they do.

    Only a plain ``Content-Length`` does: beside a content encoding it counts the
    encoded bytes, and beside a transfer encoding it means nothing.
    """
    if resp.headers.get("Content-Encoding", "identity") != "identity":
        return None
    if "Transfer-Encoding" in resp.headers:
        return None
    value = resp.headers.get("Content-Length", "")
    return int(value) if value.isascii() and value.isdigit() else None


class SharePointGraphClient:
    """Thin Microsoft Graph client for one SharePoint drive (CAS-ADR-043).

    Addresses a single site/drive under a managed-identity bearer token and
    manages retained source files and vault folders. Each source path is rooted
    at the configured site, drive, and root folder. The site-scoped permission
    suffices for these paths.
    """

    def __init__(
        self,
        *,
        site_id: str | None,
        drive_id: str | None,
        root_path: str,
        token_provider: Callable[[], str],
        http_client: httpx.Client,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._site_id = site_id
        self._drive_id = drive_id
        self._root_path = root_path.strip("/")
        self._token_provider = token_provider
        self._http = http_client
        self._sleep = sleep

    def close(self) -> None:
        """Close the underlying HTTP client, releasing its connection pool.

        Long-lived server processes keep the client open; short-lived jobs (the
        cloud maintenance entrypoints) should close it at shutdown so its sockets
        are released deterministically rather than on garbage collection.
        """
        self._http.close()

    # -- path construction (always site/drive-scoped) ----------------------

    def _drive_root(self) -> str:
        if not self._site_id or not self._drive_id:
            raise RuntimeError(
                "the document-store vault-source binding requires document_store.site_id "
                "and document_store.drive_id to be configured; one or both are unset."
            )
        return f"{_GRAPH_BASE}/sites/{self._site_id}/drives/{self._drive_id}/root"

    def _rel(self, *parts: str) -> str:
        """Join the configured root with ``parts`` into an escaped drive-relative path.

        Escaped here so a name reaches the store as it is recorded: ``#`` would
        otherwise end the request path, and a ``%`` would be read as an escape.
        """
        return "/".join(quote(p) for p in (self._root_path, *parts) if p)

    def _children_url(self, *parts: str) -> str:
        rel = self._rel(*parts)
        return f"{self._drive_root()}:/{rel}:/children" if rel else f"{self._drive_root()}/children"

    def _item_url(self, *parts: str) -> str:
        return f"{self._drive_root()}:/{self._rel(*parts)}"

    def _content_url(self, *parts: str) -> str:
        return f"{self._item_url(*parts)}:/content"

    def _drive_content_url(self, *parts: str) -> str:
        """Content URL for a drive-root-relative path, NOT under the vault root.

        Unlike :meth:`_content_url` this does not prepend ``root_path``, so it
        addresses a sibling of the vault tree, such as ``_teardown_archives``.
        The same site-scoped grant applies.
        """
        rel = "/".join(quote(p) for p in parts if p)
        return f"{self._drive_root()}:/{rel}:/content"

    # -- transport ---------------------------------------------------------

    def _retry_after(self, resp: httpx.Response) -> bool:
        """Wait as a throttled reply asks, and return whether to send the request again.

        ``Retry-After`` is a number of seconds or an HTTP date; an unreadable
        one means no wait, as an absent one does. A wait above the limit is not
        slept through: the caller raises the refusal the reply already carries.
        """
        if resp.status_code not in _RETRY_STATUSES:
            return False
        value = resp.headers.get("Retry-After", "")
        try:
            delay = float(value)
        except ValueError:
            try:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                delay = (deadline - datetime.now(timezone.utc)).total_seconds()
            except TypeError, ValueError, OverflowError:
                delay = 0.0
        if delay > _MAX_INLINE_RETRY_DELAY:
            return False
        self._sleep(max(0.0, delay) if math.isfinite(delay) else 0.0)
        return True

    def _request(
        self, method: str, url: str, *, retry: bool = True, **kwargs: object
    ) -> httpx.Response:
        """Issue a Graph request with a fresh bearer token and one throttle retry."""
        extra_headers = kwargs.pop("headers", {})
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self._token_provider()}", **extra_headers}  # type: ignore[dict-item]
            resp = self._http.request(method, url, headers=headers, **kwargs)  # type: ignore[arg-type]
            if retry and attempt == 0 and self._retry_after(resp):
                continue
            return resp
        # ``range(2)`` is non-empty, so the loop always returns on the second
        # attempt; this line is unreachable and only satisfies the type checker.
        raise RuntimeError("vault-source Graph retry loop produced no response")

    def _fail(
        self,
        resp: httpx.Response,
        op: str,
        target: str,
        *,
        in_session: bool = False,
        reading: bool = False,
        removal_refused: bool = False,
    ) -> NoReturn:
        """Refuse an operation the store answered with an error status.

        The single funnel every Graph call fails through, so the classification
        of a refusal as transient or not is made once rather than per call
        site. ``in_session`` marks a fragment ``PUT``, where the statuses that
        mean "this session is gone" are worth another attempt from a fresh
        session; against an item path the same statuses are not.

        ``reading`` marks a request for a retained source or its metadata. No
        read is declined on its merits by a 408 or any 5xx, so each is worth
        sending again. An upload is different: a 507 there is the store's
        quota, which waiting does not raise.
        """
        status = resp.status_code
        retryable = (
            status in _TRANSIENT_STATUSES
            or (in_session and status in _SESSION_GONE_STATUSES)
            or (reading and (status == 408 or status >= 500))
        )
        raise SourceStoreRefusalError(
            f"Microsoft Graph {op} for {target!r} on site "
            f"{self._site_id}/{self._drive_id} failed: {resp.status_code} {resp.text}",
            operation=op,
            target=target,
            status=resp.status_code,
            retryable=retryable,
            removal_refused=removal_refused,
        )

    def _refuse(self, detail: str, op: str, target: str) -> NoReturn:
        """Refuse an operation the store answered without an error status.

        The store returned success and then did not behave like it: a session
        reply carrying no ``uploadUrl``, a session committed at the wrong
        fragment. Never retryable -- repeating a request the store already
        answered 2xx for reproduces the same reply.
        """
        raise SourceStoreRefusalError(
            f"Microsoft Graph {op} for {target!r} on site "
            f"{self._site_id}/{self._drive_id} {detail}",
            operation=op,
            target=target,
            status=None,
            retryable=False,
        )

    def _require_content(self, resp: httpx.Response, op: str, target: str) -> None:
        """Refuse a content reply that is not the whole file.

        Only a 200 is the file. A partial reply holds part of it and a redirect
        with nowhere to go holds none, so neither may be taken for its bytes.
        """
        if resp.status_code == 200:
            return
        if resp.status_code >= 400:
            resp.read()
            self._fail(resp, op, target, reading=True)
        raise SourceStoreRefusalError(
            f"Microsoft Graph {op} for {target!r} answered {resp.status_code} "
            f"in place of the whole file",
            operation=op,
            target=target,
            status=resp.status_code,
            retryable=True,
        )

    # -- operations --------------------------------------------------------

    def delete_tree(self, vault_id: str) -> None:
        """Delete the vault's whole folder tree; a missing folder is tolerated.

        A ``DELETE`` on the vault folder removes it and every retained source
        server-side in one site/drive-scoped request. A 404 (already gone) is tolerated;
        any other failure fails closed.
        """
        resp = self._request("DELETE", self._item_url(vault_id))
        if resp.status_code == 404:
            return
        if resp.status_code >= 400:
            self._fail(resp, "delete tree", vault_id)

    def _list_children(self, root_url: str, target: str, *, strict: bool = False) -> list[dict]:
        graph_origin = httpx.URL(_GRAPH_BASE)
        origin = (graph_origin.scheme, graph_origin.host, graph_origin.port)
        seen: set[httpx.URL] = set()
        children: list[dict] = []
        url = root_url
        while True:
            page_url = httpx.URL(url)
            # The store supplies the opaque page URL. Keep the bearer on Graph.
            if (
                (page_url.scheme, page_url.host, page_url.port) != origin
                or page_url.userinfo
                or page_url.fragment
                or page_url in seen
            ):
                self._refuse("returned an invalid continuation URL", "list sources", target)
            seen.add(page_url)

            resp = self._request("GET", url, follow_redirects=False)
            if not strict and url == root_url and resp.status_code == 404:
                return []
            if not resp.is_success or (strict and resp.status_code != 200):
                self._fail(resp, "list sources", target, reading=True)
            try:
                page = resp.json()
            except ValueError:
                self._refuse("returned invalid JSON", "list sources", target)
            entries = page.get("value") if isinstance(page, dict) else None
            if not isinstance(entries, list):
                self._refuse("returned no children list", "list sources", target)
            children.extend(entries)

            if "@odata.nextLink" not in page:
                return children
            url = page["@odata.nextLink"]
            if not isinstance(url, str) or not url:
                self._refuse("returned an invalid continuation URL", "list sources", target)

    def list_sources(self, vault_id: str, *, strict: bool = False) -> list[dict]:
        """Enumerate the vault folder's files recursively (path + size).

        Best-effort snapshot manifest for the out-of-band teardown: walks the vault
        folder, recording each file's vault-relative path and byte size. An absent
        vault folder (or subfolder) yields no entries. Ordered by path so the
        manifest is deterministic. A strict audit additionally requires modification
        times and refuses missing folders and incomplete metadata.
        """
        entries: list[dict] = []
        seen_ids: set[str] = set()

        def _walk(*parts: str, expected: int | None = None) -> None:
            url = self._children_url(vault_id, *parts)
            target = "/".join((vault_id, *parts))
            children = self._list_children(url, target, strict=strict)
            if (
                strict
                and expected is not None
                and (type(expected) is not int or len(children) != expected)
            ):
                self._refuse("returned an inconsistent child count", "list sources", target)
            names: set[str] = set()
            for child in children:
                if strict and (
                    not isinstance(child, dict)
                    or not isinstance(child.get("name"), str)
                    or child["name"] in ("", ".", "..")
                    or "/" in child["name"]
                    or "\0" in child["name"]
                    or "\\" in child["name"]
                    or ("file" in child) == ("folder" in child)
                ):
                    self._refuse("returned an invalid child", "list sources", target)
                if strict:
                    key = source_path_key(child["name"])
                    if key in names:
                        self._refuse("returned a duplicate child name", "list sources", target)
                    names.add(key)
                    if "id" in child:
                        item_id = child["id"]
                        if (
                            not isinstance(item_id, str)
                            or not item_id.strip()
                            or item_id in seen_ids
                        ):
                            self._refuse(
                                "returned an invalid or repeated item ID", "list sources", target
                            )
                        seen_ids.add(item_id)
                    if "file" in child and not isinstance(child["file"], dict):
                        self._refuse("returned invalid file metadata", "list sources", target)
                child_parts = (*parts, child["name"])
                if "folder" in child:
                    folder = child["folder"]
                    if strict and not isinstance(folder, dict):
                        self._refuse("returned invalid folder metadata", "list sources", target)
                    count = folder.get("childCount") if strict else None
                    if strict and "childCount" in folder and type(count) is not int:
                        self._refuse("returned an invalid child count", "list sources", target)
                    _walk(*child_parts, expected=count)
                elif strict:
                    modified = child.get("lastModifiedDateTime")
                    size = child.get("size")
                    if type(size) is not int or size < 0 or not isinstance(modified, str):
                        self._refuse("returned incomplete file metadata", "list sources", target)
                    try:
                        timestamp = datetime.fromisoformat(modified)
                    except ValueError:
                        self._refuse("returned an invalid modified time", "list sources", target)
                    if timestamp.tzinfo is None:
                        self._refuse(
                            "returned a modified time without a zone", "list sources", target
                        )
                    entry = {"path": "/".join(child_parts), "size": size, "modified_at": modified}
                    for field in ("id", "eTag"):
                        if field in child:
                            value = child[field]
                            if not isinstance(value, str) or not value.strip() or value == "*":
                                self._refuse(
                                    "returned invalid file identity", "list sources", target
                                )
                            entry[field] = value
                    entries.append(entry)
                else:
                    entries.append(
                        {"path": "/".join(child_parts), "size": int(child.get("size", 0))}
                    )

        with _source_request("list sources", vault_id):
            _walk()
        return sorted(entries, key=lambda e: e["path"])

    def recycle_source(self, vault_id: str, source_path: str, version: str) -> None:
        """Graph's conditional driveItem deletion sends the named version to recycling."""
        target = f"{vault_id}/{source_path}"
        with _source_request("recycle source", target):
            response = self._request(
                "DELETE",
                self._item_url(vault_id, *source_path.split("/")),
                headers={"If-Match": version},
                follow_redirects=False,
                retry=False,
            )
        if response.status_code != 204:
            # Only a failed precondition proves the requested version was
            # refused. A gateway failure or a 202 may still have an effect.
            self._fail(
                response, "recycle source", target, removal_refused=response.status_code == 412
            )

    def write_archive(self, archive_path: str, data: bytes) -> None:
        """Create or replace bytes at a drive-root-relative path (outside root_path).

        Used by the teardown snapshot to write a schema dump + manifest to a
        ``_teardown_archives/...`` folder that is a sibling of the vault tree, so the
        archive survives the vault-folder delete. The direct create-or-replace
        upload fails closed on a Graph error.
        """
        resp = self._request(
            "PUT",
            self._drive_content_url(*archive_path.split("/")),
            content=data,
            headers={"Content-Type": "application/octet-stream"},
        )
        if resp.status_code >= 400:
            self._fail(resp, "write archive", archive_path)

    # -- source-byte operations --------------------------------------------
    #
    # A retained source lives at ``<root>/<vault_id>/<vault-relative path>`` in
    # the same site/drive; the vault-relative path (e.g. ``imports/x.md``) is
    # split into Graph path segments for retained-source operations.

    def source_item(self, vault_id: str, source_path: str) -> dict | None:
        """Return a retained source's item metadata, or ``None`` when absent.

        A metadata read, not a content download, so ``source_exists`` resolves
        without pulling the bytes. Its ``size`` is not that of the content: the
        library may leave it at zero or out of date until the file is read.
        """
        target = f"{vault_id}/{source_path}"
        with _source_request("stat source", target):
            resp = self._request("GET", self._item_url(vault_id, *source_path.split("/")))
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            self._fail(resp, "stat source", target, reading=True)
        try:
            item = resp.json()
        except ValueError:
            item = None
        if not isinstance(item, dict):
            raise SourceStoreRefusalError(
                "the document store returned item metadata that is not an object",
                operation="stat source",
                target=target,
                retryable=True,
            )
        return item

    def read_source_bytes(self, vault_id: str, source_path: str) -> bytes:
        """Return a retained source's bytes (a content download)."""
        target = f"{vault_id}/{source_path}"
        with _source_request("read source", target):
            resp = self._request("GET", self._content_url(vault_id, *source_path.split("/")))
        self._require_content(resp, "read source", target)
        return resp.content

    def upload_source(
        self,
        vault_id: str,
        source_path: str,
        source_file: Path,
        *,
        new: bool = False,
        created: Callable[[str], None] | None = None,
    ) -> bool:
        """Create or replace a retained source's bytes, streamed from ``source_file``.

        With ``new`` the store is asked to create the item and never to replace
        one, and the answer is False when something already has the name. The
        item's own metadata settles that, not the status the store refused with.
        A store that does not take the condition is sent the file without it,
        once the name has been seen to be free.

        The file is never held whole. At or below the session threshold it is
        one ``PUT`` to the content endpoint with the file as a fixed-length
        streamed body (Graph's simple upload); above it, an upload session: the
        item is replaced through sequential fragment ``PUT``s to the session's
        ``uploadUrl``, each carrying its ``Content-Range`` and no bearer (the
        URL is pre-authenticated, and Graph refuses a bearer on it). A fragment
        the store refuses cancels the session and fails closed, so no
        half-uploaded temporary lingers until the store expires it. Either way
        the Graph item changes atomically server-side on completion, so no
        temp-and-rename emulation is needed.
        """
        size = source_file.stat().st_size
        send = (
            self._upload_through_session
            if size > _UPLOAD_SESSION_THRESHOLD_BYTES
            else self._upload_in_one_request
        )
        with _source_request("write source", f"{vault_id}/{source_path}"):
            if not new:
                send(vault_id, source_path, source_file, size, "replace")
                return True
            try:
                response = send(vault_id, source_path, source_file, size, "fail")
            except SourceStoreRefusalError as refusal:
                if refusal.status not in _CONDITION_STATUSES:
                    raise
                if self.source_item(vault_id, source_path) is not None:
                    return False
                if refusal.status != 400:
                    raise
                logger.warning(
                    "the document store did not take a create-only upload; sending %s "
                    "without the condition",
                    source_path,
                )
                response = send(vault_id, source_path, source_file, size, "replace")
            item = _reply_item(response)
            if created is not None and response.status_code == 201:
                version = item.get("eTag")
                if isinstance(version, str) and version and version != "*":
                    created(version)
                else:
                    logger.warning("No creation version for %s/%s", vault_id, source_path)
            _count_upload_hash(item, source_path, source_file)
        return True

    def _upload_in_one_request(
        self, vault_id: str, source_path: str, source_file: Path, size: int, conflict: str
    ) -> httpx.Response:
        """Write a retained source with one ``PUT``, retried once when throttled."""
        target = f"{vault_id}/{source_path}"
        # The retry is local rather than through ``_request`` because the body
        # is a generator: a retry must open the file again, not replay a stream
        # the first attempt already consumed. ``Content-Length`` is set
        # explicitly so the streamed body goes up fixed-length rather than
        # chunked, which the simple upload does not accept.
        url = self._content_url(vault_id, *source_path.split("/"))
        if conflict != "replace":
            url = f"{url}?@microsoft.graph.conflictBehavior={conflict}"
        for attempt in range(2):
            headers = {
                "Authorization": f"Bearer {self._token_provider()}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            }
            resp = self._http.request(
                "PUT", url, headers=headers, content=_file_range(source_file, 0, size)
            )
            if attempt == 0 and self._retry_after(resp):
                continue
            if resp.status_code >= 400:
                self._fail(resp, "write source", target)
            return resp
        raise RuntimeError("upload retry loop produced no response")

    def _upload_through_session(
        self, vault_id: str, source_path: str, source_file: Path, size: int, conflict: str
    ) -> httpx.Response:
        """Write a retained source through an upload session, fragment by fragment."""
        target = f"{vault_id}/{source_path}"
        resp = self._request(
            "POST",
            f"{self._item_url(vault_id, *source_path.split('/'))}:/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": conflict}},
        )
        if resp.status_code >= 400:
            self._fail(resp, "write source", target)
        # A session the store created but did not address is a refusal, not a
        # crash: read the reply defensively rather than indexing it, so a 2xx
        # that carries no ``uploadUrl`` (or no JSON at all) reaches the caller
        # as the store's failure to open a session instead of a ``KeyError``
        # naming a dictionary key the caller has no way to interpret.
        try:
            upload_url = resp.json()["uploadUrl"]
        except ValueError, KeyError, TypeError:
            self._refuse(
                "accepted the upload session request and returned no uploadUrl.",
                "write source",
                target,
            )
        try:
            for start in range(0, size, _UPLOAD_FRAGMENT_BYTES):
                end = min(start + _UPLOAD_FRAGMENT_BYTES, size)
                resp = self._put_fragment(upload_url, source_file, start, end, size)
                if resp.status_code >= 400:
                    self._fail(resp, "write source", target, in_session=True)
                # 202 means the store is waiting for more; 200/201 means it has
                # committed the item. Each is an error at the other position:
                # a commit before the last fragment means the store now holds
                # something that is not the file.
                completed = resp.status_code in (200, 201)
                if completed and end < size:
                    self._refuse(
                        f"completed the upload session early, after {end} of {size} bytes.",
                        "write source",
                        target,
                    )
                if not completed and end == size:
                    self._refuse(
                        f"did not complete the upload session after the final "
                        f"fragment ({size} bytes): {resp.status_code}.",
                        "write source",
                        target,
                    )
            return resp
        except BaseException:
            self._cancel_upload_session(upload_url)
            raise

    def _put_fragment(
        self, upload_url: str, source_file: Path, start: int, end: int, size: int
    ) -> httpx.Response:
        """PUT bytes ``[start, end)`` of the file to the session, with one throttle retry.

        No bearer: the session URL is pre-authenticated and Graph answers an
        ``Authorization`` header on it with 401. The retry re-sends the same
        range from a fresh read of the file.
        """
        headers = {
            "Content-Length": str(end - start),
            "Content-Range": f"bytes {start}-{end - 1}/{size}",
        }
        for attempt in range(2):
            resp = self._http.request(
                "PUT",
                upload_url,
                headers=headers,
                content=_file_range(source_file, start, end - start),
            )
            if attempt == 0 and self._retry_after(resp):
                continue
            return resp
        # ``range(2)`` is non-empty, so the loop always returns on the second
        # attempt; this line is unreachable and only satisfies the type checker.
        raise RuntimeError("vault-source Graph fragment retry loop produced no response")

    def _cancel_upload_session(self, upload_url: str) -> None:
        """Best-effort ``DELETE`` of an abandoned session.

        The store expires an abandoned session on its own, so a cancel that
        fails is not worth reporting -- and must not mask the error that
        prompted it.
        """
        with contextlib.suppress(httpx.HTTPError):
            self._http.request("DELETE", upload_url)

    def hash_source_bytes(self, vault_id: str, source_path: str) -> str:
        """Stream a retained source and return its canonical ``sha256:<hex>``.

        Streams the content so a large source is never loaded whole into memory
        to compute its digest, mirroring the filesystem binding's chunked hash.
        Carries the same single throttle/transient retry as the other ops.
        """
        url = self._content_url(vault_id, *source_path.split("/"))
        target = f"{vault_id}/{source_path}"
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self._token_provider()}"}
            with (
                _source_request("hash source", target),
                self._http.stream("GET", url, headers=headers) as resp,
            ):
                if attempt == 0 and self._retry_after(resp):
                    continue
                self._require_content(resp, "hash source", target)
                digest = hashlib.sha256()
                for chunk in resp.iter_bytes(_HASH_CHUNK_BYTES):
                    digest.update(chunk)
                return f"sha256:{digest.hexdigest()}"
        # ``range(2)`` is non-empty, so the loop always returns on the second
        # attempt; this line is unreachable and only satisfies the type checker.
        raise RuntimeError("vault-source Graph hash retry loop produced no response")

    def stream_source_bytes(self, vault_id: str, source_path: str) -> Iterator[bytes]:
        """Yield a retained source's bytes in bounded chunks (a streamed download).

        The delivery counterpart of ``hash_source_bytes``'s streamed read: the
        content is never loaded whole into memory. Carries the same single
        throttle/transient retry, applied only before the first chunk has
        flowed -- once bytes have been yielded a retry would corrupt the
        delivery. Closing the iterator early unwinds the streaming context and
        releases the response.
        """
        url = self._content_url(vault_id, *source_path.split("/"))
        target = f"{vault_id}/{source_path}"
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self._token_provider()}"}
            with (
                _source_request("stream source", target),
                self._http.stream("GET", url, headers=headers) as resp,
            ):
                if attempt == 0 and self._retry_after(resp):
                    continue
                self._require_content(resp, "stream source", target)
                yield from resp.iter_bytes(_SOURCE_CHUNK_BYTES)
                return

    def open_source_bytes(self, vault_id: str, source_path: str) -> OpenedSource:
        """Open a retained source's content reply and measure it.

        The size is the reply's own ``Content-Length``, which is asked for by
        declining any encoding. A reply that does not state it is first copied to
        an unnamed temporary file, and the copy is counted and delivered. Every
        failure up to that point is refused here, before anything is delivered.
        Carries the same single throttle/transient retry as the other reads.
        """
        url = self._content_url(vault_id, *source_path.split("/"))
        operation, target = "stream source", f"{vault_id}/{source_path}"
        for attempt in range(2):
            headers = {
                "Authorization": f"Bearer {self._token_provider()}",
                "Accept-Encoding": "identity",
            }
            with _source_request(operation, target), contextlib.ExitStack() as held:
                resp = held.enter_context(self._http.stream("GET", url, headers=headers))
                if attempt == 0 and self._retry_after(resp):
                    continue
                self._require_content(resp, operation, target)
                size = _declared_size(resp)
                if size is None:
                    return self._counted_copy(resp, operation, target)

                def chunks() -> Iterator[bytes]:
                    with _source_request(operation, target):
                        yield from resp.iter_bytes(_SOURCE_CHUNK_BYTES)

                return OpenedSource(size, chunks(), held.pop_all().close)
        # ``range(2)`` is non-empty, so the loop always returns on the second
        # attempt; this line is unreachable and only satisfies the type checker.
        raise RuntimeError("vault-source Graph open retry loop produced no response")

    def _counted_copy(self, resp: httpx.Response, operation: str, target: str) -> OpenedSource:
        """Copy a reply's content to a temporary file and open that instead."""
        try:
            with contextlib.ExitStack() as held:
                copy = held.enter_context(tempfile.TemporaryFile())
                size = 0
                for chunk in resp.iter_bytes(_SOURCE_CHUNK_BYTES):
                    copy.write(chunk)
                    size += len(chunk)
                copy.seek(0)
                chunks = iter(lambda: copy.read(_SOURCE_CHUNK_BYTES), b"")
                return OpenedSource(size, chunks, held.pop_all().close)
        except OSError as exc:
            raise SourceStoreRefusalError(
                f"the content of {target!r} could not be copied to be counted: {exc}",
                operation=operation,
                target=target,
                retryable=True,
            ) from exc

    def source_download_url(self, vault_id: str, source_path: str) -> str | None:
        """Return a retained source's short-lived pre-authenticated download URL.

        Reads the driveItem's ``@microsoft.graph.downloadUrl`` annotation -- a
        pre-authenticated, time-limited URL Graph returns on an item metadata GET,
        fetchable without an ``Authorization`` header. Returns ``None`` when the
        source is absent (no item), so a caller can distinguish "not retained" from
        a real URL. A metadata read, not a content download: the bytes are never
        pulled through this process.
        """
        item = self.source_item(vault_id, source_path)
        if item is None:
            return None
        return item.get("@microsoft.graph.downloadUrl")


def build_sharepoint_graph_client(
    config: StackDocumentStoreConfig,
    *,
    managed_identity: bool = True,
) -> SharePointGraphClient:
    """Build the Graph client over the workload's managed-identity credential.

    Defers the ``azure-identity`` import to call time so a process that never
    selects the document store never loads the Azure SDK. ``DefaultAzureCredential``
    resolves the user-assigned managed identity from ``AZURE_CLIENT_ID`` in the
    container environment; the same credential resolves a developer identity (az
    login / environment) when the document store is exercised from the local
    profile (CAS-ADR-043's co-variation test). ``managed_identity`` is accepted
    for parity with the storage binding's selector; the credential resolution is
    identical either way, so it does not branch behavior.

    Construction performs no network call -- the bearer token is minted lazily on
    the first Graph request -- so the client builds offline; only an actual
    operation against an unreachable tenant fails.
    """
    from azure.core.exceptions import AzureError
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()
    scope = config.graph_scope

    def token_provider() -> str:
        try:
            return credential.get_token(scope).token
        except AzureError as exc:
            raise SourceStoreRefusalError(
                f"no credential for the document store: {type(exc).__name__}",
                operation="authenticate",
                target=scope,
                retryable=True,
            ) from exc

    # follow_redirects is required, not cosmetic: Graph answers a content GET on a
    # '.../:/content' endpoint with a 302 to a short-lived download URL, so a client
    # that did not follow redirects would read the empty-bodied 302 for every config
    # and source download.
    return SharePointGraphClient(
        site_id=config.site_id,
        drive_id=config.drive_id,
        root_path=config.root_path,
        token_provider=token_provider,
        http_client=httpx.Client(timeout=30.0, follow_redirects=True),
    )
