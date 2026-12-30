"""Vault-source-store binding for the SAGE deployment profiles (CAS-ADR-043).

The vault-source store retains and serves source files. The on-box target
uses the filesystem and the managed deployment uses a tenant document store.
Vault declarations are held in PostgreSQL (CAS-ADR-064).

:func:`build_stack_vault_source_store` is the dispatch between bindings.
Mirroring the storage provisioner's dispatch contract, a test environment
override (``SAGE_TEST_VAULT_SOURCE_BACKEND``) is consulted before the config
key, so the test suite can pin the binding while the committed configuration
selects another.

This module sits in the wiring layer (alongside ``sage.storage_binding``): it
imports the stack config, and nothing below it
imports it back.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import errno
import hashlib
import logging
import os
import re
import shutil
import stat
import sys
import threading
import time
import uuid
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import ContextManager, Protocol, runtime_checkable

from sage.adapters.interfaces import source_path_key
from sage.config import SageCoreConfig, StackDocumentStoreConfig
from sage.instrumentation.performance import current_trace, span

logger = logging.getLogger(__name__)

# Read size for streamed source hashing, so a large source file is never
# loaded whole into memory to compute its digest.
_HASH_CHUNK_BYTES = 65536

# Chunk size for streamed source delivery (``open_source``, ``iter_source``). Hashing and
# delivery are separate concerns that happen to share a size today; the two
# constants keep them independently tunable.
_SOURCE_CHUNK_BYTES = 65536

# Environment override for the vault-source-backend dispatch, consulted before
# the stack config's ``vault_source_backend`` key, so the test suite can pin
# the filesystem binding process-wide while a committed cloud config selects
# the document store.
VAULT_SOURCE_BACKEND_ENV_VAR = "SAGE_TEST_VAULT_SOURCE_BACKEND"

_VALID_BACKENDS = ("filesystem", "document_store")


class VaultRootEscapeError(ValueError):
    """A filesystem target resolved outside the root it was required to stay under.

    Raised by :func:`resolve_and_assert_within_root` when a path a destructive or
    overwriting operation is about to act on does not realpath-resolve to a
    strict descendant of the root it was checked against -- the bound vault root
    for a teardown, the vault's source root for a caller-named write. A
    ``ValueError`` subclass so an existing ``except ValueError`` handler routes
    it like any other shape failure.
    """


class SourceChangedError(Exception):
    """A source no longer holds the bytes its caller hashed.

    Raised by a retention before anything is kept. The binding sits below the
    API layer, so the service translates it for a caller.
    """

    def __init__(self, hashed: str, found: str) -> None:
        super().__init__(f"the source hashed to {hashed} and then held {found}")
        self.hashed = hashed
        self.found = found


def resolve_and_assert_within_root(
    path: Path, vault_root: Path, *, display: str | None = None
) -> Path:
    """Realpath-resolve ``path`` and require it to be a strict descendant of ``vault_root``.

    The safety primitive behind every vault-teardown ``rmtree``: a vault's
    ``storage_root`` / ``brain_root`` / config path come from its
    (operator- or typo-authorable) configuration, so before any recursive delete
    each is resolved through symlinks and asserted to live *strictly under* the
    root it is checked against -- the bound vault root for a teardown
    (CAS-ADR-043's ``get_vault_root``), the vault's source root for a retained
    copy. A path that resolves outside that root -- or to the root itself, since
    removing it would destroy everything beneath -- raises
    :class:`VaultRootEscapeError` and nothing is written or deleted. Returns the
    resolved path on success so the caller removes the canonical (symlink-free)
    target. ``path`` need not exist: an already-absent target still resolves,
    keeping the teardown idempotent.

    The message is shaped for whoever will read it. Without ``display`` it is
    the operator-facing form: it names the path, its resolution, and the root
    that was checked, because a teardown's receipt and its stderr carry it
    verbatim and a fixed root would misdescribe every use but the first. With
    ``display`` -- the vault-relative spelling the caller supplied or would
    recognize -- the message names only that spelling: a write refusal reaches
    API callers verbatim through the service layer's translation, and an
    absolute server path there discloses the host's filesystem layout to
    whoever tripped it while telling them nothing they can act on.
    """
    resolved = path.expanduser().resolve()
    root = vault_root.expanduser().resolve()
    if resolved == root or root not in resolved.parents:
        if display is not None:
            raise VaultRootEscapeError(
                f"refusing to write {display!r}: it resolves outside the vault's source tree."
            )
        raise VaultRootEscapeError(
            f"refusing to operate on {path} (resolved {resolved}): it is not a "
            f"strict descendant of {root}."
        )
    return resolved


def hash_file(path: Path) -> str:
    """SHA-256 of a local file in canonical ``sha256:<hex>`` form.

    Streamed at ``_HASH_CHUNK_BYTES`` so a large file is never loaded whole into
    memory. The one implementation behind both the filesystem binding's
    ``hash_source`` and the ingestion path's at-receipt hash of a caller's file,
    so the digest a caller can compute locally and the digest SAGE records are
    produced the same way.
    """
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def normalize_vault_relative(source_path: str) -> str:
    """Collapse a vault-relative path to its plain form, refusing an escape.

    The read side is tolerant of spellings the write side is not: existence,
    hash and the integrity audit all resolve a ``.`` segment, a doubled
    separator or a trailing one, while :func:`_assert_plain_vault_relative` --
    the shape check every binding owes ``write_source`` -- accepts only the
    plain form. A record holding one of the tolerated spellings therefore names
    a path its own bytes can never be written back to. Reducing the path here,
    at the point it enters a record, is what keeps the two sides agreeing on
    what a source path is.

    ``..`` is refused rather than resolved. A caller-supplied segment that
    walks up cannot be collapsed without deciding it lands somewhere legitimate,
    and the write guard refuses it outright; resolving it here would admit
    sources that guard then declines, moving the refusal from the moment a path
    is recorded to the moment someone tries to repair it. An absolute path is
    refused for the same reason.
    """
    candidate = PurePosixPath(source_path)
    if ".." in candidate.parts or candidate.is_absolute() or Path(source_path).is_absolute():
        raise VaultRootEscapeError(
            f"refusing {source_path!r}: a vault-relative source path may not be "
            f"absolute or walk out of the vault's source tree."
        )
    return str(candidate)


def _assert_plain_vault_relative(source_path: str) -> None:
    """Require ``source_path`` to be a plain relative path inside the vault.

    The shape check every binding owes :meth:`VaultSourceStore.write_source`,
    which takes its destination from the caller rather than deriving one. An
    absolute path names somewhere outside the vault's tree outright; a ``..``
    component walks out of it. Neither is expressible as a retained source's
    path, so both are refused before any binding-specific handling.

    Shared rather than left to each binding because only one of them has a local
    tree to resolve against: the document-store binding addresses sources by
    vault id and would otherwise hand the segments to a URL builder that leaves
    ``/`` and ``..`` as they are, giving the port's containment promise no
    implementation at all on that side.
    """
    candidate = PurePosixPath(source_path)
    if candidate.is_absolute() or Path(source_path).is_absolute():
        raise VaultRootEscapeError(
            f"refusing to write {source_path!r}: a retained source's path is "
            f"vault-relative, and this one is absolute."
        )
    if ".." in candidate.parts:
        raise VaultRootEscapeError(
            f"refusing to write {source_path!r}: the path walks out of the vault's source tree."
        )


def _assert_not_symlinked(dest: Path, display: str) -> None:
    """Refuse a destination that is a symlink rather than writing through it.

    Every write the filesystem binding performs lands at a path it chose or was
    handed, and in both cases a link sitting there redirects the bytes somewhere
    the binding did not intend: to a second document's retained copy when the
    target is inside the tree, or -- for a *dangling* link, which reports as
    absent so no collision handling engages -- to a file created wherever the
    link points, outside the vault entirely, while the returned vault-relative
    path claims the bytes are inside it.

    Realpath containment does not cover this on its own. A link into the tree
    resolves within the root and passes; a dangling one has nothing to resolve
    against yet. Shared by both write paths so the two cannot drift apart: the
    hazard is a property of writing at a filesystem path, not of either method's
    particular reason for choosing one.

    ``display`` is the vault-relative spelling the refusal names. Every caller
    of this guard is writing on a caller's behalf, so the spelling is required
    rather than optional: the message travels to that caller verbatim, and an
    absolute path in it would disclose the host's layout without telling the
    caller anything it could relate to what it sent.
    """
    if dest.is_symlink():
        raise VaultRootEscapeError(
            f"refusing to write {display!r}: the destination is a symlink, so the "
            f"write would land on its target rather than at the path named."
        )


def _assert_not_directory(dest: Path, display: str) -> None:
    """Refuse a destination that is a directory rather than hashing or writing at it.

    A directory (or a link to one) where a retained copy belongs is not a
    collision retention can disambiguate around: hashing it fails outright.
    Checked wherever a destination is about to be read or written, which for
    retention is every name it tries. ``display`` is the vault-relative
    spelling, as for the symlink guard.
    """
    if dest.is_dir():
        raise VaultRootEscapeError(
            f"refusing to write {display!r}: a directory sits at the destination."
        )


def _ensure_directory(directory: Path, display: str) -> None:
    """Create ``directory`` (and its parents), or refuse when something else sits there.

    ``mkdir(exist_ok=True)`` tolerates only a real directory: a dangling link,
    a regular file, or a link to a file at the path raises ``FileExistsError``.
    That is a refusal in everything but type -- nothing was written, and the
    destination cannot be made -- so it is raised as one here and reaches
    callers through the same translation as the other guards rather than as
    an unhandled error. ``display`` is the vault-relative spelling of the
    directory, as for the other guards.
    """
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except FileExistsError as exc:
        raise VaultRootEscapeError(
            f"refusing to write under {display!r}: something that is not a "
            f"directory sits at that path."
        ) from exc


def _clear_user_lock(path: Path) -> None:
    """Clear the macOS user lock (``UF_IMMUTABLE``, ``UF_APPEND``) from a file.

    Copied metadata carries it from a locked source, and a locked file can be
    neither renamed nor unlinked. No-op where files carry no such flags.
    """
    flags = getattr(os.lstat(path), "st_flags", 0)
    if flags & (stat.UF_IMMUTABLE | stat.UF_APPEND):
        os.chflags(path, flags & ~(stat.UF_IMMUTABLE | stat.UF_APPEND))


@contextlib.contextmanager
def _placed_whole(
    dest: Path, *, new: bool = False, published: Callable[[], None] | None = None
) -> Iterator[Path]:
    """Yield a temporary name beside ``dest``, and move it to ``dest`` at the end.

    ``dest`` is therefore the complete new file or what was there before. When
    the block raises, the temporary file is removed and ``dest`` is untouched.
    With ``new`` the move happens only if nothing has the name, and raises
    ``FileExistsError`` otherwise, so two writers cannot both take it.
    The name is hidden so a directory listing passes over it; a process killed
    in mid-write can leave one behind.
    """
    staged = dest.with_name(f".{uuid.uuid4().hex}.partial")
    try:
        yield staged
        if new:
            _link_new(staged, dest)
            if published is not None:
                published()
        else:
            os.replace(staged, dest)
    finally:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            # A one-shot unlink fault must not leave the staging name behind.
            # Preserve the original error even when the retry also fails.
            with contextlib.suppress(OSError):
                staged.unlink(missing_ok=True)
            raise


def _link_new(staged: Path, dest: Path) -> None:
    """Give the finished ``staged`` the name ``dest``, unless something has it."""
    try:
        os.link(staged, dest)
    except FileExistsError:
        raise
    except OSError:
        # A filesystem without hard links: take the name first, then move the
        # file over it. What holds the name meanwhile is random, so another
        # writer that hashes it does not take it for its own file, whole or not.
        token = uuid.uuid4().bytes
        identity = None
        try:
            with dest.open("xb") as claim:
                identity = os.fstat(claim.fileno())
                if claim.write(token) != len(token):
                    raise OSError("incomplete source name claim")
            os.replace(staged, dest)
        except BaseException:
            # The exclusive open may fail because another writer owns the
            # name. Only give back our own placeholder, including when its
            # write or final flush failed before the move was attempted.
            if identity is not None:
                try:
                    current = dest.stat(follow_symlinks=False)
                    if os.path.samestat(identity, current) and current.st_size <= len(token):
                        with dest.open("rb") as existing:
                            ours = token.startswith(existing.read(len(token) + 1))
                        if ours:
                            dest.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.exception("Could not release source name claim for %s", dest)
            raise


def _copy_digested(source: Path, dest: Path) -> str:
    """Copy ``source`` with its metadata; return the digest of the bytes copied."""
    digest = hashlib.sha256()
    with source.open("rb") as incoming, dest.open("xb") as outgoing:
        for chunk in iter(lambda: incoming.read(_SOURCE_CHUNK_BYTES), b""):
            digest.update(chunk)
            outgoing.write(chunk)
    shutil.copystat(source, dest)
    return f"sha256:{digest.hexdigest()}"


class _NameLock:
    """A lock that can be dropped once nobody holds or waits for it."""

    def __init__(self) -> None:
        self.held = threading.Lock()


_NAME_LOCKS: weakref.WeakValueDictionary[tuple[str, str], _NameLock] = weakref.WeakValueDictionary()
_NAME_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def _holding_name(vault_id: str, source_path: str) -> Iterator[None]:
    """Keep this process's other writers off one name in the document store.

    The store is asked to refuse a taken name as well, which covers other
    processes. This covers one that turns out not to. The key ignores case, as
    the store does. Module state, because a store object lasts for one call.
    """
    with _NAME_LOCKS_GUARD:
        lock = _NAME_LOCKS.setdefault((vault_id, source_path.casefold()), _NameLock())
    with lock.held:
        yield


def _disambiguation_token(canonical_hash: str) -> str:
    """The 8-hex token that names a content-disambiguated retained copy.

    The one normalization boundary between the two spellings a digest travels
    in: callers hold the canonical ``sha256:<hex>`` form :func:`hash_file`
    produces, while the collision-suffix naming rule
    (``imports/<stem>_<token><ext>``) predates it and is bare truncated hex.
    Both bindings derive the suffix here so the rule cannot drift between them.
    """
    return canonical_hash.removeprefix("sha256:")[:8]


_MOST_COPIES_OF_ONE_NAME = 9


def _disambiguated_names(planned: str, canonical_hash: str) -> Iterator[str]:
    """The names to try, in order, once other bytes hold the ``planned`` one.

    The hashed name is nearly always free or already holds these bytes. It holds
    others when the store rewrote an earlier copy of them, and numbering the
    next keeps that copy, which a document may record.
    """
    path = PurePosixPath(planned)
    hashed = f"{path.stem}_{_disambiguation_token(canonical_hash)}"
    yield str(path.with_name(f"{hashed}{path.suffix}"))
    for number in range(2, _MOST_COPIES_OF_ONE_NAME + 1):
        yield str(path.with_name(f"{hashed}_{number}{path.suffix}"))


class SourceNamesTakenError(VaultRootEscapeError):
    """No name a source could be retained under is free for it."""

    def __init__(self, planned: str) -> None:
        super().__init__(
            f"refusing to write {planned!r}: files or documents with other bytes hold "
            f"that name and every name tried in its place."
        )


@dataclass(frozen=True)
class NameClaims:
    """What the vault's records say about the names a source could be kept under.

    A binding sees files and not records, so whoever holds the records says
    which names they leave open. Both sets hold :func:`source_path_key` values.
    A ``barred`` name is not used at all, whether or not a file is there. A
    ``reuse_only`` name may be used where its file already holds the source's
    bytes, but no file is created at it.
    """

    barred: frozenset[str] = frozenset()
    reuse_only: frozenset[str] = frozenset()
    # Notify inside the source worker, before cancellation can discard its result.
    created: Callable[[str, str], None] | None = None

    def bars(self, name: str) -> bool:
        return source_path_key(name) in self.barred

    def may_create(self, name: str) -> bool:
        return source_path_key(name) not in self.reuse_only


_NO_CLAIMS = NameClaims()


@dataclass(frozen=True)
class StoredSource:
    path: str
    size: int
    modified_at: datetime
    version: str | None = None
    item_id: str | None = None


class OpenedSource:
    """A retained source opened for delivery: its size, and its bytes in chunks.

    ``size`` is that of the content the chunks come from, never a figure the
    store keeps beside it. The open file or live reply behind the chunks is held
    until :meth:`close`, which whoever holds this must call even when it reads
    nothing: closing an iterator that was never pulled releases nothing.
    """

    def __init__(self, size: int, chunks: Iterator[bytes], release: Callable[[], None]) -> None:
        self.size = size
        self._chunks = chunks
        self._release: Callable[[], None] | None = release

    def __iter__(self) -> Iterator[bytes]:
        return self._chunks

    def close(self) -> None:
        """Release what the source holds open. Later calls do nothing."""
        release, self._release = self._release, None
        if release is not None:
            release()

    def __enter__(self) -> OpenedSource:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class VaultSourceStore(ABC):
    """Port for retaining and serving source files (CAS-ADR-043)."""

    @property
    def has_local_tree(self) -> bool:
        """Whether retained sources are kept in the local filesystem tree."""
        return False

    def close(self) -> None:
        """Release any transport the binding holds. A no-op by default.

        The filesystem binding holds no client, so it inherits this no-op; the
        document-store binding overrides it to close its Graph client. Callers can
        always call ``close()`` on the port without branching on the backend.
        """

    # The store retains sources on ingest and reads them back for delivery and
    # integrity audit. ``storage_root`` is the per-vault source
    # root (a filesystem locator under the filesystem binding); ``vault_id``
    # identifies the vault for a binding that addresses sources by vault rather
    # than by path. A binding uses whichever of the two its addressing model
    # needs and ignores the other, mirroring how the dispatch contract treats
    # ``vault_root`` and ``managed_identity``.

    @abstractmethod
    def planned_source_path(self, vault_id: str, storage_root: Path, source_path: Path) -> str:
        """The vault-relative path :meth:`retain_source` would retain ``source_path`` at.

        The naming rule alone, with no collision handling and no side effects:
        where this binding *homes* a source, before any question of what is
        already there. Each binding's ``retain_source`` derives its own target
        from this method rather than restating the rule, so the answer given to
        a caller reasoning about placement and the path retention actually picks
        cannot drift apart. Collision disambiguation stays inside
        ``retain_source``: this is the un-disambiguated target, so it names where
        a source lands only when nothing else already sits there.
        """

    def candidate_source_paths(
        self, vault_id: str, storage_root: Path, source_path: Path, content_hash: str
    ) -> list[str]:
        """Every name :meth:`retain_source` would try for ``source_path``, in order.

        The planned path comes first. Asked before a retain, so that a caller
        can look up which documents name them.
        """
        planned = self.planned_source_path(vault_id, storage_root, source_path)
        imported = f"imports/{safe_retained_name(source_path.name)}"
        return list(
            dict.fromkeys([planned, imported, *_disambiguated_names(imported, content_hash)])
        )

    @abstractmethod
    def keeps_verbatim(self, source_path: str) -> bool:
        """Whether the store holds a source of this name exactly as it was sent.

        A property of the format, told from the name's suffix, and declared by
        the binding because a store may rewrite some formats at rest
        (CAS-ADR-043). For a name this answers True to, :meth:`retain_source`
        returns only once the copy is known to be the bytes it was given, so a
        caller still holding those bytes need not read the copy back. For any
        other name only the copy itself says what the store holds.
        """

    @abstractmethod
    def retain_source(
        self,
        vault_id: str,
        storage_root: Path,
        source_path: Path,
        delivered_hash: str | None = None,
        claims: NameClaims = _NO_CLAIMS,
    ) -> str:
        """Retain an ingest source on the store; return its vault-relative path.

        A source already inside the store is retained in place and its
        vault-relative path returned unchanged. An external source is copied in
        (under ``imports/`` on the filesystem binding); on a name collision the
        identical-content copy is reused, and differing content is disambiguated
        with a content-hash suffix, then a number. A file already there is never
        replaced, by overlapping calls either. When every name is taken,
        :class:`SourceNamesTakenError`. UI-layer invisibility markers are
        stripped from the retained copy (CAS-ADR-016).

        ``claims`` carries what the vault's records say about the names. A
        source inside the store whose own path is barred is treated as an
        external one: it is copied, and the file it came from is left alone.

        ``delivered_hash`` is the canonical ``sha256:<hex>`` digest of
        ``source_path``'s bytes, when the caller already holds one. A caller
        that must hash before retaining -- an ingest resolves content identity
        first, so it always does -- passes it here rather than leaving the
        binding to take a second digest of the same file. It decides both the
        identical-content reuse and the disambiguation suffix. Where the
        binding :meth:`keeps_verbatim`, a new copy is held to it too:
        :class:`SourceChangedError` when ``source_path`` no longer has it, and a
        refusal when the store's copy does not, or cannot be checked. The
        binding removes a copy that differs itself, where the store identified
        the version it created, and tells ``claims.created`` of any other it
        leaves. Optional,
        and defaulting to computing it, so the port stays satisfiable by its
        weakest binding and no caller is obliged to hash first.
        """

    @abstractmethod
    def write_source(
        self, vault_id: str, storage_root: Path, source_path: str, source_file: Path
    ) -> str:
        """Stream ``source_file`` to the vault-relative path the *caller* named.

        Returns the canonical ``sha256:<hex>`` digest of the copy the store
        holds once the write is done. The file is streamed from its path and
        never held whole, on either binding. A binding that stores what it is
        handed digests the bytes as they pass and reports that; a binding whose
        store may rewrite the copy at rest reads the copy back to answer, since
        what it holds cannot then be known from what was sent. Either way the
        caller learns whether the store changed the bytes by comparing the
        returned digest to the one it delivered, with no read of its own. That
        comparison carries its meaning only for a delivered file that is
        quiescent between the caller's digest and this write: the two are
        separate passes over the caller's path, so a file changing underneath
        them reads as a store rewrite.

        The complement of :meth:`retain_source`, and deliberately not a mode of
        it. ``retain_source`` answers "find a home for this source" and owns the
        placement decision, so bytes that differ from what already sits at its
        target read as a name collision and are disambiguated to a second path.
        This method answers "put these bytes here": create-or-replace at exactly
        the given path, no naming rule, no collision handling, no
        disambiguation.

        The operation behind repairing a retained copy that changed outside
        SAGE. Such a copy is detected by the source-file integrity audit but
        cannot be repaired by re-delivering the source, precisely because
        ``retain_source`` would read the difference as a collision and move the
        document rather than restore it (CAS-ADR-043).

        Overwrites unconditionally: the caller establishes that these bytes
        belong at this path before calling. Missing parent directories are
        created. A path that resolves outside the vault's source root is refused.
        """

    @abstractmethod
    def source_exists(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        """Whether a retained source is present on the store."""

    @abstractmethod
    def source_is_symlink(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        """Whether the retained path is itself a link rather than the copy.

        The one question about a retained source that every other read answers
        about its *target*: ``source_exists`` and ``hash_source`` both resolve a
        link, so a path something other than SAGE replaced with a link to a file
        holding the expected bytes reads as an intact copy. The write side
        refuses such a path, so nothing would surface it until a repair was
        attempted; this is what lets a caller see it first.

        Independent of presence, and deliberately so: a link whose target is
        absent is still a link at the path the record names, and refusing to
        write there does not depend on what it points at.

        A binding whose store cannot hold links answers False. That is the true
        answer for such a store rather than an unimplemented one, which is why
        the question belongs on the port instead of behind a capability probe.
        """

    @abstractmethod
    def source_is_out_of_root(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        """Whether the retained path names somewhere outside the vault's source tree.

        The second question the write side asks about a path, and the companion
        of :meth:`source_is_symlink` rather than a restatement of it. That one
        asks whether the recorded path's own final component is a link; this asks
        where the path as a whole lands. The two do not always agree -- a plain
        file under an ancestor pointing outside the tree is not a link, and a
        link resolving back inside the tree does not leave it -- and they call
        for different repairs, which is why they stay separate facts: a link is
        removed, while a path that leaves the tree is re-pointed or the vault
        reconfigured.

        Independent of presence, as linkedness is: ``write_source`` refuses such
        a path whether or not anything resolves behind it, so a caller told only
        that the copy is absent would be sent to a repair the store then
        declines at the very path the record holds.

        Each binding answers for the containment its own ``write_source``
        enforces. A binding with no local tree to resolve against answers from
        the shape of the path alone; that is the whole of the containment
        promise on such a side, not a weaker stand-in for one.
        """

    @abstractmethod
    def open_source(self, vault_id: str, storage_root: Path, source_path: str) -> OpenedSource:
        """Open a retained source for a delivery that states its size first.

        The size is measured from the content being delivered. A store's own
        record of a file's size is not used, since a store may leave it at zero
        or out of date until the file is read (CAS-ADR-043). The source is
        reached before this returns, so a store that refuses to serve it does so
        here rather than at the first chunk. Chunks are at most
        ``_SOURCE_CHUNK_BYTES`` long. The caller closes what it is given.
        """

    @abstractmethod
    def read_source(self, vault_id: str, storage_root: Path, source_path: str) -> bytes:
        """Read back a retained source's bytes."""

    @abstractmethod
    def iter_source(self, vault_id: str, storage_root: Path, source_path: str) -> Iterator[bytes]:
        """Yield a retained source's bytes in bounded chunks.

        The streaming counterpart of ``read_source`` for delivery paths that
        must never hold the whole file in memory. Chunks are at most
        ``_SOURCE_CHUNK_BYTES`` long; closing the iterator early releases any
        binding-held resources (open file, live HTTP response).
        """

    @abstractmethod
    def hash_source(self, vault_id: str, storage_root: Path, source_path: str) -> str:
        """SHA-256 of a retained source in canonical ``sha256:<hex>`` form."""

    @abstractmethod
    def source_locations(self, storage_root: Path, paths: list[str]) -> dict[str, str]:
        """Resolve directory aliases, preserving the final name of each source."""

    @abstractmethod
    def matches_any_name(self, storage_root: Path, source_path: str, names: list[str]) -> bool:
        """Compare a listed path with the records that share its canonical key."""

    def removal_guard(self, storage_root: Path) -> ContextManager[None]:
        """Hold any local exclusion from before a removal is recorded through unlink."""
        return contextlib.nullcontext()

    @abstractmethod
    def safe_after_removal(
        self, vault_id: str, storage_root: Path, source_path: str, version: str
    ) -> bool:
        """Whether a pending removal can no longer affect a new user of this name."""

    @abstractmethod
    def list_source_files(self, vault_id: str, storage_root: Path) -> list[StoredSource]:
        """List every regular file, or fail if any part of the tree cannot be read."""

    @abstractmethod
    def measure_source_file(
        self, vault_id: str, storage_root: Path, source_path: str, listed: StoredSource
    ) -> int:
        """Return the verified byte count of an unreferenced listing candidate."""

    @abstractmethod
    def remove_created_source(
        self, vault_id: str, storage_root: Path, source_path: str, version: str
    ) -> None:
        """Remove only the version identified by the retention's creation callback."""

    @abstractmethod
    def delete_source_tree(self, vault_id: str, storage_root: Path | None) -> None:
        """Remove a vault's retained-source tree (idempotent).

        The teardown counterpart of :meth:`retain_source`: removes the whole
        source tree the store holds for one vault, used by the out-of-band
        vault-teardown path. The filesystem binding removes ``storage_root``
        (guarded against escaping the bound vault root); a binding that addresses
        sources by vault id removes by that id and ignores ``storage_root`` (which
        is ``None`` for a binding with no filesystem locator). Idempotent -- an
        already-absent tree is a no-op.
        """


@runtime_checkable
class SupportsSourceDownloadUrl(Protocol):
    """Optional binding capability: mint a short-lived source download URL.

    A richer-binding capability (CAS-ADR-043): a binding whose backing store can
    issue pre-authenticated URLs (the document-store binding) implements this so a
    source can be delivered to a browser directly, without proxying the bytes
    through SAGE. A binding without the capability (the filesystem binding) simply
    does not implement it, and a caller probes with ``isinstance`` before use. It
    is deliberately not part of the ``VaultSourceStore`` port contract, which stays
    satisfiable by its weakest binding.
    """

    def download_url(self, vault_id: str, storage_root: Path, source_path: str) -> str | None:
        """Return a short-lived download URL for a retained source, or ``None``.

        ``None`` when the source is absent from the store. ``storage_root`` and
        ``vault_id`` mirror the other source-byte operations' addressing.
        """


# ---------------------------------------------------------------------------
# UI-layer metadata normalization (CAS-ADR-016)
# ---------------------------------------------------------------------------
#
# Agents often flag their working temp files invisible on macOS (BSD
# UF_HIDDEN chflag, or com.apple.FinderInfo invisible bit). When the
# filesystem binding copies such a file into the vault via shutil.copy2, the
# BSD chflag propagates to the canonical copy, hiding it from Finder. The
# invisible bit encodes source-artifact semantics ("this is scratch"), not
# canonical-artifact semantics -- the vault is the state substrate and its
# files must remain user-auditable.
#
# Empirical behavior on macOS + CPython 3.12/3.14:
# * shutil.copy2 DOES propagate UF_HIDDEN (via os.chflags in copystat).
# * shutil.copy2 does NOT propagate com.apple.FinderInfo xattr on macOS
# (Python stdlib has no xattr API there; _copyxattr is a no-op).
#
# Clearing the xattr is therefore defensive: guards against future Python
# versions that add macOS xattr support, alternative copy mechanisms, or
# filesystem operations that propagate FinderInfo.
#
# macOS lacks a Python stdlib xattr API, so we call libc's getxattr /
# setxattr / removexattr via ctypes. No third-party dependency.


_XATTR_NOFOLLOW = 0x0001
_FINDER_INFO_NAME = b"com.apple.FinderInfo"
_FINDER_INFO_LEN = 32
_FINDER_INVISIBLE_MASK = 0x40  # bit 0x40 in byte 8 of FinderInfo


def _macos_libc() -> ctypes.CDLL | None:
    """Load libc on macOS and declare signatures for xattr functions.

    Returns None on non-macOS platforms so callers can treat absence as
    "nothing to sanitize."
    """
    if sys.platform != "darwin":
        return None
    lib_path = ctypes.util.find_library("c")
    if lib_path is None:
        return None
    libc = ctypes.CDLL(lib_path, use_errno=True)

    # ssize_t getxattr(const char *path, const char *name,
    # void *value, size_t size,
    # u_int32_t position, int options);
    libc.getxattr.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    libc.getxattr.restype = ctypes.c_ssize_t

    # int setxattr(const char *path, const char *name,
    # void *value, size_t size,
    # u_int32_t position, int options);
    libc.setxattr.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    libc.setxattr.restype = ctypes.c_int

    # int removexattr(const char *path, const char *name, int options);
    libc.removexattr.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    libc.removexattr.restype = ctypes.c_int

    return libc


# Cached at module load. None on non-macOS.
_LIBC = _macos_libc()


def _read_finder_info(path: Path) -> bytes | None:
    """Return com.apple.FinderInfo payload, or None if absent / unavailable."""
    if _LIBC is None:
        return None
    buf = (ctypes.c_ubyte * _FINDER_INFO_LEN)()
    rc = _LIBC.getxattr(
        str(path).encode("utf-8"),
        _FINDER_INFO_NAME,
        buf,
        _FINDER_INFO_LEN,
        0,
        _XATTR_NOFOLLOW,
    )
    if rc < 0:
        return None
    return bytes(buf)[:rc]


def _write_finder_info(path: Path, data: bytes) -> bool:
    """Write com.apple.FinderInfo; returns True on success."""
    if _LIBC is None:
        return False
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    rc = _LIBC.setxattr(
        str(path).encode("utf-8"),
        _FINDER_INFO_NAME,
        buf,
        len(data),
        0,
        _XATTR_NOFOLLOW,
    )
    return rc == 0


def _remove_finder_info(path: Path) -> bool:
    """Remove com.apple.FinderInfo; returns True on success or absent."""
    if _LIBC is None:
        return False
    rc = _LIBC.removexattr(
        str(path).encode("utf-8"),
        _FINDER_INFO_NAME,
        _XATTR_NOFOLLOW,
    )
    return rc == 0


def _strip_ui_invisibility(path: Path) -> None:
    """Clear macOS UI-invisibility markers from a file.

    On macOS: clears the BSD UF_HIDDEN chflag and clears bit 0x40 in
    byte 8 of com.apple.FinderInfo (kIsInvisible). Preserves all other
    bytes of the xattr (type/creator codes, color labels, stationery
    flag, etc.).

    On non-macOS platforms: no-op.

    Errors are swallowed: UI-layer sanitization is best-effort and must
    not fail an ingest. Logged at debug level for diagnosis.
    """
    if sys.platform != "darwin":
        return

    # 1. BSD UF_HIDDEN chflag.
    try:
        st = os.lstat(str(path))
        flags = getattr(st, "st_flags", 0)
        if flags & stat.UF_HIDDEN:
            os.chflags(str(path), flags & ~stat.UF_HIDDEN)
    except (OSError, AttributeError) as exc:
        logger.debug("UF_HIDDEN sanitization failed for %s: %s", path, exc)

    # 2. com.apple.FinderInfo invisible bit.
    try:
        info = _read_finder_info(path)
        if info is None or len(info) < 9:
            return
        if not (info[8] & _FINDER_INVISIBLE_MASK):
            return  # bit not set; nothing to do
        new_info = bytearray(info)
        new_info[8] &= ~_FINDER_INVISIBLE_MASK
        # Pad / truncate to canonical 32 bytes for Finder compatibility.
        if len(new_info) < _FINDER_INFO_LEN:
            new_info.extend(b"\x00" * (_FINDER_INFO_LEN - len(new_info)))
        elif len(new_info) > _FINDER_INFO_LEN:
            new_info = new_info[:_FINDER_INFO_LEN]
        # If every byte is zero after clearing, remove the xattr entirely.
        if all(b == 0 for b in new_info):
            _remove_finder_info(path)
        else:
            _write_finder_info(path, bytes(new_info))
    except Exception as exc:  # noqa: BLE001 -- best-effort sanitization
        logger.debug("FinderInfo sanitization failed for %s: %s", path, exc)


# ---------------------------------------------------------------------------
# Resilient recursive removal (vault teardown)
# ---------------------------------------------------------------------------
#
# A vault teardown removes whole directory trees (storage_root, brain_root, and
# the enclosing vault dir). A directory can be repopulated between shutil.rmtree's
# scan and its final os.rmdir -- macOS re-creates a .DS_Store inside a directory
# as it is being removed, and a live server's per-vault timing.log writer keeps
# writing into a tree the standalone teardown CLI (which cannot evict a foreign
# server's registry) is removing -- leaving the rmdir raising ENOTEMPTY. The
# removal is bounded-retried, stripping macOS UI-artifact files (the .DS_Store
# companion to _strip_ui_invisibility's invisibility markers, CAS-ADR-016) before
# each retry.

_MACOS_UI_ARTIFACT_NAME = ".DS_Store"
_RMTREE_MAX_ATTEMPTS = 5
_RMTREE_RETRY_BACKOFF_SECONDS = 0.1


def _strip_macos_ui_artifacts(root: Path) -> None:
    """Delete macOS Finder scratch files (``.DS_Store``) from a tree.

    Finder re-creates ``.DS_Store`` inside a directory even as it is being removed,
    which can leave ``shutil.rmtree``'s final ``os.rmdir`` seeing a non-empty
    directory. Removing these Finder-owned files clears that. Best-effort, mirroring
    :func:`_strip_ui_invisibility` (CAS-ADR-016): a file that reappears after this
    pass is caught by the caller's bounded retry. Not platform-gated -- a file named
    ``.DS_Store`` under a vault tree is Finder scratch on any host, and the tree is
    being deleted regardless.
    """
    if not root.exists():
        return
    for artifact in root.rglob(_MACOS_UI_ARTIFACT_NAME):
        try:
            artifact.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("could not strip %s: %s", artifact, exc)


def remove_tree_tolerating_concurrent_writer(path: Path) -> None:
    """``shutil.rmtree`` that tolerates a concurrent writer repopulating a directory.

    A directory can gain a file between ``rmtree``'s scan and its final ``os.rmdir``
    -- macOS re-creating a ``.DS_Store``, or a live server's per-vault ``timing.log``
    writer under ``brain_root`` that the standalone teardown CLI cannot evict --
    leaving the ``rmdir`` raising ``ENOTEMPTY``. Retries the removal a bounded number
    of times, stripping macOS UI-artifact files (CAS-ADR-016) before each retry; a
    non-transient error, or a persistent one on the final attempt, propagates.
    Idempotent: an already-absent ``path`` is a no-op.
    """
    for attempt in range(_RMTREE_MAX_ATTEMPTS):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return  # already gone -- keep the teardown idempotent
        except OSError as exc:
            last_attempt = attempt == _RMTREE_MAX_ATTEMPTS - 1
            if exc.errno != errno.ENOTEMPTY or last_attempt:
                raise
            # A concurrent writer repopulated the directory. Strip known macOS
            # UI-artifact files and retry.
            _strip_macos_ui_artifacts(path)
            time.sleep(_RMTREE_RETRY_BACKOFF_SECONDS)


def _file_version(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


class FilesystemVaultSourceStore(VaultSourceStore):
    """Retain files in the local vault tree under a single vault root."""

    def __init__(self, vault_root: Path) -> None:
        self._vault_root = vault_root

    @property
    def has_local_tree(self) -> bool:
        return True

    @staticmethod
    def _internal_relative(storage_root: Path, source_path: Path) -> str | None:
        """The source's vault-relative path when it already lives under the vault
        root, else ``None`` for an external file."""
        try:
            return str(source_path.relative_to(storage_root))
        except ValueError:
            return None

    def planned_source_path(self, vault_id: str, storage_root: Path, source_path: Path) -> str:
        # An internal source is homed where it already sits; anything else lands
        # in ``imports/`` under its own name.
        internal = self._internal_relative(storage_root, source_path)
        if internal is not None:
            return internal
        return f"imports/{safe_retained_name(source_path.name)}"

    def keeps_verbatim(self, source_path: str) -> bool:
        return True

    def retain_source(
        self,
        vault_id: str,
        storage_root: Path,
        source_path: Path,
        delivered_hash: str | None = None,
        claims: NameClaims = _NO_CLAIMS,
    ) -> str:
        # A source already under the vault root is internal: return its
        # vault-relative path with no copy, unless a record of other bytes
        # names that path.
        internal = self._internal_relative(storage_root, source_path)
        if internal is not None and not claims.bars(internal):
            return internal

        imports_dir = storage_root / "imports"
        _ensure_directory(imports_dir, "imports")

        # Derived from the naming rule rather than restating it: the path taken
        # here and the ones reported to a caller reasoning about placement must
        # not be able to drift apart.
        content_hash = delivered_hash or hash_file(source_path)
        names = self.candidate_source_paths(vault_id, storage_root, source_path, content_hash)
        for rel in names:
            if not claims.bars(rel) and self._keep_at(
                storage_root / rel,
                storage_root,
                source_path,
                content_hash,
                create=claims.may_create(rel),
                created=claims.created,
            ):
                return rel
        raise SourceNamesTakenError(names[0])

    @staticmethod
    def _keep_at(
        dest: Path,
        storage_root: Path,
        source_path: Path,
        content_hash: str,
        *,
        create: bool,
        created: Callable[[str, str], None] | None = None,
    ) -> bool:
        """Have ``dest`` hold the source's bytes; False when other bytes have the name.

        A file already there is reused when its bytes are the source's, and is
        never replaced. A new copy is hashed as it is made and takes the name
        only when it is what ``content_hash`` describes. Without ``create`` a
        free name is left free, and the answer is False.
        """
        # Every guard names the destination by its vault-relative spelling. A
        # refusal travels to the caller verbatim, and an absolute server path
        # would only disclose the host's layout.
        vault_relative = str(dest.relative_to(storage_root))
        while True:
            # A directory is refused ahead of the comparison, which would fail on it.
            _assert_not_directory(dest, vault_relative)
            taken = dest.exists()
            if taken and hash_file(dest) != content_hash:
                return False
            if not taken and not create and not dest.is_symlink():
                return False
            # A link at the destination would redirect a copy onto its target, or
            # become a record's ``source_path`` -- every read following it
            # wherever its owner points.
            _assert_not_symlinked(dest, vault_relative)
            # Containment resolves the whole path, so a symlinked *ancestor*
            # cannot land the copy outside the tree. Asserted rather than
            # substituted, so a storage root reached through a link keeps working.
            resolve_and_assert_within_root(dest, storage_root, display=vault_relative)
            if taken:
                return True

            def published() -> None:
                if created is not None:
                    created(vault_relative, version)

            try:
                with _placed_whole(dest, new=True, published=published) as staged:
                    copied = _copy_digested(source_path, staged)
                    _clear_user_lock(staged)
                    if copied != content_hash:
                        raise SourceChangedError(content_hash, copied)
                    # Strip UI-layer invisibility markers the copied metadata may
                    # carry from an agent's temp source (CAS-ADR-016).
                    _strip_ui_invisibility(staged)
                    if created is not None:
                        version = _file_version(staged.stat(follow_symlinks=False))
            except FileExistsError:
                # Another writer took the name since it was looked at.
                continue
            return True

    def write_source(
        self, vault_id: str, storage_root: Path, source_path: str, source_file: Path
    ) -> str:
        _assert_plain_vault_relative(source_path)
        dest = storage_root / source_path
        # This operation's precondition is that something other than SAGE wrote
        # to the store, so a planted link -- or a directory -- is squarely in
        # scope here. Each guard names the path as the caller spelled it.
        _assert_not_symlinked(dest, source_path)
        _assert_not_directory(dest, source_path)
        # Containment is checked against the *source root*, not the bound vault
        # root: the caller names a vault-relative path, and the guarantee owed is
        # that it stays inside the tree this vault's sources live in.
        dest = resolve_and_assert_within_root(dest, storage_root, display=source_path)
        # A delivered file that *is* the retained copy -- its own path, or a
        # link to it -- is refused before anything is opened: writing a copy
        # over itself repairs nothing and would report success. Compared by
        # inode, not by spelling, so a link outside the tree pointing at the
        # copy is caught with it.
        if dest.exists() and source_file.exists() and os.path.samefile(source_file, dest):
            raise VaultRootEscapeError(
                f"refusing to write {source_path!r}: the delivered file is the "
                "retained copy itself."
            )
        _ensure_directory(dest.parent, str(PurePosixPath(source_path).parent))
        # One pass: the delivered file is streamed to its temporary name and
        # digested as it goes by, so it is never held whole and never read
        # back. This binding stores what it is handed, so the digest of the
        # bytes in flight is the digest of the copy at rest.
        digest = hashlib.sha256()
        with _placed_whole(dest) as staged:
            with source_file.open("rb") as incoming, staged.open("xb") as outgoing:
                for chunk in iter(lambda: incoming.read(_SOURCE_CHUNK_BYTES), b""):
                    digest.update(chunk)
                    outgoing.write(chunk)
            # Same CAS-ADR-016 sanitization ``retain_source`` applies: a restored
            # copy must be no more UI-visible-or-hidden than a freshly retained one.
            _strip_ui_invisibility(staged)
        return f"sha256:{digest.hexdigest()}"

    def source_exists(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        return (storage_root / source_path).exists()

    def source_is_symlink(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        # ``is_symlink`` is an lstat: it describes the named path itself, where
        # every other read here resolves through it. That is the whole point --
        # it is the only way this binding can report the state its own write
        # guards refuse to create.
        return (storage_root / source_path).is_symlink()

    def source_is_out_of_root(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        # Asked by running the guards themselves rather than by restating the
        # rule they encode, so the answer a caller reads and the verdict a write
        # would receive cannot drift apart -- the same reason ``retain_source``
        # derives its destination from ``planned_source_path``. Both of
        # ``write_source``'s containment guards are run: the shape check refuses
        # a path that never had a chance of being vault-relative, and the resolve
        # catches one whose components lead out of the tree. The symlink and
        # directory guards are deliberately not run here; they refuse for
        # reasons of their own, and ``source_is_symlink`` answers the first.
        try:
            _assert_plain_vault_relative(source_path)
            resolve_and_assert_within_root(storage_root / source_path, storage_root)
        except VaultRootEscapeError:
            return True
        return False

    def open_source(self, vault_id: str, storage_root: Path, source_path: str) -> OpenedSource:
        f = (storage_root / source_path).open("rb")
        return OpenedSource(
            os.fstat(f.fileno()).st_size, iter(lambda: f.read(_SOURCE_CHUNK_BYTES), b""), f.close
        )

    def read_source(self, vault_id: str, storage_root: Path, source_path: str) -> bytes:
        return (storage_root / source_path).read_bytes()

    def iter_source(self, vault_id: str, storage_root: Path, source_path: str) -> Iterator[bytes]:
        with (storage_root / source_path).open("rb") as f:
            yield from iter(lambda: f.read(_SOURCE_CHUNK_BYTES), b"")

    def hash_source(self, vault_id: str, storage_root: Path, source_path: str) -> str:
        return hash_file(storage_root / source_path)

    def removal_guard(self, storage_root: Path) -> ContextManager[None]:
        return self._removal_lock(storage_root)

    @staticmethod
    @contextlib.contextmanager
    def _removal_lock(storage_root: Path) -> Iterator[None]:
        # A directory descriptor leaves no sidecar files to enumerate. A
        # shared lock allows other removals while barring stale-row recovery.
        if os.name != "posix":
            yield
            return
        import fcntl

        fd = os.open(storage_root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def safe_after_removal(
        self, vault_id: str, storage_root: Path, source_path: str, version: str
    ) -> bool:
        # A live unlink may have passed its version check. Even a replacement
        # file is unsafe until there is no worker that could still unlink it.
        if os.name != "posix":
            return False
        import fcntl

        fd = os.open(storage_root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def source_locations(self, storage_root: Path, paths: list[str]) -> dict[str, str]:
        root = storage_root.resolve()
        parents: dict[Path, Path] = {}
        locations = {}
        for name in paths:
            path = Path(name)
            if path.is_absolute() or "\0" in name or ".." in path.parts:
                locations[name] = name
                continue
            if path.parent not in parents:
                try:
                    parents[path.parent] = (root / path.parent).resolve().relative_to(root)
                except ValueError, RuntimeError:
                    # Leave paths which escape or loop to the containment check.
                    parents[path.parent] = path.parent
            locations[name] = str(parents[path.parent] / path.name)
        return locations

    def matches_any_name(self, storage_root: Path, source_path: str, names: list[str]) -> bool:
        # A case-sensitive volume can hold two files with the same source key.
        # Compare aliases through the volume itself rather than guessing from
        # the platform. Only a spelling collision needs a filesystem lookup.
        for name in names:
            if source_path == str(PurePosixPath(name)):
                return True
            try:
                if (storage_root / name).is_symlink():
                    continue
                if (storage_root / source_path).samefile(storage_root / name):
                    return True
            except FileNotFoundError:
                continue
        return False

    def list_source_files(self, vault_id: str, storage_root: Path) -> list[StoredSource]:
        def fail(error: OSError) -> None:
            raise error

        files = []
        for directory, _, names in storage_root.walk(on_error=fail):
            for name in names:
                path = directory / name
                info = path.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    files.append(
                        StoredSource(
                            path.relative_to(storage_root).as_posix(),
                            info.st_size,
                            datetime.fromtimestamp(info.st_mtime, timezone.utc),
                        )
                    )
        return sorted(files, key=lambda file: file.path)

    def measure_source_file(
        self, vault_id: str, storage_root: Path, source_path: str, listed: StoredSource
    ) -> int:
        return listed.size

    def remove_created_source(
        self, vault_id: str, storage_root: Path, source_path: str, version: str
    ) -> None:
        _assert_plain_vault_relative(source_path)
        dest = storage_root / source_path
        _assert_not_symlinked(dest, source_path)
        resolve_and_assert_within_root(dest, storage_root, display=source_path)
        if _file_version(dest.stat(follow_symlinks=False)) != version:
            raise OSError("retained file changed before cleanup")
        dest.unlink()

    def delete_source_tree(self, vault_id: str, storage_root: Path | None) -> None:
        # Guard the (config-authorable) storage_root against escaping the bound
        # vault root before the recursive delete, then remove it. Idempotent: an
        # already-absent tree resolves fine and the rmtree is skipped. The
        # teardown core only reaches this binding with a real storage_root; a None
        # (no filesystem locator) is a no-op.
        if storage_root is None:
            return
        resolved = resolve_and_assert_within_root(storage_root, self._vault_root)
        if resolved.exists():
            remove_tree_tolerating_concurrent_writer(resolved)


# The formats a document library is known to keep byte for byte. It rewrites
# Office packages; a format is added here only on evidence that it is left alone.
_VERBATIM_SUFFIXES = frozenset({".md", ".markdown"})


class DocumentStoreVaultSourceStore(VaultSourceStore):
    """The cloud document-store binding: a SharePoint library over Graph (CAS-ADR-043).

    The Graph adapter (the Azure-SDK import and the raw REST calls) lives in
    ``sage.vault_source_document_store`` and is reached only through this binding,
    keeping this port module free of any Azure import. The client is injected for
    tests; in the cloud profile the factory builds it eagerly so the managed
    identity resolves at startup, and otherwise it is built lazily on first use.
    """

    def __init__(
        self,
        config: StackDocumentStoreConfig,
        *,
        client: object | None = None,
        managed_identity: bool = True,
    ) -> None:
        self._config = config
        self._client = client
        self._managed_identity = managed_identity

    def _get_client(self) -> object:
        if self._client is None:
            from sage.vault_source_document_store import build_sharepoint_graph_client

            self._client = build_sharepoint_graph_client(
                self._config, managed_identity=self._managed_identity
            )
        return self._client

    def close(self) -> None:
        """Close the Graph client if one was built (eagerly or on first use).

        A no-op when the client was never constructed -- a lazily-bound store that
        served no request holds no transport to release.
        """
        client = self._client
        if client is not None and hasattr(client, "close"):
            client.close()

    def planned_source_path(self, vault_id: str, storage_root: Path, source_path: Path) -> str:
        # Every source is re-homed under ``imports/``: this binding has no
        # filesystem locator, so there is no "already inside the tree" case to
        # preserve. ``storage_root`` is unused, as it is for every other source
        # operation here.
        return f"imports/{safe_retained_name(source_path.name)}"

    def keeps_verbatim(self, source_path: str) -> bool:
        return PurePosixPath(source_path).suffix.lower() in _VERBATIM_SUFFIXES

    def retain_source(
        self,
        vault_id: str,
        storage_root: Path,
        source_path: Path,
        delivered_hash: str | None = None,
        claims: NameClaims = _NO_CLAIMS,
    ) -> str:
        # Every retain uploads to the document store: under this binding the
        # local tree is ephemeral, so the filesystem binding's "already-internal,
        # no copy" optimization is meaningless here. ``storage_root`` is unused --
        # the source is addressed by vault id and vault-relative path. UI-invisibility
        # stripping is a macOS-filesystem concern; a Graph upload of raw bytes
        # carries no xattr/chflag, so there is nothing to strip.
        #
        # The caller's digest when it has one, else a streamed one: the file
        # is never loaded here, since the upload streams it from its path.
        # A verbatim copy is confirmed by the store's own digest of it, so the file
        # is read once for both that and SAGE's.
        sent: str | None = None
        if self.keeps_verbatim(self.planned_source_path(vault_id, storage_root, source_path)):
            from sage.vault_source_document_store import source_digests

            with source_path.open("rb") as stream:
                found, sent = source_digests(stream)
            if delivered_hash is not None and found != delivered_hash:
                raise SourceChangedError(delivered_hash, found)
            content_hash = found
        else:
            content_hash = delivered_hash or hash_file(source_path)
        names = self.candidate_source_paths(vault_id, storage_root, source_path, content_hash)
        with _holding_name(vault_id, names[0]):
            # Different content under the first name: disambiguate with the hash.
            #
            # Note the limit of that comparison: it weighs the *incoming*
            # bytes against the bytes the store holds. For a format the store
            # rewrites at rest those can never be equal, so re-delivering such a
            # source reaches this line and lands a second copy. The binding
            # cannot do better -- it holds no record of what the stored copy was
            # made from -- so the reuse decision for those formats is taken by
            # the caller, which does hold that record, before it ever calls this
            # method (see ``planned_source_path``).
            for name in names:
                if not claims.bars(name) and self._keep_at(
                    vault_id,
                    name,
                    source_path,
                    content_hash,
                    sent=sent,
                    create=claims.may_create(name),
                    created=claims.created,
                ):
                    return name
            raise SourceNamesTakenError(names[0])

    def _keep_at(
        self,
        vault_id: str,
        rel: str,
        source_path: Path,
        content_hash: str,
        *,
        sent: str | None,
        create: bool,
        created: Callable[[str, str], None] | None = None,
    ) -> bool:
        """Have the item at ``rel`` hold the source's bytes; False when others have it.

        The store creates the item only if the name is free. An item already
        there is hashed at the store, streamed, and is never replaced. Without
        ``create`` a free name is left free, and the answer is False. ``sent`` is
        the file's digest as the store computes it, given when the new copy must
        be confirmed to hold the same bytes.
        """
        client = self._get_client()
        with span("store.stat"):
            free = client.source_item(vault_id, rel) is None  # type: ignore[attr-defined]
        if free:
            if not create:
                return False
            reported: list[str | None] = []
            versions: list[str] = []
            try:
                with span("store.upload"):
                    stored = client.upload_source(  # type: ignore[attr-defined]
                        vault_id,
                        rel,
                        source_path,
                        new=True,
                        created=versions.append,
                        reported=reported.append,
                    )
                if stored:
                    if sent is None or self._holds(vault_id, rel, content_hash, sent, reported[0]):
                        return True
                    # Withdrawn here and not left to the caller, whose own cleanup keeps
                    # a file that a document names. A document can name this one, when
                    # its copy had gone missing, and would then be read from it. Only a
                    # copy known to be wrong: another ingest may be using a good one.
                    if versions and self._withdraw(vault_id, rel, versions[0]):
                        versions.clear()
                    from sage.vault_source_document_store import SourceStoreRefusalError

                    raise SourceStoreRefusalError(
                        "the document store holds other bytes than the ones it was sent",
                        operation="confirm source",
                        target=f"{vault_id}/{rel}",
                        retryable=True,  # A damaged transfer may not be damaged again.
                    )
            finally:
                if versions and created is not None:
                    created(rel, versions[0])
        with span("store.collision_hash"):
            return client.hash_source_bytes(vault_id, rel) == content_hash  # type: ignore[attr-defined]

    def _withdraw(self, vault_id: str, rel: str, version: str) -> bool:
        """Remove a new copy that holds other bytes. Whether it is known to be gone."""
        try:
            self._get_client().recycle_source(vault_id, rel, version)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("Could not withdraw damaged source %s/%s", vault_id, rel)
            return False
        return True

    def _holds(
        self, vault_id: str, rel: str, content_hash: str, sent: str, reported: str | None
    ) -> bool:
        """Whether a new copy holds the bytes that were sent.

        The store's digest from its upload reply settles it. A store that gave
        none is read instead, streamed, for SAGE's own.
        """
        outcome = "absent" if reported is None else "match" if reported == sent else "mismatch"
        if (trace := current_trace()) is not None:
            trace.count(f"store.upload_hash.{outcome}", 1)
        if reported is not None:
            return outcome == "match"
        with span("store.confirm"):
            return self._get_client().hash_source_bytes(vault_id, rel) == content_hash  # type: ignore[attr-defined]

    def write_source(
        self, vault_id: str, storage_root: Path, source_path: str, source_file: Path
    ) -> str:
        # A streamed upload to the named key. The store's own create-or-replace
        # on a path is the whole primitive here; ``storage_root`` is unused, as
        # it is for every other source operation under this binding.
        #
        # The shape check is not redundant with the filesystem binding's: there
        # is no local tree here for a resolver to catch an escape against, and
        # the client's URL builder leaves ``/`` and ``..`` as they are -- so
        # without it the port's containment promise would have no implementation
        # at all on this side.
        _assert_plain_vault_relative(source_path)
        client = self._get_client()
        with _holding_name(vault_id, source_path):
            client.upload_source(vault_id, source_path, source_file)  # type: ignore[attr-defined]
        # The as-stored digest is a streamed read of the copy, and this is the
        # one binding where that read still belongs: the store rewrites some
        # formats at rest and reports no SHA-256 of its own, so what it now
        # holds cannot be known from what was sent.
        return client.hash_source_bytes(vault_id, source_path)  # type: ignore[attr-defined]

    def source_exists(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        return self._get_client().source_item(vault_id, source_path) is not None  # type: ignore[attr-defined]

    def source_is_symlink(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        # An item in a document library is a stored object, and nothing in this
        # binding's write path can produce a link at the key it writes, so no
        # retained source's final component is ever one. Scoped to that leaf,
        # which is all this method claims: the store does have a shortcut
        # concept, and a shortcut standing in for a *folder* on the way to a key
        # is not answered here any more than a symlinked ancestor is on the
        # filesystem binding. Answered without a lookup because the answer is a
        # property of the store, not of any item: a round-trip could only return
        # the same constant more expensively, and an absent item would then be
        # indistinguishable from a present one.
        return False

    def source_is_out_of_root(self, vault_id: str, storage_root: Path, source_path: str) -> bool:
        # The shape of the path is the whole containment question on this side.
        # There is no local tree for a resolver to walk, and the client's URL
        # builder leaves ``/`` and ``..`` as they are, so the shape check is what
        # this binding's ``write_source`` refuses on -- and running it here is
        # what keeps the answer and the refusal one fact rather than two.
        #
        # Scoped to the key, as ``source_is_symlink`` is scoped to the leaf: the
        # store has a shortcut concept, and a folder shortcut standing in for a
        # segment on the way to a key is not answered here, any more than a
        # linked ancestor is answered by that method. Answered without a lookup,
        # since the path alone decides it -- a round-trip could only return the
        # same answer more expensively.
        try:
            _assert_plain_vault_relative(source_path)
        except VaultRootEscapeError:
            return True
        return False

    def open_source(self, vault_id: str, storage_root: Path, source_path: str) -> OpenedSource:
        return self._get_client().open_source_bytes(vault_id, source_path)  # type: ignore[attr-defined]

    def read_source(self, vault_id: str, storage_root: Path, source_path: str) -> bytes:
        return self._get_client().read_source_bytes(vault_id, source_path)  # type: ignore[attr-defined]

    def iter_source(self, vault_id: str, storage_root: Path, source_path: str) -> Iterator[bytes]:
        yield from self._get_client().stream_source_bytes(vault_id, source_path)  # type: ignore[attr-defined]

    def hash_source(self, vault_id: str, storage_root: Path, source_path: str) -> str:
        return self._get_client().hash_source_bytes(vault_id, source_path)  # type: ignore[attr-defined]

    def source_locations(self, storage_root: Path, paths: list[str]) -> dict[str, str]:
        return {path: path for path in paths}

    def matches_any_name(self, storage_root: Path, source_path: str, names: list[str]) -> bool:
        return bool(names)

    def safe_after_removal(
        self, vault_id: str, storage_root: Path, source_path: str, version: str
    ) -> bool:
        # If-Match prevents an in-flight delete from removing a different item.
        item = self._get_client().source_item(vault_id, source_path)  # type: ignore[attr-defined]
        if item is None:
            return True
        current = item.get("eTag")
        return (
            isinstance(current, str)
            and bool(current.strip())
            and current != "*"
            and current != version
        )

    def list_source_files(self, vault_id: str, storage_root: Path) -> list[StoredSource]:
        client = self._get_client()
        return [
            StoredSource(
                entry["path"],
                entry["size"],
                datetime.fromisoformat(entry["modified_at"]),
                version=entry.get("eTag"),
                item_id=entry.get("id"),
            )
            for entry in client.list_sources(vault_id, strict=True)  # type: ignore[attr-defined]
        ]

    def measure_source_file(
        self, vault_id: str, storage_root: Path, source_path: str, listed: StoredSource
    ) -> int:
        # Office item metadata can carry a stale size. Measure the actual
        # response, refusing a changed item or an incomplete download.
        client = self._get_client()

        def version() -> tuple[str, str | None]:
            item = client.source_item(vault_id, source_path)  # type: ignore[attr-defined]
            if item is None:
                raise OSError("listed source disappeared")
            tag = item.get("eTag")
            item_id = item.get("id")
            if (
                not isinstance(tag, str)
                or not tag.strip()
                or tag == "*"
                or (listed.version is not None and listed.version != tag)
                or (listed.item_id is not None and listed.item_id != item_id)
            ):
                raise OSError("listed source version is missing or changed")
            modified = item.get("lastModifiedDateTime")
            try:
                timestamp = datetime.fromisoformat(modified)
            except (TypeError, ValueError) as exc:
                raise OSError("listed source has no verifiable modification time") from exc
            if timestamp != listed.modified_at:
                raise OSError("listed source changed during measurement")
            return tag, item_id

        before = version()
        with client.open_source_bytes(vault_id, source_path) as opened:  # type: ignore[attr-defined]
            count = sum(len(chunk) for chunk in opened)
            if count != opened.size:
                raise OSError("incomplete source download")
        if version() != before:
            raise OSError("listed source changed during measurement")
        return count

    def remove_created_source(
        self, vault_id: str, storage_root: Path, source_path: str, version: str
    ) -> None:
        self._get_client().recycle_source(vault_id, source_path, version)  # type: ignore[attr-defined]

    def delete_source_tree(self, vault_id: str, storage_root: Path | None) -> None:
        # The document store addresses the vault's tree by id, not by a filesystem
        # path: a single Graph folder delete removes the whole vault folder and
        # every retained source server-side. ``storage_root`` is unused
        # (None under this binding, which has no filesystem locator). Idempotent --
        # a missing folder is tolerated by the client.
        self._get_client().delete_tree(vault_id)  # type: ignore[attr-defined]

    def download_url(self, vault_id: str, storage_root: Path, source_path: str) -> str | None:
        """Return a short-lived pre-authenticated download URL for a retained source.

        Delegates to the Graph adapter, which reads the driveItem's
        ``@microsoft.graph.downloadUrl`` -- a pre-authenticated, time-limited URL
        that needs no bearer token -- so the browser fetches the bytes directly
        from SharePoint. Returns ``None`` when the source is absent from the store.
        ``storage_root`` is unused (the source is addressed by vault id and
        vault-relative path), mirroring the other source operations.
        """
        return self._get_client().source_download_url(vault_id, source_path)  # type: ignore[attr-defined]


def build_stack_vault_source_store(
    stack_config: SageCoreConfig,
    *,
    vault_root: Path | None = None,
    managed_identity: bool = False,
) -> VaultSourceStore:
    """Construct the stack-wide vault-source store (CAS-ADR-043).

    Dispatch contract (mirrors :func:`sage.storage_binding.build_stack_storage_provisioner`):
      1. ``SAGE_TEST_VAULT_SOURCE_BACKEND`` set -> that backend (env override,
         topmost so the test suite can pin the filesystem binding process-wide
         while a committed config selects the document store)
      2. ``stack.vault_source_backend == "filesystem"`` -> the filesystem
         binding under ``vault_root`` (defaulting to ``default_vault_root()``)
      3. ``stack.vault_source_backend == "document_store"`` -> the document-store
         binding (stubbed in this slice)

    An unrecognized env value fails loud: a typo'd override silently falling
    through to the configured backend could send retained source files to
    the wrong store.

    ``vault_root`` is the filesystem binding's root. The transport lifespans
    pass the root they resolved from ``--vault-root`` / ``SAGE_VAULT_ROOT`` / the
    default; callers that pass nothing get ``default_vault_root()``. The
    document-store binding ignores it. ``managed_identity`` is the cloud
    profile's selector: for the document-store binding it builds the Graph client
    eagerly so the managed identity (and its Azure SDK) resolves at startup,
    mirroring the storage binding's managed-identity path; it is a no-op for the
    filesystem binding.
    """
    backend = os.environ.get(VAULT_SOURCE_BACKEND_ENV_VAR) or stack_config.vault_source_backend
    if backend not in _VALID_BACKENDS:
        raise ValueError(
            f"Unknown vault-source backend {backend!r} (from "
            f"{VAULT_SOURCE_BACKEND_ENV_VAR}); expected one of {_VALID_BACKENDS}."
        )
    if backend == "document_store":
        client = None
        if managed_identity:
            from sage.vault_source_document_store import build_sharepoint_graph_client

            client = build_sharepoint_graph_client(
                stack_config.document_store, managed_identity=True
            )
        return DocumentStoreVaultSourceStore(
            stack_config.document_store,
            client=client,
            managed_identity=managed_identity,
        )
    from sage.vault_management import default_vault_root

    root = vault_root if vault_root is not None else default_vault_root()
    return FilesystemVaultSourceStore(root)


# Characters a retained basename may not carry: controls, and those a shell
# acts on even inside double quotes or at a word's start. A caller-chosen name
# reaches other callers as a download filename, which some place in commands.
_UNSAFE_NAME_CHARS = re.compile(r"[\x00-\x1f\x7f`$;&|<>*?!'\"\\]")


def safe_retained_name(name: str) -> str:
    """``name`` restricted to a form safe to hand to another caller.

    Each unsafe character becomes ``_``, and leading dashes, dots and spaces are
    removed so the name can be read as neither an option nor a hidden file. A
    stem left with no letter or digit becomes ``source``; the suffix keeps its
    restricted form. Idempotent.
    """
    path = PurePosixPath(_UNSAFE_NAME_CHARS.sub("_", name.replace("/", "_")))
    stem, suffix = path.stem.lstrip("-. "), path.suffix
    if not any(c.isalnum() for c in stem):
        stem = "source"
    return f"{stem}{suffix}"
