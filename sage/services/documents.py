"""Document content delivery and local-open operations.

Owns the work behind two endpoints:
- POST /documents/{document_id}/open -- open a copy of the source file via the host OS opener.
- GET /documents/{document_id} -- return document metadata, optionally with
  base64-inlined content (BH-116-BH-119) or written to a caller-supplied path
  (BH-125-BH-128).
"""

import asyncio
import base64
import hashlib
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sage.adapters.interfaces import GraphStore
from sage.api.errors import (
    BinaryContentRefusedError,
    ContentDeliveryConflictError,
    ContentFileMissingError,
    ContentTooLargeError,
    DocumentNotFoundError,
    DownloadUrlNotAvailableError,
    LocalOpenNotAvailableError,
    OpenExtensionNotAllowedError,
    WritePathExistsError,
    WritePathInvalidError,
)
from sage.config import VaultConfig
from sage.models.enums import BINARY_CONTAINER_SOURCE_TYPES, MEDIA_SOURCE_TYPES
from sage.models.schemas import (
    Document,
    DocumentDownloadUrlResponse,
    DocumentWithContent,
    DownloadRecipe,
    OpenDocumentResponse,
    ReadMeta,
)
from sage.services.caller_paths import (
    validate_caller_write_path_shape,
    validate_write_to_path,
)
from sage.services.deprecations import with_coverage_warnings
from sage.services.read_diagnostics import build_not_found_detail
from sage.services.source_io import open_source_work, run_source_work
from sage.source_adapters.registry import openable_source_extensions
from sage.vault_source_binding import OpenedSource, SupportsSourceDownloadUrl, VaultSourceStore

DEFAULT_MAX_INLINE_CONTENT_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class SourceContentDelivery:
    """One streamed source delivery: response metadata plus the opened source.

    A transport-neutral carrier the router turns into a streaming response.
    ``source`` states the size of the content it yields, and whoever takes the
    delivery closes it. Deliberately a plain dataclass: it is never serialized
    as a response body.
    """

    filename: str
    media_type: str
    source: OpenedSource


def _copy_for_opening(file_path: Path) -> Path | None:
    """Copy a retained source file into a new private directory, read-only.

    Returns the copy's path, or ``None`` when the source itself is gone. Any
    failure removes the directory first, so nothing is left behind.
    """
    directory = Path(tempfile.mkdtemp(prefix="sage-open-"))
    copy = directory / file_path.name
    try:
        try:
            shutil.copyfile(file_path, copy)
        except FileNotFoundError:
            shutil.rmtree(directory, ignore_errors=True)
            return None
        copy.chmod(0o444)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return copy


def _max_inline_content_bytes() -> int:
    raw = os.environ.get("SAGE_MAX_INLINE_CONTENT_BYTES")
    if raw is None:
        return DEFAULT_MAX_INLINE_CONTENT_BYTES
    return int(raw)


def _media_type_of(doc: Document) -> str:
    """The media type a media recording is declared and delivered under.

    The adapter's declared type when it recorded one, else the type the
    stored filename implies, else the generic octet stream.
    """
    if doc.media_properties is not None:
        return doc.media_properties.media_type
    return mimetypes.guess_type(Path(doc.source_path).name)[0] or "application/octet-stream"


def _attach_inline_content(
    response: DocumentWithContent,
    doc: Document,
    vault_id: str,
    storage_root: Path,
    store: VaultSourceStore,
) -> None:
    """Populate `content` (base64) and `content_size` from the vault file.

    Reads the retained source through the vault-source store so delivery is
    binding-agnostic (CAS-ADR-043). The opened content's size is checked before
    the bytes are read, so an oversize source is rejected without loading it,
    and the bytes are checked again once read.

    Raises ContentFileMissingError or ContentTooLargeError on failure.
    """
    if not store.source_exists(vault_id, storage_root, doc.source_path):
        raise ContentFileMissingError(doc.id, doc.source_path)

    ceiling = _max_inline_content_bytes()
    with store.open_source(vault_id, storage_root, doc.source_path) as source:
        if source.size > ceiling:
            raise ContentTooLargeError(doc.id, source.size, ceiling)
        data = b"".join(source)
    if len(data) > ceiling:
        raise ContentTooLargeError(doc.id, len(data), ceiling)
    response.content = base64.b64encode(data).decode("ascii")
    response.content_size = len(data)


def _deliver_to_path(
    response: DocumentWithContent,
    doc: Document,
    vault_id: str,
    storage_root: Path,
    write_to_path: str,
    store: VaultSourceStore,
) -> None:
    """Copy the vault file to `write_to_path` and populate delivery fields.

    Streams the retained source through the vault-source store (CAS-ADR-043)
    to the caller-specified local path, so no hop holds the whole file and
    the delivery is not bounded by the inline-content ceiling.

    The path arrived already validated: the caller settles it before the
    document is fetched, so a malformed one is answered as the argument error
    it is rather than as a fact about the document.

    Raises WritePathExistsError, WritePathInvalidError, or ContentFileMissingError
    on failure.
    """
    target = Path(write_to_path)

    if not store.source_exists(vault_id, storage_root, doc.source_path):
        raise ContentFileMissingError(doc.id, doc.source_path)

    digest = hashlib.sha256()
    size = 0
    # The exclusive-create mode is what actually enforces the
    # target-must-not-exist contract: the document fetch and the store's own
    # reads sit between the caller's check and this write, and a plain "wb"
    # would silently truncate a file that appeared in the window. The earlier
    # check stays as the fast refusal, so a caller naming an occupied path
    # still pays no read.
    try:
        out = target.open("xb")
    except FileExistsError:
        # Opened outside the cleanup block below on purpose: a file this
        # delivery did not create is not this delivery's to remove.
        raise WritePathExistsError(write_to_path) from None
    except OSError as exc:
        raise WritePathInvalidError(write_to_path, str(exc)) from None
    try:
        with out:
            for chunk in store.iter_source(vault_id, storage_root, doc.source_path):
                out.write(chunk)
                digest.update(chunk)
                size += len(chunk)
    except BaseException:
        # Remove the partial target so a retry does not trip the
        # target-must-not-exist check on a file this delivery created.
        target.unlink(missing_ok=True)
        raise

    response.written_to = str(target)
    response.content_size = size
    # Canonicalize to the Sha256Str shape (`sha256:` + 64 hex).
    # DocumentWithContent.content_hash is typed; hashlib emits raw hex.
    response.content_hash = f"sha256:{digest.hexdigest()}"


class DocumentsService:
    def __init__(self, graph_store: GraphStore, config: VaultConfig) -> None:
        self._store = graph_store
        self._config = config

    async def open_document_locally(self, document_id: str) -> OpenDocumentResponse:
        """Open a read-only copy of the source file using the local OS file association.

        The application is given a temporary copy, never the retained file's
        own path, so nothing it saves can change what the vault holds. The copy
        cannot be removed here, because the application is still reading it; it
        is left to the operating system's temporary-file cleanup.

        A local-profile convenience: invokes the host OS opener
        (open/xdg-open/startfile) fire-and-forget. It is meaningful only when the
        browser and SAGE share a machine, so it is gated to the local profile --
        under the cloud profile SAGE is a headless container and the opener is
        refused with a structured 501; a caller delivers the document to the
        browser through a download URL instead (CAS-ADR-043).
        """
        from sage.mcp_init import get_stack_config

        if get_stack_config().profile == "cloud":
            raise LocalOpenNotAvailableError()

        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(
                document_id, await build_not_found_detail(self._store, document_id)
            )

        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        file_path = storage_root / doc.source_path
        if not file_path.exists():
            raise ContentFileMissingError(doc.id, doc.source_path)
        # The opener runs whatever the OS associates with the file; only the
        # non-media formats a source adapter reads are handed to it.
        if file_path.suffix.lower() not in openable_source_extensions():
            raise OpenExtensionNotAllowedError(file_path.suffix)

        copy = await asyncio.to_thread(_copy_for_opening, file_path)
        if copy is None:
            raise ContentFileMissingError(doc.id, doc.source_path)

        platform = sys.platform
        if platform == "darwin":
            subprocess.Popen(["open", str(copy)])  # noqa: S603,S607 -- hardcoded macOS opener; the copy's file name is registry-validated
        elif platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(copy)])  # noqa: S603,S607 -- hardcoded XDG opener; the copy's file name is registry-validated
        elif platform == "win32":
            os.startfile(str(copy))  # type: ignore[attr-defined] # noqa: S606 -- Windows shell-execute equivalent of the POSIX openers above
        else:
            subprocess.Popen(["xdg-open", str(copy)])  # noqa: S603,S607 -- hardcoded XDG opener fallback; the copy's file name is registry-validated

        return OpenDocumentResponse(opened=True, path=str(copy))

    async def get_document_with_content(
        self,
        document_id: str,
        include_content: bool,
        write_to_path: str | None,
    ) -> DocumentWithContent | DownloadRecipe:
        """Return a document, optionally with content inlined or written to disk.

        When ``write_to_path`` names a caller-local path the server cannot
        write, the return value is a download recipe instead of a document.
        """
        if include_content and write_to_path:
            raise ContentDeliveryConflictError()

        # write_to_path names a path on the *caller's* machine. When the
        # server cannot see it, return a download recipe rather than writing
        # the bytes to the container's own tree; inline delivery
        # (include_content) is unaffected. The recipe promises the exact size
        # and digest of the retained source, read through the active
        # vault-source store so the promise is binding-agnostic (CAS-ADR-043).
        if write_to_path:
            from sage.mcp_init import (
                caller_local_filesystem_reachable,
                get_stack_config,
                resolve_stack_vault_source_store,
            )

            # A malformed write_to_path is an argument error, so it is settled
            # before any read: validating after the fetch would answer the same
            # call differently depending on whether the document happened to
            # exist, reporting document_not_found where the argument was the
            # problem. Each arm validates what it can answer for, and the two
            # arms do not answer for the same machine -- so the shape check
            # differs between them rather than merely being a prefix of the
            # local one.
            if not caller_local_filesystem_reachable():
                from sage.services.transfer import mint_download_recipe_for_source

                validate_caller_write_path_shape(write_to_path)
                doc = await self._store.get_document(document_id)
                if doc is None:
                    raise DocumentNotFoundError(
                        document_id, await build_not_found_detail(self._store, document_id)
                    )
                storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
                store = resolve_stack_vault_source_store(get_stack_config())
                vault_id = self._config.vault.id

                # The recipe promises a digest and a size, both taken in one
                # read of the content. A refusal there is the store declining,
                # not a document that has gone missing, so it reaches the caller
                # as the typed refusal rather than a bare internal error.
                def describe() -> tuple[str, int]:
                    if not store.source_exists(vault_id, storage_root, doc.source_path):
                        raise ContentFileMissingError(doc.id, doc.source_path)
                    digest, size = hashlib.sha256(), 0
                    for chunk in store.iter_source(vault_id, storage_root, doc.source_path):
                        digest.update(chunk)
                        size += len(chunk)
                    return f"sha256:{digest.hexdigest()}", size

                content_hash, content_size = await run_source_work(describe)
                built = mint_download_recipe_for_source(
                    vault_id,
                    document_id=doc.id,
                    source_path=doc.source_path,
                    content_hash=content_hash,
                    content_size=content_size,
                    write_to_path=write_to_path,
                    processing_coverage=doc.processing_coverage,
                )
                return with_coverage_warnings("get_document", built)

            validate_write_to_path(write_to_path)

        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(
                document_id, await build_not_found_detail(self._store, document_id)
            )

        # Body-form discipline (CAS-ADR-039): a binary-container source holds
        # raw package bytes, not scannable text. Refuse to inline those bytes
        # before any file I/O so a caller cannot scan a container as text and
        # read a false-clean result; the extracted text lives in the
        # projection, so direct the caller to read_projection.
        is_binary = doc.source_type in BINARY_CONTAINER_SOURCE_TYPES
        is_media = doc.source_type in MEDIA_SOURCE_TYPES
        if include_content and is_binary:
            raise BinaryContentRefusedError(document_id, doc.source_type)

        # Keep the typed coverage. Its served form omits stored identity fields.
        response = DocumentWithContent(
            **{name: getattr(doc, name) for name in Document.model_fields}
        )
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()

        if include_content or write_to_path:
            # Deliver the retained source through the active profile's
            # vault-source store so delivery is binding-agnostic (CAS-ADR-043).
            from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

            store = resolve_stack_vault_source_store(get_stack_config())
            vault_id = self._config.vault.id
            if include_content:
                await run_source_work(
                    lambda: _attach_inline_content(response, doc, vault_id, storage_root, store)
                )
            else:
                await run_source_work(
                    lambda: _deliver_to_path(
                        response, doc, vault_id, storage_root, write_to_path, store
                    )
                )

        # Self-describing read markers (CAS-ADR-039). The content body is the
        # inlined bytes; write-to-path delivery and the default request both
        # leave `content` null, so body_length is reported only for inline.
        response.read_meta = ReadMeta(
            success=True,
            body_present=response.content is not None,
            body_length=response.content_size if response.content is not None else None,
        ).stamped(self._config.fingerprint())
        # Positive body-form signal on every delivered response. A
        # binary-container source only reaches here when content was not
        # requested (the refusal above gates include_content); a default or
        # write-to-path read of a binary source still declares its form. A
        # media recording's bytes are its content, so it is delivered like
        # text and declared with its media type (CAS-ADR-061).
        if is_media:
            response.body_form = "media"
            response.media_type = _media_type_of(doc)
        else:
            response.body_form = "binary" if is_binary else "text"

        return with_coverage_warnings("get_document", response)

    async def get_document_content(self, document_id: str) -> SourceContentDelivery:
        """Stream a document's retained source bytes for raw delivery.

        The binding-agnostic browser-delivery path: the bytes come chunked from
        the active vault-source store's streaming read (CAS-ADR-043), so no hop
        holds the whole file. The inline-content size ceiling does not apply --
        it bounds the cost of base64-inlining into a JSON body, and a streamed
        delivery has no such cost. Binary-container sources are served raw with
        their correct media type: the CAS-ADR-039 refusal guards text-scanning
        of container bytes inlined into JSON, and this raw byte channel is the
        sanctioned alternative, matching the download-url path.

        The source is opened here and its size is that of the content opened,
        so a source that is absent or refused reaches the caller as a
        structured error envelope before any bytes flow. The chunks are pulled
        by the response, after the headers are out, so a store refusal raised on
        a pull ends the body mid-stream instead; the promised Content-Length is
        what tells a caller the delivery was cut short. The caller closes the
        delivery's source.
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(
                document_id, await build_not_found_detail(self._store, document_id)
            )
        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        store = resolve_stack_vault_source_store(get_stack_config())
        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        vault_id = self._config.vault.id

        def open_source() -> OpenedSource:
            if not store.source_exists(vault_id, storage_root, doc.source_path):
                raise ContentFileMissingError(doc.id, doc.source_path)
            return store.open_source(vault_id, storage_root, doc.source_path)

        filename = Path(doc.source_path).name
        if doc.source_type in MEDIA_SOURCE_TYPES:
            media_type = _media_type_of(doc)
        else:
            media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return SourceContentDelivery(
            filename=filename,
            media_type=media_type,
            source=await open_source_work(open_source),
        )

    async def get_document_download_url(self, document_id: str) -> DocumentDownloadUrlResponse:
        """Mint a short-lived download URL for a cloud-resident document's source.

        The browser-delivery path for the cloud profile: the active vault-source
        binding issues a pre-authenticated URL the browser fetches directly from
        the backing store, so the bytes never transit SAGE (CAS-ADR-043). Only a
        binding that supports the capability can answer; the filesystem binding
        cannot, and the request is refused with a structured 501.
        """
        doc = await self._store.get_document(document_id)
        if doc is None:
            raise DocumentNotFoundError(
                document_id, await build_not_found_detail(self._store, document_id)
            )

        from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

        store = resolve_stack_vault_source_store(get_stack_config())
        if not isinstance(store, SupportsSourceDownloadUrl):
            raise DownloadUrlNotAvailableError(document_id)

        storage_root = Path(self._config.vault.storage_root).expanduser().resolve()
        vault_id = self._config.vault.id

        # A store that declines is a different fact from a binding that
        # cannot mint a URL at all, and the caller is owed the distinction.
        def mint() -> str | None:
            if not store.source_exists(vault_id, storage_root, doc.source_path):
                raise ContentFileMissingError(doc.id, doc.source_path)
            return store.download_url(vault_id, storage_root, doc.source_path)

        url = await run_source_work(mint)
        if url is None:
            raise DownloadUrlNotAvailableError(document_id)

        built = DocumentDownloadUrlResponse(
            download_url=url, processing_coverage=doc.processing_coverage
        )
        return with_coverage_warnings("get_document_download_url", built)
