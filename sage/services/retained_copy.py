"""Identify retained Office packages across store-maintained metadata rewrites."""

import hashlib
import json
import logging
import re
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import iterparse

from sage.adapters.interfaces import GraphStore
from sage.models.schemas import Document
from sage.services.source_io import run_source_work
from sage.source_adapters.base import SourceBytes, check_zip_package

log = logging.getLogger(__name__)
_NAMESPACES = {
    "http://schemas.microsoft.com/office/2006/metadata/contentType",
    "http://schemas.microsoft.com/office/2006/metadata/properties",
    "http://schemas.microsoft.com/sharepoint/v3/contenttype/forms",
}
OFFICE = {"docx", "xlsx", "pptx"}


def _maintained(archive: ZipFile, name: str) -> bool:
    with archive.open(name) as stream:
        try:
            _, root = next(iterparse(stream, events=("start",)))
        except ValueError, SyntaxError, StopIteration, LookupError:
            return False
        namespace, _, _ = root.tag.partition("}")
        return namespace.startswith("{") and namespace[1:] in _NAMESPACES


def package_fingerprint(path: Path | SourceBytes) -> str | None:
    return inspect_package(path)[0]


def _has_trailing_bytes(path: Path | SourceBytes) -> bool:
    """Look beyond the ZIP reader's search window only on malformed archives."""
    with path.open("rb") if isinstance(path, Path) else nullcontext(path) as stream:
        size = stream.seek(0, 2)
        pos = size
        while pos:
            start = max(0, pos - 65536)
            stream.seek(start)
            block = stream.read(pos - start + 21)
            pos = start
            for match in re.finditer(rb"PK\x05\x06", block):
                end = block[match.start() : match.start() + 22]
                if (
                    len(end) != 22
                    or start + match.start() + 22 + int.from_bytes(end[20:], "little") >= size
                ):
                    continue
                offset = start + match.start() - int.from_bytes(end[12:16], "little")
                if offset >= 0:
                    stream.seek(offset)
                    if stream.read(4) == b"PK\x01\x02":
                        return True
    return False


def inspect_package(path: Path | SourceBytes) -> tuple[str | None, str | None]:
    """Return the package fingerprint or the reason for hash-only comparison."""
    comments = []
    named = []
    items = []
    try:
        check_zip_package(path)
        with ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                return None, "duplicate package member"
            if not names:
                return None, "empty package"
            if min(info.header_offset for info in archive.infolist()) != 0:
                return None, "bytes before first ZIP entry"
            # Read only the fixed end record and maximum possible declared comment.
            stream = archive.fp
            size = stream.seek(0, 2)
            stream.seek(max(0, size - 22 - 65535))
            tail = stream.read()
            end = tail.rfind(b"PK\x05\x06")
            if end < 0 or end + 22 + int.from_bytes(tail[end + 20 : end + 22], "little") != len(
                tail
            ):
                return None, "bytes after ZIP end record or invalid comment length"
            comment = archive.comment.hex()
            for name in names:
                if note := archive.getinfo(name).comment:
                    comments.append((name, note.hex()))
                with archive.open(name) as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if name.startswith("[trash]/") or re.fullmatch(
                    r"customXml/(?:itemProps[0-9]+\.xml|_rels/item[0-9]+\.xml\.rels)", name
                ):
                    continue
                if re.fullmatch(r"customXml/item[0-9]+\.xml", name):
                    if not _maintained(archive, name):
                        items.append(digest)
                else:
                    named.append((name, digest))
    except BadZipFile:
        try:
            if _has_trailing_bytes(path):
                return None, "bytes after ZIP end record"
        except OSError:
            pass
        return None, "unreadable package"
    except Exception:
        log.warning("Office fingerprint unavailable", exc_info=True)
        return None, "unreadable package"
    payload = json.dumps(
        [1, sorted(named), sorted(items), comment, sorted(comments)], separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest(), None


def expected(document: Document) -> str:
    return document.stored_content_hash or document.source_content_hash


def holds_retained_copy(
    document: Document,
    observed_hash: str,
    entry: dict | None,
    fingerprint: Callable[[], str | None],
) -> bool:
    recorded = expected(document)
    if observed_hash == recorded:
        return True
    return bool(
        document.source_type in OFFICE
        and entry
        and entry.get("stored_hash") == recorded
        and entry.get("fingerprint")
        and entry["fingerprint"] == fingerprint()
    )


async def evidence(store: GraphStore, local: bool, doc: Document | None) -> dict | None:
    if local or doc is None or doc.source_type not in OFFICE:
        return None
    return await store.retained_package(doc.id)


def compute(path: Path | SourceBytes) -> str | None:
    try:
        return package_fingerprint(path)
    except Exception:
        log.warning("Could not compute Office fingerprint", exc_info=True)
        return None


async def record(store: GraphStore, document_id: str, digest: str, fingerprint: str | None) -> None:
    if not fingerprint:
        log.warning("No Office fingerprint recorded for %s", document_id)
        return
    try:
        if not await store.record_retained_package(
            document_id, {"stored_hash": digest, "fingerprint": fingerprint}
        ):
            log.warning("Document changed before recording fingerprint for %s", document_id)
    except Exception:
        log.warning("Could not record Office fingerprint for %s", document_id, exc_info=True)


async def refresh(
    store: GraphStore, doc: Document, digest: str, fetch: Callable[[], bytes]
) -> None:
    """Only baseline the exact copy returned by the write."""

    def reread() -> str | None:
        data = fetch()
        if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            return None
        return compute(SourceBytes(data, Path(doc.source_path)))

    try:
        value = await run_source_work(reread)
    except Exception:
        log.warning("Could not read back Office package for %s", doc.id, exc_info=True)
        return
    await record(store, doc.id, digest, value)
