"""Pending-transfer store for the caller-local byte channel.

Under the cloud profile the SAGE server cannot see the calling client's
filesystem, so the path-bearing tools cannot move file bytes themselves.
Instead, the authenticated call mints a short-lived, one-time,
direction-scoped transfer token here and returns a structured recipe; the
caller's environment delivers or fetches the bytes against the token-gated
transfer endpoints, and (for uploads) an authenticated completion call
redeems the token against the staged bytes. The bytes therefore ride an
ordinary HTTP body between the caller's machine and this process -- never a
tool-call payload -- while the tool contract above stays profile-invariant
(CAS-ADR-042 constraint 1).

The store is process-local by design: entries live minutes, secure only one
exchange each, and die harmlessly with the process. The deployment pins the
server to a single replica for the same reason the ingestion queue and
document locks are in-process; a horizontally scaled deployment would need to
externalize this state.

Tokens are composite (``<transfer_id>.<secret>``) so the upload endpoint can
identify the pending transfer from the token header alone, and they are never
stored at rest -- only their SHA-256 digests -- so the store's contents cannot
be replayed. Redemption compares digests in constant time.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import tempfile
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal

from sage.api.errors import (
    SourceDigestMismatchError,
    TransferAlreadyStagedError,
    TransferNotStagedError,
    TransferRefusalLimitError,
    TransferTokenInvalidError,
)
from sage.config import StackTransferConfig
from sage.models.coverage import ProcessingCoverage
from sage.models.schemas import canonicalize_sha256
from sage.services.caller_paths import caller_basename, caller_path_is_absolute

if TYPE_CHECKING:
    from sage.models.schemas import DownloadRecipe, UploadRecipe

#: Header carrying the upload token on the transfer endpoint's PUT leg.
UPLOAD_TOKEN_HEADER = "X-Upload-Token"  # noqa: S105 -- header *name*, not a credential

#: Header carrying the download token on the transfer endpoint's GET leg.
DOWNLOAD_TOKEN_HEADER = "X-Download-Token"  # noqa: S105 -- header *name*, not a credential

#: Ceiling on a single transfer body. Its own knob, separate from the
#: export-side inline-content ceiling in ``sage.services.documents``: this
#: bounds a file moved through the transfer endpoints, not a base64-inlined
#: tool response. Overridable via ``SAGE_MAX_TRANSFER_BYTES``.
DEFAULT_MAX_TRANSFER_BYTES = 100 * 1024 * 1024


#: The refusal limit a token minted without one survives -- the stack
#: config's own default, so the store and the configuration cannot disagree.
_DEFAULT_MAX_REFUSED_DELIVERIES: int = StackTransferConfig.model_fields[
    "max_refused_deliveries"
].default


def max_transfer_bytes() -> int:
    """Return the transfer byte ceiling, honoring the env override."""
    raw = os.environ.get("SAGE_MAX_TRANSFER_BYTES")
    if raw is None:
        return DEFAULT_MAX_TRANSFER_BYTES
    return int(raw)


#: Ceiling on one batch upload's whole request body, its multipart framing
#: included. Overridable via ``SAGE_MAX_BATCH_UPLOAD_BYTES``.
DEFAULT_MAX_BATCH_UPLOAD_BYTES = 500 * 1024 * 1024


def max_batch_upload_bytes() -> int:
    """Return the batch upload byte ceiling, honoring the env override."""
    raw = os.environ.get("SAGE_MAX_BATCH_UPLOAD_BYTES")
    if raw is None:
        return DEFAULT_MAX_BATCH_UPLOAD_BYTES
    return int(raw)


def staging_name(filename: str | None, fallback: str) -> str:
    """Reduce a server-owned name to a safe basename for temp staging.

    ``Path(...).name`` strips any directory components, so a path-shaped
    name cannot escape the staging directory. Degenerate inputs whose
    basename is empty or a directory reference (``""``, ``"."``, ``".."``)
    fall back to the synthetic name rather than resolving to the staging
    directory itself and failing with an unstructured OS error.

    This process's own ``Path`` semantics, which is what the remaining
    callers want: a vault-relative source path and two server-generated
    download names. A name the *caller* authored reduces through
    ``sage.services.caller_paths.caller_basename`` instead, because which
    characters separate components is the reading platform's business.
    """
    name = Path(filename).name if filename else ""
    if name in ("", ".", ".."):
        return fallback
    return name


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class MintedTransfer:
    """What a mint hands back to the recipe builder: the only place the
    bearer token exists in the clear."""

    transfer_id: str
    token: str
    expires_at: datetime
    #: A digest whose meaning follows the direction. On a download, the hash of
    #: the bytes redemption will serve, which the recipe promises. On an upload,
    #: the digest the token was bound to at mint, or ``None`` for a token that
    #: admits any bytes.
    content_hash: str | None = None
    content_size: int | None = None


@dataclass
class PendingTransfer:
    """One in-flight transfer, keyed by its public transfer id.

    Holds the token digest (never the token), the direction and vault the
    token is scoped to, and the per-direction payload: uploads carry a
    staging directory the endpoint streams into; downloads carry either the
    retained source's vault-relative path or a spooled projection file.
    """

    transfer_id: str
    token_digest: str
    direction: Literal["upload", "download"]
    vault_id: str
    expires_at: datetime
    staging_dir: Path
    filename: str = ""
    #: The path the caller named when this upload was minted, from which
    #: ``filename`` is derived. Redemption substitutes the staged path for it
    #: everywhere downstream, so it is kept here for the one consumer that must
    #: not report a server-side location -- see ``IngestionService.ingest``'s
    #: ``caller_source``. Empty only on a download entry, which has no such path.
    declared_source: str = ""
    #: The digest an upload token was bound to at mint, in canonical form, or
    #: ``None`` for a token that admits any bytes. Held here rather than on
    #: the token so the binding cannot be presented separately from it.
    bound_sha256: str | None = None
    #: How many refused deliveries an upload entry survives, fixed at mint so
    #: a configuration change never alters a live token's terms; and how many
    #: it has had. See :meth:`TransferStore.refuse_upload`.
    max_refused_deliveries: int = _DEFAULT_MAX_REFUSED_DELIVERIES
    refused_deliveries: int = 0
    state: Literal["pending_bytes", "streaming", "bytes_staged"] = "pending_bytes"
    staged_size: int | None = None
    staged_sha256: str | None = None
    kind: Literal["", "source", "projection"] = ""
    document_id: str = ""
    source_path: str = ""
    content_hash: str = ""
    content_size: int = 0
    spool_path: Path | None = field(default=None)

    @property
    def staged_path(self) -> Path:
        """Where the upload endpoint streams this transfer's bytes."""
        return self.staging_dir / self.filename

    def cleanup(self) -> None:
        """Remove the staging directory; safe to call more than once."""
        shutil.rmtree(self.staging_dir, ignore_errors=True)


class TransferStore:
    """Process-local registry of pending transfers.

    All state transitions run under one lock; the critical sections are
    synchronous dict operations, so the store is safe to call from async
    request handlers and synchronous tool code alike. Expired entries are
    reclaimed lazily -- every public operation sweeps first -- so no
    background task is needed for a population that lives minutes.
    """

    def __init__(
        self,
        now: Callable[[], datetime] = _utcnow,
        staging_root: Path | None = None,
    ) -> None:
        self._now = now
        self._staging_root = staging_root
        self._entries: dict[str, PendingTransfer] = {}
        self._lock = threading.Lock()

    # -- minting ---------------------------------------------------------

    def mint_upload(
        self,
        vault_id: str,
        source: str,
        ttl_seconds: int,
        sha256: str | None = None,
        max_refused_deliveries: int = _DEFAULT_MAX_REFUSED_DELIVERIES,
    ) -> MintedTransfer:
        """Mint an upload token bound to one vault and one caller-named source.

        ``sha256``, when given, binds the token to the digest of the bytes it
        will admit: the byte leg refuses anything else through
        :meth:`check_bound_digest`. The binding is what leaves a disclosed
        token worthless to a holder without the exact file.

        ``max_refused_deliveries`` is how many refused deliveries the token
        survives before :meth:`refuse_upload` reclaims it.

        Takes the path the caller named and derives the staged basename from it,
        rather than accepting the two spellings separately. The entry needs both
        — the basename to stage under, the caller's path to name in a refusal —
        and they are the same value at different reductions, so deriving one
        from the other is what keeps them from disagreeing and makes an entry
        without a caller-facing spelling unrepresentable.

        The reduction is the caller-aware one, and this is the only name in
        this module derived from a path this process did not author -- the
        other three reduce a vault-relative source path and two
        server-generated download names. The separator a path splits on is
        the reading platform's business, so the server's own would leave a
        Windows caller's upload staged -- and retained -- under its entire
        path. (The batch upload page reduces a caller-authored name too, but
        a browser sends a bare filename rather than a path, and it does not
        reach this channel.)
        """
        with self._lock:
            self._sweep_locked()
            minted, entry = self._new_entry_locked(
                direction="upload", vault_id=vault_id, ttl_seconds=ttl_seconds
            )
            entry.filename = caller_basename(source, "transfer_source")
            entry.declared_source = source
            entry.max_refused_deliveries = max_refused_deliveries
            if sha256 is not None:
                entry.bound_sha256 = canonicalize_sha256(sha256)
        minted.content_hash = entry.bound_sha256
        return minted

    def mint_download_source(
        self,
        vault_id: str,
        document_id: str,
        source_path: str,
        filename: str,
        content_hash: str,
        content_size: int,
        ttl_seconds: int,
    ) -> MintedTransfer:
        """Mint a download token for a retained source file.

        The bytes stay in the vault-source store until redemption; the entry
        records only the vault-relative path the endpoint will stream from.
        """
        with self._lock:
            self._sweep_locked()
            minted, entry = self._new_entry_locked(
                direction="download", vault_id=vault_id, ttl_seconds=ttl_seconds
            )
            entry.kind = "source"
            entry.document_id = document_id
            entry.source_path = source_path
            entry.filename = staging_name(filename, "download")
            entry.content_hash = content_hash
            entry.content_size = content_size
        minted.content_hash = content_hash
        minted.content_size = content_size
        return minted

    def mint_download_projection(
        self,
        vault_id: str,
        document_id: str,
        filename: str,
        text: str,
        ttl_seconds: int,
    ) -> MintedTransfer:
        """Mint a download token for a projection, spooled at mint time.

        The projection text is materialized into the entry's staging
        directory immediately, so redemption streams a stable byte sequence
        whose hash and size the recipe already promised.
        """
        raw = text.encode("utf-8")
        content_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
        with self._lock:
            self._sweep_locked()
            minted, entry = self._new_entry_locked(
                direction="download", vault_id=vault_id, ttl_seconds=ttl_seconds
            )
            entry.kind = "projection"
            entry.document_id = document_id
            entry.filename = staging_name(filename, "projection.md")
            entry.content_hash = content_hash
            entry.content_size = len(raw)
            spool = entry.staging_dir / entry.filename
            spool.write_bytes(raw)
            entry.spool_path = spool
        minted.content_hash = content_hash
        minted.content_size = len(raw)
        return minted

    # -- upload leg ------------------------------------------------------

    def begin_upload(self, token: str) -> PendingTransfer:
        """Validate an upload token and open the entry for byte delivery."""
        with self._lock:
            self._sweep_locked()
            entry = self._validated_locked(token, "upload")
            if entry.state != "pending_bytes":
                raise TransferAlreadyStagedError(entry.transfer_id)
            entry.state = "streaming"
            return entry

    def check_bound_digest(self, transfer_id: str, sha256: str) -> None:
        """Refuse delivered bytes whose digest is not the one the token was bound to.

        Called by the byte leg once the body has been read and before
        :meth:`finish_upload` records it, so a refusal leaves the entry
        streaming and the caller's rollback -- :meth:`refuse_upload` -- returns
        the token to retryable with nothing staged. An unbound entry admits
        any digest.

        Compared in constant time, as token redemption is. The refusal names
        only the digest just presented: the bound one would tell the holder of
        a leaked token which file to send.
        """
        delivered = canonicalize_sha256(sha256)
        with self._lock:
            entry = self._entries.get(transfer_id)
            if entry is None or entry.bound_sha256 is None:
                return
            bound = entry.bound_sha256
        if not hmac.compare_digest(bound, delivered):
            raise SourceDigestMismatchError(delivered, transfer_id=transfer_id)

    def finish_upload(self, transfer_id: str, size: int, sha256: str) -> None:
        """Record a completed byte delivery; the entry now awaits consumption."""
        with self._lock:
            entry = self._entries.get(transfer_id)
            if entry is None or entry.state != "streaming":
                raise TransferTokenInvalidError()
            entry.state = "bytes_staged"
            entry.staged_size = size
            entry.staged_sha256 = sha256

    def fail_upload(self, transfer_id: str) -> None:
        """Roll a byte delivery that failed on the server's side back to retryable.

        The failure is not the presenter's, so it costs the token nothing; a
        delivery the endpoint *refused* goes through :meth:`refuse_upload`.
        """
        with self._lock:
            entry = self._entries.get(transfer_id)
            if entry is None:
                return
            self._roll_back_locked(entry)

    def refuse_upload(self, transfer_id: str) -> None:
        """Roll a refused byte delivery back, and count it against the token.

        A refused delivery stages nothing and does not spend the token, so a
        caller who sent the wrong file retries on the same one. Left
        unbounded, that would let a holder of a disclosed token stream up to
        the transfer ceiling again and again until the token lapsed, so the
        refusal that reaches the entry's limit reclaims the transfer instead
        -- the entry and its staging directory go, as the expiry sweep takes
        them -- and the token is thereafter unknown.

        Raises :class:`TransferRefusalLimitError` when this refusal exhausted
        the token. Called while the refusal that prompted it is being
        handled, so the underlying refusal travels as the raised error's
        context.
        """
        with self._lock:
            entry = self._entries.get(transfer_id)
            if entry is None:
                return
            self._roll_back_locked(entry)
            entry.refused_deliveries += 1
            if entry.refused_deliveries < entry.max_refused_deliveries:
                return
            self._entries.pop(transfer_id)
        entry.cleanup()
        raise TransferRefusalLimitError(transfer_id, entry.max_refused_deliveries)

    def consume_upload(self, token: str, vault_id: str) -> PendingTransfer:
        """Redeem an upload token against its staged bytes and pop the entry.

        The caller owns the returned entry's staging directory: it must
        ``cleanup()`` after ingesting the staged file, or hand the entry back
        through :meth:`return_upload` if the work it redeemed for did not
        happen.
        """
        with self._lock:
            self._sweep_locked()
            entry = self._validated_locked(token, "upload", vault_id)
            if entry.state != "bytes_staged":
                raise TransferNotStagedError(entry.transfer_id)
            return self._entries.pop(entry.transfer_id)

    def return_upload(self, entry: PendingTransfer) -> None:
        """Put a redeemed entry back, staged bytes intact, so it redeems again.

        The counterpart to :meth:`consume_upload` for work that redeemed a
        token and then could not complete -- a store that refused the bytes it
        was handed, a request cancelled mid-flight. Distinct from
        :meth:`fail_upload`, which rolls a *byte delivery* back: that one
        deletes the partial staging file and reopens the entry for another
        ``PUT``, because the bytes are what failed. Here the bytes arrived
        intact and only the work failed, so the same token redeems the same
        staged file and the caller repeats no byte leg.

        The entry's ``expires_at`` is deliberately not extended. A returned
        token is the original one, with the window it was minted for; a
        failure that kept resetting the clock would let an entry outlive the
        sweep indefinitely.

        Reclamation is lazy, as it is for an entry that was never redeemed:
        expiry makes the staging directory *eligible* to be swept, and the
        next store operation is what sweeps it. A process that takes no
        further transfer action holds a returned entry's bytes past its
        window -- the same property an unredeemed entry already has, and the
        reason the store needs no background task.
        """
        with self._lock:
            self._entries[entry.transfer_id] = entry

    # -- download leg ----------------------------------------------------

    def redeem_download(self, token: str, transfer_id: str | None = None) -> PendingTransfer:
        """Redeem a download token and pop the entry (one-time at redemption).

        ``transfer_id``, when given (the download URL carries it), must agree
        with the token's own id; a mismatch refuses without consuming the
        token. For projection downloads the caller must ``cleanup()`` the
        returned entry after streaming its spool file.
        """
        with self._lock:
            self._sweep_locked()
            entry = self._validated_locked(token, "download")
            if transfer_id is not None and transfer_id != entry.transfer_id:
                raise TransferTokenInvalidError()
            return self._entries.pop(entry.transfer_id)

    # -- internals -------------------------------------------------------

    def _new_entry_locked(
        self, direction: Literal["upload", "download"], vault_id: str, ttl_seconds: int
    ) -> tuple[MintedTransfer, PendingTransfer]:
        transfer_id = secrets.token_urlsafe(8)
        while transfer_id in self._entries:
            transfer_id = secrets.token_urlsafe(8)
        # Composite token: the id half routes (the upload endpoint has only
        # the header to identify the entry); the secret half authenticates.
        token = f"{transfer_id}.{secrets.token_urlsafe(32)}"
        expires_at = self._now() + timedelta(seconds=ttl_seconds)
        if self._staging_root is not None:
            self._staging_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(
            tempfile.mkdtemp(
                prefix="sage-transfer-",
                dir=str(self._staging_root) if self._staging_root else None,
            )
        )
        entry = PendingTransfer(
            transfer_id=transfer_id,
            token_digest=_digest(token),
            direction=direction,
            vault_id=vault_id,
            expires_at=expires_at,
            staging_dir=staging_dir,
        )
        self._entries[transfer_id] = entry
        return MintedTransfer(transfer_id, token, expires_at), entry

    @staticmethod
    def _roll_back_locked(entry: PendingTransfer) -> None:
        entry.staged_path.unlink(missing_ok=True)
        entry.state = "pending_bytes"
        entry.staged_size = None
        entry.staged_sha256 = None

    def _validated_locked(
        self,
        token: str,
        direction: Literal["upload", "download"],
        vault_id: str | None = None,
    ) -> PendingTransfer:
        transfer_id, _, _secret = token.partition(".")
        entry = self._entries.get(transfer_id) if _secret else None
        if (
            entry is None
            or not hmac.compare_digest(entry.token_digest, _digest(token))
            or entry.direction != direction
            or (vault_id is not None and entry.vault_id != vault_id)
        ):
            raise TransferTokenInvalidError()
        return entry

    def _sweep_locked(self) -> None:
        # Reclamation is destruction, and that is what makes an expired
        # handshake unresumable: the staging directory goes with the entry,
        # so bytes already delivered are no more recoverable than bytes never
        # sent. That is the intended shape -- a lapsed token is re-minted by
        # re-issuing the originating call, and resumable sessions are
        # deliberately unspecified (CAS-ADR-045). Retaining bytes for a grace
        # redemption would need a state the store does not have and an error
        # surface that tells expired from unknown, which
        # TransferTokenInvalidError deliberately refuses to be.
        # ``expires_at`` is the first instant a token no longer redeems.
        now = self._now()
        expired = [tid for tid, e in self._entries.items() if e.expires_at <= now]
        for tid in expired:
            entry = self._entries.pop(tid)
            shutil.rmtree(entry.staging_dir, ignore_errors=True)


# Process-wide store, resolved lazily the same way the stack config is
# (one instance per process; tests reset it around each case).
_transfer_store: TransferStore | None = None


def get_transfer_store() -> TransferStore:
    """Return the process-wide transfer store, creating it on first use."""
    global _transfer_store
    if _transfer_store is None:
        _transfer_store = TransferStore()
    return _transfer_store


def reset_transfer_store() -> None:
    """Drop the process-wide store; staged state is reclaimed by TTL sweep."""
    global _transfer_store
    _transfer_store = None


# -- recipe builders -------------------------------------------------------
#
# The tool layer calls these where it would otherwise touch a caller-local
# path it cannot reach. Each builder mints against the process-wide store
# using the stack config's transfer coordinates and returns the structured
# recipe the caller's environment executes verbatim.


def _transfer_coordinates() -> tuple[str, int, int]:
    """Resolve (public base URL, token TTL, refusal limit) from the stack config.

    Raises :class:`sage.api.errors.TransferEndpointNotConfiguredError` when
    the deployment declares no public base URL -- minting a recipe whose URL
    cannot work would strand the caller, so the gap fails loud here.
    """
    from sage.api.errors import TransferEndpointNotConfiguredError
    from sage.mcp_init import get_stack_config

    cfg = get_stack_config().transfer
    if not cfg.public_base_url:
        raise TransferEndpointNotConfiguredError()
    return cfg.public_base_url.rstrip("/"), cfg.token_ttl_seconds, cfg.max_refused_deliveries


def mint_upload_recipe(
    vault_id: str, sources: list[str], digests: Sequence[str | None] | None = None
) -> UploadRecipe:
    """Mint one upload leg per caller-local source and build the recipe.

    ``digests``, when given, is index-aligned with ``sources``: each leg's
    token is bound to its digest, or left unbound where the entry is ``None``,
    and the recipe echoes the binding so the caller can see what each leg
    will admit.
    """
    from sage.models.schemas import UploadRecipe, UploadRecipeItem

    base_url, ttl_seconds, max_refused_deliveries = _transfer_coordinates()
    store = get_transfer_store()
    items: list[UploadRecipeItem] = []
    leg_expiries: list[datetime] = []
    for source, sha256 in zip(
        sources, digests if digests is not None else [None] * len(sources), strict=True
    ):
        minted = store.mint_upload(
            vault_id,
            source,
            ttl_seconds,
            sha256=sha256,
            max_refused_deliveries=max_refused_deliveries,
        )
        leg_expiries.append(minted.expires_at)
        items.append(
            UploadRecipeItem(
                source=source,
                transfer_id=minted.transfer_id,
                token=minted.token,
                url=f"{base_url}/upload",
                sha256=minted.content_hash,
            )
        )
    return UploadRecipe(
        # Each leg's window opens at its own mint, so a batch carries a spread
        # of them while the recipe names one instant. The earliest governs:
        # naming any later one over-promises for every leg minted before it,
        # and a caller delivering bytes at the named instant would find the
        # first leg already lapsed.
        expires_at=min(leg_expiries),
        max_bytes=max_transfer_bytes(),
        uploads=items,
    )


def mint_download_recipe_for_source(
    vault_id: str,
    document_id: str,
    source_path: str,
    content_hash: str,
    content_size: int,
    write_to_path: str,
    processing_coverage: ProcessingCoverage | None = None,
) -> DownloadRecipe:
    """Mint a download recipe for a retained source file."""
    from sage.models.schemas import DownloadRecipe

    base_url, ttl_seconds, _ = _transfer_coordinates()
    filename = recipe_filename(source_path)
    minted = get_transfer_store().mint_download_source(
        vault_id,
        document_id=document_id,
        source_path=source_path,
        filename=filename,
        content_hash=content_hash,
        content_size=content_size,
        ttl_seconds=ttl_seconds,
    )
    return DownloadRecipe(
        processing_coverage=processing_coverage or ProcessingCoverage(),
        url=f"{base_url}/download/{minted.transfer_id}",
        token=minted.token,
        transfer_id=minted.transfer_id,
        expires_at=minted.expires_at,
        content_hash=content_hash,
        content_size=content_size,
        filename=filename,
        write_to_path=write_to_path,
    )


def mint_download_recipe_for_projection(
    vault_id: str,
    document_id: str,
    text: str,
    write_to_path: str,
    processing_coverage: ProcessingCoverage | None = None,
) -> DownloadRecipe:
    """Mint a download recipe for a projection, spooled at mint time."""
    from sage.models.schemas import DownloadRecipe

    base_url, ttl_seconds, _ = _transfer_coordinates()
    filename = f"{document_id}.md"
    minted = get_transfer_store().mint_download_projection(
        vault_id,
        document_id=document_id,
        filename=filename,
        text=text,
        ttl_seconds=ttl_seconds,
    )
    return DownloadRecipe(
        processing_coverage=processing_coverage or ProcessingCoverage(),
        url=f"{base_url}/download/{minted.transfer_id}",
        token=minted.token,
        transfer_id=minted.transfer_id,
        expires_at=minted.expires_at,
        content_hash=minted.content_hash,
        content_size=minted.content_size,
        filename=filename,
        write_to_path=write_to_path,
    )


# -- the caller-local delivery gate ----------------------------------------
#
# Every operation that reads bytes from the caller's filesystem faces the same
# question in the same order: is this call's delivery shape well formed, can
# this process reach the paths it names, and if it cannot, what recipe does
# the caller's environment run before calling back? The answer turns on where
# the caller sits relative to the server, which callers of every request
# surface share, so the gate is applied by the service beneath those surfaces
# (CAS-ADR-052): the service returns a recipe *instead of* doing the work, as
# the download side returns its recipe in place of the bytes. It is expressed
# once here.
#
# The gate is one context-managed call rather than a set of helpers on
# purpose. Separate validate/plan/redeem helpers can each be omitted
# independently, and an omission is exactly the drift this exists to prevent:
# a tool would silently publish a narrower or wider delivery contract than its
# siblings. There is no way to reach the redeemed bytes without passing
# through the contract check and the reachability decision, because they are
# the same call.


@dataclass(frozen=True)
class DeliveryDeclaration:
    """One file's caller-declared delivery shape.

    Exactly one of ``source`` and ``transfer_token`` is populated: ``source``
    names a path, and ``transfer_token`` redeems bytes the caller's
    environment already delivered to the upload endpoint. Supplying both is
    ambiguous and supplying neither says nothing; the gate refuses both ways
    rather than resolving to whichever it happens to inspect first.

    ``sha256`` is the digest the caller declares for the file, independent of
    the shape. Where the gate mints for ``source``, the leg's token is bound
    to it; the declaration's other reader is the ingest, which holds the bytes
    it reads to the same digest on whichever arm they arrived by.
    """

    source: str | None = None
    transfer_token: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class ResolvedDelivery:
    """Where one declaration's bytes are, from this process's side of the gate."""

    #: The path to read: a redeemed token's staging location, or the caller's
    #: own path when this process shares its filesystem.
    path: str
    #: Whether the gate read this declaration's caller-named source as absolute
    #: on the machine that named it. Published rather than left to be
    #: recomputed: a consumer with no vault-relative reading of its source --
    #: a restore, which has no such reading of "the bytes to repair" -- has to
    #: refuse what the gate judged relative, and deriving that again at the
    #: call site is how the predicate came to differ between sites before. The
    #: reading is arm-dependent and this is the arm's own answer: absolute
    #: under either platform's conventions where the caller's environment
    #: writes, absolute under this platform's where this process does.
    #: ``True`` for a redeemed token, whose bytes are already staged and whose
    #: spelling carries no vault-relative reading to fall back on.
    #:
    #: Deliberately carries no default. Either answer is wrong somewhere --
    #: ``True`` would wave a relative source past a restore, ``False`` would
    #: refuse a staged one -- so a construction site added later has to decide
    #: rather than inherit.
    caller_absolute: bool
    #: The path the caller named, when it differs from ``path`` -- ``None``
    #: when the two agree. Offered rather than required: a consumer that
    #: reports a path back to the caller threads this down so a refusal names
    #: the caller's own spelling instead of a server-side staging location,
    #: which is what the ingest paths do with it. A consumer whose downstream
    #: accepts no such parameter leaves it unread and names the resolved path.
    declared_source: str | None = None


@dataclass(frozen=True)
class DeliveryPlan:
    """The gate's answer for one call's declarations.

    Exactly one side is populated. ``recipe`` means this process cannot reach
    the caller's paths and the bytes must be delivered before the work can
    run; the tool returns it and does nothing else. ``resolved`` means the
    call may proceed, and is index-aligned with the declarations it was built
    from.
    """

    recipe: UploadRecipe | None = None
    resolved: tuple[ResolvedDelivery, ...] = ()


@contextmanager
def caller_local_delivery(
    vault_id: str,
    declarations: Sequence[DeliveryDeclaration],
    consume: bool = True,
    *,
    source_parameter: str = "source",
) -> Iterator[DeliveryPlan]:
    """Apply the caller-local delivery gate to one call's declarations.

    ``source_parameter`` is the caller's own name for a declaration's path,
    carried into the delivery-shape refusals so they name what that caller can
    correct. The gate raises those before resolving anything that could tell
    its callers apart, so it is told the spelling rather than inferring it.

    ``consume=False`` reads the staged bytes without spending the token: every
    redeemed entry goes back on the way out of a *successful* block, exactly
    as it already does on a failing one, so the same token redeems again. It
    is for a caller that reads the bytes in order to report on them rather
    than to do the work they were delivered for -- a preview, which by
    definition leaves the real call still to make. Spending a token there
    would charge the caller a second byte leg for asking a question.

    Validates each declaration's delivery shape, decides whether this process
    can reach the caller's filesystem, and either mints an upload recipe or
    redeems the declared tokens. A redeemed transfer is consumed only if the
    block completes: its staging directory is reclaimed on the way out of a
    successful block, and on a failing one the entry goes back to the store
    with its staged bytes so the same token redeems again. A caller therefore
    repeats the byte leg only when the bytes themselves were the problem.

    An absolute path names a file on the *caller's* machine, readable here
    only when the two are co-located. When they are not, the gate mints a
    recipe rather than reading this process's own tree -- the caller's
    environment delivers the bytes and repeats the call with the recipe's
    tokens. A relative path is a vault-store reference the active binding
    resolves (CAS-ADR-043), so it is never minted for and is passed through
    unchanged.

    Which spellings count as absolute follows from whose machine the path
    names, and so differs between the two arms. Where this process cannot
    reach the caller, the source belongs to a machine whose conventions are
    not knowably this one's, and a spelling absolute under either flavour is
    absolute; where the two are co-located, the caller is this machine and its
    own semantics govern. The answer the gate reached is published on each
    resolved delivery so a consumer downstream reads it rather than deriving
    it again.

    Minting happens before any redemption, so a call the gate answers with a
    recipe consumes no token.

    Raises:
        AmbiguousIngestSourceError: a declaration carries both shapes.
        MissingIngestSourceError: a declaration carries neither.
        TransferTokenInvalidError: a token is unknown, expired, consumed, or
            scoped to another vault.
        TransferNotStagedError: a token's bytes have not been delivered yet.
        TransferEndpointNotConfiguredError: a recipe is due but the
            deployment declares no public base URL.
    """
    from sage.api.errors import AmbiguousIngestSourceError, MissingIngestSourceError
    from sage.mcp_init import caller_local_filesystem_reachable

    for declaration in declarations:
        if declaration.source is not None and declaration.transfer_token is not None:
            raise AmbiguousIngestSourceError(source_parameter=source_parameter)
        if declaration.source is None and declaration.transfer_token is None:
            raise MissingIngestSourceError(source_parameter=source_parameter)

    reachable = caller_local_filesystem_reachable()

    def _is_caller_absolute(source: str) -> bool:
        """Absoluteness as the arm that will read the path would judge it."""
        return Path(source).is_absolute() if reachable else caller_path_is_absolute(source)

    if not reachable:
        unreachable = [
            d for d in declarations if d.source is not None and _is_caller_absolute(d.source)
        ]
        if unreachable:
            yield DeliveryPlan(
                recipe=mint_upload_recipe(
                    vault_id, [d.source for d in unreachable], [d.sha256 for d in unreachable]
                )
            )
            return

    store = get_transfer_store()
    consumed: list[PendingTransfer] = []
    try:
        resolved: list[ResolvedDelivery] = []
        for declaration in declarations:
            if declaration.transfer_token is not None:
                entry = store.consume_upload(declaration.transfer_token, vault_id)
                consumed.append(entry)
                # The staged path is where the bytes are; the caller's own
                # path is what a refusal names back at it.
                resolved.append(
                    ResolvedDelivery(
                        path=str(entry.staged_path),
                        caller_absolute=True,
                        declared_source=entry.declared_source,
                    )
                )
            else:
                resolved.append(
                    ResolvedDelivery(
                        path=declaration.source,
                        caller_absolute=_is_caller_absolute(declaration.source),
                    )
                )
        yield DeliveryPlan(resolved=tuple(resolved))
    except BaseException:
        # The work the tokens were redeemed for did not happen, so they were
        # not spent: each entry goes back with its staged bytes, and the same
        # token redeems again. Otherwise a failure downstream of redemption --
        # a store refusing the bytes it was handed, most of all -- would make
        # the caller deliver them a second time to recover from a fault that
        # was never theirs. ``BaseException`` rather than ``Exception`` so a
        # cancelled request returns its tokens too.
        #
        # The window is the original one: ``return_upload`` does not extend
        # ``expires_at``, so a call that fails forever still expires on
        # schedule rather than pinning its staging directory.
        for entry in consumed:
            store.return_upload(entry)
        raise
    else:
        for entry in consumed:
            if consume:
                entry.cleanup()
            else:
                # Read, not spent. The same return path a failure takes, on
                # the success arm: the block did what it set out to do, and
                # what it set out to do was not the work the token was
                # delivered for.
                store.return_upload(entry)


def recipe_filename(source_path: str) -> str:
    """The filename a source download recipe names: the restricted basename.

    A document retained before names were restricted, or retained in place
    under the caller's own spelling, may carry characters another caller's
    shell would act on; the recipe hands that caller only the restricted form.
    """
    from sage.vault_source_binding import safe_retained_name

    return safe_retained_name(staging_name(source_path, "download"))
