"""Source-byte half of the vault-source-store filesystem binding (CAS-ADR-043).

The store owns the source files retained from each ingest, not just the vault
configuration declaration. These tests exercise the filesystem binding's
source-byte operations directly: retention on ingest (the ``imports/`` copy with
content-hash collision handling and CAS-ADR-016 UI-invisibility stripping) and
read-back for delivery and integrity audit (existence, size, bytes, hash).

Test IDs follow VSBB-NNN (Vault-Source Binding Bytes). ``vault_id`` is passed but
ignored by the filesystem binding, which addresses sources by ``storage_root`` /
``source_path``; it is carried for the document-store binding that keys sources
by vault.
"""

import hashlib
import os
import stat
import sys
from pathlib import Path

import pytest

import sage.vault_source_binding as binding_module
from sage.vault_source_binding import (
    _SOURCE_CHUNK_BYTES,
    FilesystemVaultSourceStore,
    OpenedSource,
    VaultRootEscapeError,
    hash_file,
)
from tests.helpers.bounded_reads import refuse_whole_reads

VID = "vault_x"  # ignored by the filesystem binding; present for signature parity.

requires_macos = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="UI-layer invisibility markers are macOS-specific",
)


@pytest.fixture
def storage_root(tmp_path):
    """A per-vault source root with the binding under test."""
    root = tmp_path / "sources"
    root.mkdir()
    return root


@pytest.fixture
def store():
    return FilesystemVaultSourceStore(Path("/unused/vault_root"))


def _external(tmp_path, name, body: bytes) -> Path:
    """Create a file OUTSIDE the storage root (an external ingest source)."""
    ext = tmp_path / "agent_workspace" / name
    ext.parent.mkdir(parents=True, exist_ok=True)
    ext.write_bytes(body)
    return ext


# --------------------------------------------------------------------------- #
# retain_source
# --------------------------------------------------------------------------- #


def test_vsbb_001_retain_external_copies_into_imports(store, storage_root, tmp_path):
    """An external source is copied into ``imports/`` and its byte copy lands
    under the storage root; the returned path is vault-relative.

    Anti-coincidental: assert the copied bytes exist at the returned path, not
    merely that a string came back."""
    ext = _external(tmp_path, "note.md", b"# Note\n")
    rel = store.retain_source(VID, storage_root, ext)

    assert rel == "imports/note.md"
    assert (storage_root / rel).read_bytes() == b"# Note\n"


def test_vsbb_002_retain_internal_returns_relative_without_copy(store, storage_root):
    """A source already under the storage root is retained in place: its
    vault-relative path is returned and no ``imports/`` copy is made."""
    internal = storage_root / "reports" / "x.md"
    internal.parent.mkdir(parents=True)
    internal.write_bytes(b"data")

    rel = store.retain_source(VID, storage_root, internal)

    assert rel == "reports/x.md"
    assert not (storage_root / "imports").exists()


def test_vsbb_025_planned_source_path_reports_the_home_without_retaining(
    store, storage_root, tmp_path
):
    """``planned_source_path`` names where a source would be retained, and
    retains nothing.

    Anti-coincidental-pass: the internal case asserts the source's own
    *subdirectory* path, which an implementation returning ``imports/<name>`` for
    everything would fail -- a name-only assertion would not distinguish the two.
    The external case asserts nothing was written, so an implementation that
    answered the question by performing the retain is caught as well.
    """
    internal = storage_root / "reports" / "x.md"
    internal.parent.mkdir(parents=True)
    internal.write_bytes(b"data")
    assert store.planned_source_path(VID, storage_root, internal) == "reports/x.md"

    external = _external(tmp_path, "x.md", b"data")
    assert store.planned_source_path(VID, storage_root, external) == "imports/x.md"

    assert not (storage_root / "imports").exists(), "planning must not retain anything"


def test_vsbb_026_planned_source_path_matches_what_retain_returns(store, storage_root, tmp_path):
    """For a first, uncontested retain the planned path is the path
    ``retain_source`` actually returns, in both the internal and external cases.

    The two must not drift: a caller that skips a redundant retain acts on the
    planned path, so a planned path the binding would not have chosen would
    silently re-home the document.
    """
    internal = storage_root / "reports" / "y.md"
    internal.parent.mkdir(parents=True)
    internal.write_bytes(b"data")
    assert store.planned_source_path(VID, storage_root, internal) == store.retain_source(
        VID, storage_root, internal
    )

    external = _external(tmp_path, "z.md", b"body")
    assert store.planned_source_path(VID, storage_root, external) == store.retain_source(
        VID, storage_root, external
    )


def test_vsbb_003_retain_collision_identical_content_reuses(store, storage_root, tmp_path):
    """Retaining the same external bytes under the same basename twice reuses the
    first copy (no suffix), because the content hash matches."""
    first = _external(tmp_path, "dup.md", b"same")
    rel1 = store.retain_source(VID, storage_root, first)

    second = _external(tmp_path / "again", "dup.md", b"same")
    rel2 = store.retain_source(VID, storage_root, second)

    assert rel1 == rel2 == "imports/dup.md"
    assert list((storage_root / "imports").glob("dup*.md")) == [storage_root / "imports" / "dup.md"]


def test_vsbb_004_retain_collision_different_content_suffixes(store, storage_root, tmp_path):
    """Two different files sharing a basename: the second is disambiguated with an
    8-char content-hash suffix, and both byte copies are present (BH-055)."""
    a = _external(tmp_path, "doc.md", b"alpha")
    rel_a = store.retain_source(VID, storage_root, a)

    b = _external(tmp_path / "other", "doc.md", b"bravo")
    rel_b = store.retain_source(VID, storage_root, b)

    expected_hash = hashlib.sha256(b"bravo").hexdigest()[:8]
    assert rel_a == "imports/doc.md"
    assert rel_b == f"imports/doc_{expected_hash}.md"
    assert (storage_root / rel_a).read_bytes() == b"alpha"
    assert (storage_root / rel_b).read_bytes() == b"bravo"


def test_vsbb_005_retain_creates_missing_imports_dir(store, storage_root, tmp_path):
    """The ``imports/`` directory is created on demand when absent."""
    assert not (storage_root / "imports").exists()
    ext = _external(tmp_path, "fresh.md", b"hi")

    rel = store.retain_source(VID, storage_root, ext)

    assert (storage_root / "imports").is_dir()
    assert (storage_root / rel).read_bytes() == b"hi"


# --------------------------------------------------------------------------- #
# retain_source: caller-supplied delivered digest
# --------------------------------------------------------------------------- #


def test_vsbb_027_retain_with_supplied_digest_matches_the_computed_result(
    store, storage_root, tmp_path
):
    """Handing ``retain_source`` the digest of the delivered bytes produces exactly
    the placement it would have computed for itself.

    The caller has already hashed the file (an ingest needs the digest before it
    can ask whether these bytes are known), so the digest is threaded down rather
    than taken a second time. Threading it must change nothing observable: same
    disambiguation suffix, same bytes at the same path as VSBB-004.
    """
    a = _external(tmp_path, "doc.md", b"alpha")
    store.retain_source(VID, storage_root, a)

    b = _external(tmp_path / "other", "doc.md", b"bravo")
    rel_b = store.retain_source(
        VID, storage_root, b, delivered_hash=f"sha256:{hashlib.sha256(b'bravo').hexdigest()}"
    )

    assert rel_b == f"imports/doc_{hashlib.sha256(b'bravo').hexdigest()[:8]}.md"
    assert (storage_root / rel_b).read_bytes() == b"bravo"


def test_vsbb_028_retain_with_supplied_digest_still_reuses_identical_content(
    store, storage_root, tmp_path
):
    """A supplied digest does not defeat the identical-content reuse rule: the
    second retain of the same bytes returns the first copy's path and writes
    nothing new."""
    first = _external(tmp_path, "dup.md", b"same")
    digest = f"sha256:{hashlib.sha256(b'same').hexdigest()}"
    rel1 = store.retain_source(VID, storage_root, first, delivered_hash=digest)

    second = _external(tmp_path / "again", "dup.md", b"same")
    rel2 = store.retain_source(VID, storage_root, second, delivered_hash=digest)

    assert rel1 == rel2 == "imports/dup.md"
    assert list((storage_root / "imports").glob("dup*.md")) == [storage_root / "imports" / "dup.md"]


def test_vsbb_029_retain_holds_the_copy_to_the_supplied_digest(store, storage_root, tmp_path):
    """The supplied digest is what the kept bytes must have: a source that no
    longer has it is refused, and nothing is kept under any name."""
    a = _external(tmp_path, "doc.md", b"alpha")
    store.retain_source(VID, storage_root, a)

    b = _external(tmp_path / "other", "doc.md", b"bravo")
    with pytest.raises(binding_module.SourceChangedError):
        store.retain_source(VID, storage_root, b, delivered_hash=f"sha256:{'0' * 64}")

    assert [p.name for p in (storage_root / "imports").iterdir()] == ["doc.md"]


# --------------------------------------------------------------------------- #
# write_source: bytes at a caller-named path
# --------------------------------------------------------------------------- #


def test_vsbb_032_write_source_replaces_bytes_at_the_named_path(store, storage_root, tmp_path):
    """``write_source`` puts the caller's bytes at the path the caller named,
    replacing whatever sat there.

    Anti-coincidental-pass: the sibling-glob assertion is the whole claim. An
    implementation that delegated to ``retain_source`` would also leave the right
    bytes somewhere -- at ``imports/x_<hash8>.md``, disambiguated away from the
    path the caller asked for, with the wrong bytes still at the target. Only
    asserting that no sibling exists distinguishes a write-in-place from a
    collision-handled retain.
    """
    ext = _external(tmp_path, "x.md", b"original")
    rel = store.retain_source(VID, storage_root, ext)
    (storage_root / rel).write_bytes(b"drifted out of band")

    store.write_source(VID, storage_root, rel, _external(tmp_path, "restore_copy.md", b"original"))

    assert (storage_root / rel).read_bytes() == b"original"
    assert list((storage_root / "imports").glob("x*.md")) == [storage_root / "imports" / "x.md"]


def test_vsbb_033_write_source_creates_missing_parents(store, storage_root, tmp_path):
    """A named path whose parent directory does not exist yet is written anyway --
    the restore of a copy whose whole tree went missing must not fail on the
    directory."""
    assert not (storage_root / "imports").exists()

    store.write_source(VID, storage_root, "imports/new.md", _external(tmp_path, "new.md", b"data"))

    assert (storage_root / "imports" / "new.md").read_bytes() == b"data"


def test_vsbb_034_write_source_refuses_to_escape_the_storage_root(store, storage_root, tmp_path):
    """A caller-named path that traverses out of the storage root is refused.

    Anti-coincidental-pass: the assertion is on the *filesystem outside the root*,
    not merely on the exception type. A guard that resolved the path but never
    compared it would raise nothing and write the file; a guard that raised after
    writing would satisfy a ``pytest.raises`` check alone.
    """
    outside = storage_root.parent / "escape.md"
    assert not outside.exists()

    with pytest.raises(VaultRootEscapeError):
        store.write_source(VID, storage_root, "../escape.md", _external(tmp_path, "d.md", b"data"))

    assert not outside.exists()


def test_vsbb_035_write_source_refuses_an_absolute_path(store, storage_root, tmp_path):
    """A caller-named path that is absolute is refused on shape, even when it
    points inside the vault's own tree.

    Anti-coincidental-pass: the path must be *inside* ``storage_root`` for this
    test to mean anything. ``storage_root / "/abs/outside"`` discards the left
    operand, so an absolute path pointing elsewhere is already refused by the
    pre-existing realpath containment check and the test would pass with the
    shape check deleted -- proving nothing about it. An absolute path inside the
    root resolves within it, so containment accepts and only the shape check
    refuses. The trailing assertion is that no file appeared at the target.
    """
    inside_absolute = storage_root / "imports" / "abs.md"
    assert not inside_absolute.exists()

    with pytest.raises(VaultRootEscapeError):
        store.write_source(
            VID, storage_root, str(inside_absolute), _external(tmp_path, "d.md", b"data")
        )

    assert not inside_absolute.exists()


def _varied(length: int) -> bytes:
    """``length`` bytes with no repeating 64 KiB period, so a chunk boundary
    error cannot reassemble into the same content by coincidence."""
    return (bytes(range(256)) * (length // 256 + 1))[:length]


def test_vsbb_068_write_source_returns_the_digest_of_what_it_wrote(store, storage_root, tmp_path):
    """``write_source`` returns the canonical digest of the copy now at the path.

    On this binding the store keeps what it was handed, so the digest is the
    delivered file's -- and the caller can compare it to the delivered digest
    without a second read of the destination.

    Anti-coincidental-pass: the destination held *different* bytes before the
    call, so an implementation returning the digest of what was there fails;
    the returned value is asserted equal to an independent ``hash_file`` of the
    destination as well as to the delivered digest, so a value that merely
    echoed the delivered digest without writing it would fail the first check
    and a ``None`` return fails both.
    """
    ext = _external(tmp_path, "x.md", b"original")
    rel = store.retain_source(VID, storage_root, ext)
    (storage_root / rel).write_bytes(b"drifted out of band")
    delivered = _external(tmp_path, "restore_copy.md", b"original")

    digest = store.write_source(VID, storage_root, rel, delivered)

    assert digest == "sha256:" + hashlib.sha256(b"original").hexdigest()
    assert digest == hash_file(storage_root / rel)


def test_vsbb_069_write_source_streams_the_delivered_file(
    store, storage_root, tmp_path, monkeypatch
):
    """``write_source`` never loads the delivered file whole.

    The file spans several read chunks, and for the duration of the call
    whole-file reads of it are refused -- ``read_bytes`` outright, and any
    read on an open handle that is unsized or larger than one chunk -- so the
    copy can only have been made by bounded-chunk reads.

    Anti-coincidental-pass: an implementation that materializes the file,
    whether by ``read_bytes`` or by an unsized ``read()`` on the handle it
    opened, raises inside the call; the bytes are compared after the traps are
    lifted so the comparison itself cannot be what trips them. The multi-chunk
    size is what makes a chunked copy that mishandled its boundary visible as a
    content mismatch.
    """
    body = _varied(3 * _SOURCE_CHUNK_BYTES + 1)
    delivered = _external(tmp_path, "big.bin", body)

    with monkeypatch.context() as m:
        refuse_whole_reads(m, delivered, _SOURCE_CHUNK_BYTES)
        digest = store.write_source(VID, storage_root, "imports/big.bin", delivered)

    assert (storage_root / "imports" / "big.bin").read_bytes() == body
    assert digest == "sha256:" + hashlib.sha256(body).hexdigest()


def test_vsbb_070_write_source_makes_one_pass_and_never_rereads_the_destination(
    store, storage_root, tmp_path, monkeypatch
):
    """The delivered file is read once, and the destination is only ever
    written -- the digest comes from the bytes as they pass, not from a re-read.

    Anti-coincidental-pass: every ``Path.open`` is recorded with its mode. An
    implementation that hashed the destination after writing (the shape this
    replaces) opens it for reading; one that hashed the source in a separate
    pass from copying it opens the source twice. Both are asserted absent. The
    one open of the source is also bounded, so "one pass" cannot be satisfied
    by a single unsized ``read()`` that holds the file whole.
    """
    delivered = _external(tmp_path, "once.md", b"read me once")
    dest = storage_root / "imports" / "once.md"
    opens: list[tuple[Path, str]] = []

    with monkeypatch.context() as m:
        refuse_whole_reads(m, delivered, _SOURCE_CHUNK_BYTES)
        bounded_open = Path.open

        def _recording_open(self: Path, mode: str = "r", *args, **kwargs):
            opens.append((self, mode))
            return bounded_open(self, mode, *args, **kwargs)

        m.setattr(Path, "open", _recording_open)
        store.write_source(VID, storage_root, "imports/once.md", delivered)

    source_reads = [m for p, m in opens if p.resolve() == delivered.resolve() and m.startswith("r")]
    dest_reads = [m for p, m in opens if p.resolve() == dest.resolve() and m.startswith("r")]
    assert source_reads == ["rb"], f"the delivered file must be read exactly once, saw {opens}"
    assert dest_reads == [], f"the destination must never be re-read, saw {opens}"


def test_vsbb_071_write_source_refuses_the_retained_copy_as_its_own_source(
    store, storage_root, tmp_path
):
    """A delivered path that *is* the retained copy is refused, and the copy is
    left exactly as it was.

    The streaming write opens its destination for writing before it has read
    the source; on a shared inode that truncates the copy to nothing before the
    first chunk is read. Refusing the input is the only safe answer -- there
    are no bytes anywhere else to restore from.

    Anti-coincidental-pass: the bytes *and* the modification time are asserted
    unchanged. An unguarded write empties the file and returns the empty
    digest; a guard that read the source whole first and then wrote it back
    would leave the bytes equal but move the mtime.
    """
    ext = _external(tmp_path, "x.md", b"the retained copy")
    rel = store.retain_source(VID, storage_root, ext)
    copy = storage_root / rel
    mtime_before = copy.stat().st_mtime_ns

    with pytest.raises(VaultRootEscapeError, match="retained copy itself"):
        store.write_source(VID, storage_root, rel, copy)

    assert copy.read_bytes() == b"the retained copy"
    assert copy.stat().st_mtime_ns == mtime_before


def test_vsbb_072_write_source_refuses_a_link_to_the_retained_copy(store, storage_root, tmp_path):
    """A delivered path that is a link to the retained copy -- symbolic or
    hard -- is refused on the same grounds: it names the same inode, however
    it is spelled.

    Anti-coincidental-pass: both links sit *outside* the vault tree, so a guard
    comparing spellings accepts either and the write truncates the copy
    through the link. The hard link is the case that separates an inode
    comparison from a resolved-path one: resolving a hard link yields its own
    path, not the copy's, so a ``resolve()``-equality guard passes the symlink
    case and still truncates the copy through the hard link. The bytes are
    asserted intact after each.
    """
    ext = _external(tmp_path, "x.md", b"the retained copy")
    rel = store.retain_source(VID, storage_root, ext)
    copy = storage_root / rel
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    soft = elsewhere / "soft.md"
    soft.symlink_to(copy)
    hard = elsewhere / "hard.md"
    os.link(copy, hard)
    assert soft.resolve() == copy.resolve()
    assert hard.resolve() != copy.resolve() and hard.stat().st_ino == copy.stat().st_ino

    for alias in (soft, hard):
        with pytest.raises(VaultRootEscapeError, match="retained copy itself"):
            store.write_source(VID, storage_root, rel, alias)
        assert copy.read_bytes() == b"the retained copy"


def test_vsbb_037_retain_source_refuses_a_dangling_symlinked_destination(
    store, storage_root, tmp_path
):
    """Retention refuses to copy through a symlink sitting at the path it chose.

    Anti-coincidental-pass: two properties of the fixture do the work. The link
    is *dangling*, so it reports absent and the collision branch is skipped
    entirely — retention falls through to the write, which is the only path on
    which ``copy2`` would follow it. And its target is *inside* the storage root,
    so the containment resolve accepts and only ``_assert_not_symlinked``
    refuses; an outside target would be caught by containment and leave the
    symlink check unexercised, which is what this test's first version did. The
    assertion is that no file appeared at the link's target, not that an
    exception was raised — a guard that raised after copying would pass a
    raises-only check.

    The no-collision sibling of VSBB-038, which reaches the same guard through
    the disambiguating branch.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    redirected = imports / "someone_elses_copy.md"
    (imports / "note.md").symlink_to(redirected)
    assert not redirected.exists(), "the link must dangle for this to be the uncollided path"

    ext = _external(tmp_path, "note.md", b"ATTACKER BYTES")

    with pytest.raises(VaultRootEscapeError):
        store.retain_source(VID, storage_root, ext)

    assert not redirected.exists(), "the write must not be redirected through the link"


def test_vsbb_038_retain_source_refuses_a_link_at_the_disambiguated_path(
    store, storage_root, tmp_path
):
    """Retention guards the path it actually writes, not merely the one it planned.

    Anti-coincidental-pass: the fixture forces an *ordinary collision* first, so
    retention takes the branch that re-derives its destination. VSBB-037's
    fixture has no collision, so the planned path is the written path there and
    it cannot see this branch at all -- which is exactly how a guard placed on
    the planned path alone passed that test while leaving this write open.

    The disambiguated name is derivable: the token is a deterministic function
    of the delivered bytes, so the link's location is not a guess.

    The link points at a path *inside* the storage root, and that is deliberate:
    an outside target is refused by the containment resolve (VSBB-039's guard),
    so the symlink check would never be the discriminator and this test would
    pass with it deleted. An in-root target resolves within the root, so
    containment accepts and only the symlink check refuses. The assertion is
    that the bytes did not appear at the link's target — a redirected write, not
    an escaped one, which is the narrower hazard the check alone covers.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    (imports / "note.md").write_bytes(b"AN ORDINARY COLLISION")

    delivered = b"DELIVERED BYTES"
    token = hashlib.sha256(delivered).hexdigest()[:8]
    redirected = imports / "someone_elses_copy.md"
    (imports / f"note_{token}.md").symlink_to(redirected)
    assert not redirected.exists()

    ext = _external(tmp_path, "note.md", delivered)

    with pytest.raises(VaultRootEscapeError):
        store.retain_source(VID, storage_root, ext)

    assert not redirected.exists(), "the write must not be redirected through the link"


def test_vsbb_039_retain_source_refuses_a_symlinked_ancestor(store, storage_root, tmp_path):
    """A symlinked ``imports/`` lands the copy outside the tree; containment on
    the final destination catches it.

    Anti-coincidental-pass: the leaf here is an ordinary name, so a symlink check
    that inspects only the destination itself passes and the copy still escapes.
    Only resolving the whole path discriminates. Asserted on the escaped
    location, which is where the bytes would otherwise appear while the returned
    vault-relative path claims they are inside the vault.
    """
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (storage_root / "imports").symlink_to(elsewhere)
    ext = _external(tmp_path, "n.md", b"data")

    with pytest.raises(VaultRootEscapeError):
        store.retain_source(VID, storage_root, ext)

    assert not (elsewhere / "n.md").exists()


def test_vsbb_040_retain_source_still_disambiguates_around_an_in_tree_link(
    store, storage_root, tmp_path
):
    """A link at the *planned* path whose target is a real in-tree file still
    collision-handles, exactly as before the guards landed.

    The guards must not narrow this. Retention never writes through the link on
    this branch -- it disambiguates to a fresh name -- so refusing here would
    reject a safe, long-standing path for no gain. This is the regression test
    for that over-refusal: it fails against a guard placed on the planned path
    rather than on the written one.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    real = imports / "real.md"
    real.write_bytes(b"ALPHA")
    (imports / "doc.md").symlink_to(real)

    ext = _external(tmp_path, "doc.md", b"BRAVO")
    rel = store.retain_source(VID, storage_root, ext)

    expected = hashlib.sha256(b"BRAVO").hexdigest()[:8]
    assert rel == f"imports/doc_{expected}.md"
    assert (storage_root / rel).read_bytes() == b"BRAVO"
    assert real.read_bytes() == b"ALPHA", "the link's target must be untouched"


def test_vsbb_043_retain_source_refuses_to_reuse_a_symlinked_path(store, storage_root, tmp_path):
    """Retention will not hand back a symlink as a document's retained path.

    The reuse exit, and the one no other fixture enters. The link is *live* and
    its target already holds the bytes being ingested, so the collision
    comparison matches and retention reuses the path rather than writing.

    Anti-coincidental-pass: two properties of the fixture do the work. The
    target must hold the *identical* bytes, or the disambiguating branch runs
    instead and VSBB-040's behaviour is what gets exercised. And the target sits
    *inside* the storage root, so the containment resolve accepts and only
    ``_assert_not_symlinked`` refuses; an outside target would be caught by
    containment and leave the symlink check unexercised — which is what this
    test's first version did, exactly as VSBB-037's did before it.

    The in-tree case is also the consequential one. The defect excluded is a
    returned ``imports/note.md`` that is a symlink onto a *second document's*
    retained copy: every read of this record would land on that document's
    bytes, and a later repair would write over them at a path this record
    claims as its own. Nothing is written on this exit, so the assertions are
    that no path came back, that the link survives, and that the copy it points
    at is untouched.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    body = b"THE BYTES BEING INGESTED"
    someone_elses_copy = imports / "someone_elses_copy.md"
    someone_elses_copy.write_bytes(body)
    (imports / "note.md").symlink_to(someone_elses_copy)

    ext = _external(tmp_path, "note.md", body)

    with pytest.raises(VaultRootEscapeError):
        store.retain_source(VID, storage_root, ext)

    assert (imports / "note.md").is_symlink(), "a refusal must not disturb the tree"
    assert someone_elses_copy.read_bytes() == body


def test_vsbb_036_write_source_refuses_a_symlinked_destination(store, storage_root, tmp_path):
    """A symlink at the named path is refused rather than followed.

    Anti-coincidental-pass: containment alone does not catch this, and asserting
    only that an exception was raised would not show why. The link's target sits
    *inside* the source root, so it passes the realpath containment check that
    VSBB-034 exercises; the write would land on the target while the named path
    stayed drifted, silently overwriting a second document's retained copy. The
    victim's bytes are the assertion. The operation's precondition is that
    something other than SAGE wrote to the store, so a planted link is in scope.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    victim = imports / "victim.md"
    victim.write_bytes(b"VICTIM ORIGINAL")
    link = imports / "link.md"
    link.symlink_to(victim)

    with pytest.raises(VaultRootEscapeError):
        store.write_source(
            VID, storage_root, "imports/link.md", _external(tmp_path, "a.md", b"ATTACKER BYTES")
        )

    assert victim.read_bytes() == b"VICTIM ORIGINAL", "the link's target must be untouched"
    assert link.is_symlink()


def test_vsbb_052_retain_source_refuses_a_directory_at_the_planned_path(
    store, storage_root, tmp_path
):
    """A directory sitting where retention planned to write is refused in the
    binding's own vocabulary, and the refusal names the vault-relative path.

    The planned path is hashed to decide between reuse and disambiguation
    before any guard runs, so a directory there escaped as a bare
    ``IsADirectoryError`` from the hash.

    Anti-coincidental-pass: the exception class discriminates against the bare
    error, and the "no disambiguated file" assertion excludes a rival that
    catches it and falls through to the collision branch's fresh name. The
    message half asserts the vault-relative spelling *and* the absence of the
    storage root, since the absolute form ends in the same suffix and the
    positive assertion alone would pass against it.
    """
    imports = storage_root / "imports"
    squatter = imports / "note.md"
    squatter.mkdir(parents=True)
    delivered = b"DELIVERED BYTES"
    ext = _external(tmp_path, "note.md", delivered)

    with pytest.raises(VaultRootEscapeError) as excinfo:
        store.retain_source(VID, storage_root, ext)

    message = str(excinfo.value)
    assert "imports/note.md" in message
    assert str(storage_root) not in message
    assert squatter.is_dir()
    assert list(squatter.iterdir()) == [], "nothing may be copied into the directory"
    token = hashlib.sha256(delivered).hexdigest()[:8]
    assert not (imports / f"note_{token}.md").exists(), "no fall-through to disambiguation"


def test_vsbb_053_retain_source_refuses_a_dangling_imports_link(store, storage_root, tmp_path):
    """A dangling symlink where ``imports/`` should be is refused rather than
    escaping as the bare ``FileExistsError`` its ``mkdir`` raises.

    Anti-coincidental-pass: the link must *dangle*. A live link to a directory
    passes ``mkdir(exist_ok=True)`` and is refused later by containment
    (VSBB-039), so it would leave this branch unexercised. The link target's
    continued absence excludes an implementation that created the directory
    through the link and wrote under it.
    """
    gone = tmp_path / "gone"
    (storage_root / "imports").symlink_to(gone)
    assert not gone.exists(), "the link must dangle for the mkdir to be the failing step"
    ext = _external(tmp_path, "n.md", b"data")

    with pytest.raises(VaultRootEscapeError):
        store.retain_source(VID, storage_root, ext)

    assert not gone.exists(), "nothing may be created through the dangling link"
    assert (storage_root / "imports").is_symlink(), "a refusal must not disturb the tree"


def test_vsbb_054_retain_source_refuses_a_directory_at_the_disambiguated_path(
    store, storage_root, tmp_path
):
    """A directory at the name the collision branch re-derives is refused, not
    copied into.

    Anti-coincidental-pass: the collision at the planned path must be real
    (different bytes), or the planned-path check fires first and the settled
    destination is never examined -- the same trap VSBB-038 sets for the
    symlink guard. ``shutil.copy2`` to a directory raises nothing: it copies
    *into* it under the source's basename, and retention would then return the
    directory as the record's ``source_path``. The assertion is therefore that
    the directory is still empty, not merely that an exception was raised.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    (imports / "note.md").write_bytes(b"AN ORDINARY COLLISION")
    delivered = b"DELIVERED BYTES"
    token = hashlib.sha256(delivered).hexdigest()[:8]
    squatter = imports / f"note_{token}.md"
    squatter.mkdir()
    ext = _external(tmp_path, "note.md", delivered)

    with pytest.raises(VaultRootEscapeError):
        store.retain_source(VID, storage_root, ext)

    assert list(squatter.iterdir()) == [], "the copy must not land inside the directory"
    assert (imports / "note.md").read_bytes() == b"AN ORDINARY COLLISION"


def test_vsbb_055_write_source_refuses_a_directory_at_the_named_path(store, storage_root, tmp_path):
    """A directory at the path a repair names is refused in the binding's own
    vocabulary rather than escaping as the bare ``IsADirectoryError`` of the
    write, and the refusal names the vault-relative path.

    The operation's precondition is that something other than SAGE wrote to the
    store, so a directory planted at a record's path is in scope.

    Anti-coincidental-pass: the directory sits *inside* the root and is no
    symlink, so containment and the symlink guard both accept and only the
    directory check refuses. The message's negative half is the discriminator
    against the absolute spelling, which ends in the same path.
    """
    squatter = storage_root / "imports" / "doc.md"
    squatter.mkdir(parents=True)

    with pytest.raises(VaultRootEscapeError) as excinfo:
        store.write_source(VID, storage_root, "imports/doc.md", _external(tmp_path, "x.md", b"x"))

    message = str(excinfo.value)
    assert "imports/doc.md" in message
    assert str(storage_root) not in message
    assert list(squatter.iterdir()) == [], "nothing may be written into the directory"


def test_vsbb_056_write_source_refuses_a_file_where_a_parent_directory_belongs(
    store, storage_root, tmp_path
):
    """A regular file sitting where the named path's parent directory belongs is
    refused rather than escaping as the bare ``FileExistsError`` of the parent
    ``mkdir``.

    Anti-coincidental-pass: a *dangling link* at the parent would not reach the
    ``mkdir`` -- the containment resolve follows it and either refuses an
    outside target or resolves an inside one to a plain path -- so only a
    regular file exercises this branch. The file's bytes are asserted intact,
    excluding an implementation that replaced it with the directory it wanted.
    """
    squatter = storage_root / "imports"
    squatter.write_bytes(b"NOT A DIRECTORY")

    with pytest.raises(VaultRootEscapeError):
        store.write_source(VID, storage_root, "imports/doc.md", _external(tmp_path, "x.md", b"x"))

    assert squatter.read_bytes() == b"NOT A DIRECTORY"


# --------------------------------------------------------------------------- #
# read-back: exists / size / read / hash
# --------------------------------------------------------------------------- #


def test_vsbb_006_read_source_round_trips_bytes(store, storage_root, tmp_path):
    """``read_source`` returns the exact retained bytes."""
    ext = _external(tmp_path, "payload.md", b"\x00\x01binary-ish\xff")
    rel = store.retain_source(VID, storage_root, ext)

    assert store.read_source(VID, storage_root, rel) == b"\x00\x01binary-ish\xff"


def test_vsbb_007_source_exists_true_and_false(store, storage_root, tmp_path):
    """``source_exists`` is True for a retained path and False for a missing one."""
    ext = _external(tmp_path, "here.md", b"present")
    rel = store.retain_source(VID, storage_root, ext)

    assert store.source_exists(VID, storage_root, rel) is True
    assert store.source_exists(VID, storage_root, "imports/absent.md") is False


def test_vsbb_057_source_is_symlink_discriminates_a_link_from_a_regular_file(
    store, storage_root, tmp_path
):
    """``source_is_symlink`` reports the path's own nature, not its target's.

    The read side's blind spot: something other than SAGE replaces a retained
    copy with a link to a file holding the expected bytes. Every read follows
    the link, so the record names a path the write side will refuse and nothing
    surfaces it.

    Anti-coincidental-pass: the link's target exists and holds valid bytes, so
    an implementation built on ``exists()`` -- which is what ``source_exists``
    is -- answers True for both inputs and discriminates nothing. Only an
    ``lstat`` separates them. Both directions are asserted, so a constant answer
    fails whichever value it is.
    """
    ext = _external(tmp_path, "plain.md", b"ordinary")
    plain_rel = store.retain_source(VID, storage_root, ext)

    target = storage_root / "imports" / "target.md"
    target.write_bytes(b"the expected bytes")
    (storage_root / "imports" / "linked.md").symlink_to(target)

    assert store.source_is_symlink(VID, storage_root, "imports/linked.md") is True
    assert store.source_is_symlink(VID, storage_root, plain_rel) is False
    assert store.source_exists(VID, storage_root, "imports/linked.md") is True, (
        "the link must resolve, or the existence check alone would catch it"
    )


def test_vsbb_058_source_is_symlink_is_true_for_a_dangling_link(store, storage_root):
    """A link whose target is absent is still a link at the recorded path.

    It matters because the audit must report such a path as linked rather than
    merely missing: the repair primitive refuses to write through a link, so
    reporting it missing would send an operator to a repair that then refuses.

    Anti-coincidental-pass: ``source_exists`` is False here, so an
    implementation that folds presence into its answer (``exists and
    is_symlink``) returns False and fails. The existence assertion below is what
    makes that rival visible rather than merely excluded.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    (imports / "dangling.md").symlink_to(imports / "never_written.md")

    assert store.source_is_symlink(VID, storage_root, "imports/dangling.md") is True
    assert store.source_exists(VID, storage_root, "imports/dangling.md") is False


def test_vsbb_059_paths_the_binding_itself_produced_are_never_symlinked(
    store, storage_root, tmp_path
):
    """Neither of the binding's own write paths leaves a link behind.

    The unchanged-behaviour half of the contract: the new observation must not
    begin reporting ordinary retained files as linked. Both write paths are
    covered because both are guarded by the same refusal, and a regression in
    either would be invisible to a test exercising only one.

    Anti-coincidental-pass: asserted against paths the binding chose, so an
    implementation returning a constant True fails here while VSBB-057 fails a
    constant False. An absent path is asserted too -- ``is_symlink`` on nothing
    is False, not an error.
    """
    ext = _external(tmp_path, "retained.md", b"copied in")
    retained_rel = store.retain_source(VID, storage_root, ext)
    store.write_source(
        VID, storage_root, "imports/written.md", _external(tmp_path, "w.md", b"put here")
    )

    assert store.source_is_symlink(VID, storage_root, retained_rel) is False
    assert store.source_is_symlink(VID, storage_root, "imports/written.md") is False
    assert store.source_is_symlink(VID, storage_root, "imports/absent.md") is False


def test_vsbb_061_a_regular_file_under_a_symlinked_ancestor_is_not_symlinked(
    store, storage_root, tmp_path
):
    """The question is about the recorded path's own final component, not about
    whether reaching it crosses a link.

    That narrow contract is the whole of what ``source_is_symlink`` claims. A
    retained copy under a linked ``imports/`` is a regular file, and this method
    says so; whether the *path* is one the store will write at is a separate
    question, asked by the write side's containment check rather than here.
    The two do not always agree: an ancestor whose target is inside the source
    root is accepted by the write side, while one resolving outside it is
    refused -- so a document under an out-of-root ancestor audits healthy and
    its repair is still refused. That residue is containment's, not this
    method's, and this test does not pin it either way.

    Anti-coincidental-pass: this is the case that separates an ``lstat`` of the
    final component from the rival that asks whether the path resolves to
    somewhere other than itself. Both answer the plain-file and dangling-link
    cases identically, so VSBB-057 through 059 pass against either; only a link
    in an *ancestor* -- where the leaf is a genuine file but the resolution
    moves -- tells them apart. The ancestor is asserted to be a link and the
    leaf asserted to be a real file, so a fixture that failed to build the
    condition cannot pass by accident.
    """
    real_imports = tmp_path / "elsewhere" / "imports"
    real_imports.mkdir(parents=True)
    (real_imports / "doc.md").write_bytes(b"an ordinary retained copy")
    (storage_root / "imports").symlink_to(real_imports)

    assert (storage_root / "imports").is_symlink(), "the ancestor must really be a link"
    assert (storage_root / "imports" / "doc.md").is_file(), "the leaf must really be a file"

    assert store.source_is_symlink(VID, storage_root, "imports/doc.md") is False


# --------------------------------------------------------------------------- #
# source_is_out_of_root
# --------------------------------------------------------------------------- #


def test_vsbb_062_out_of_root_is_true_under_an_ancestor_leaving_the_root(
    store, storage_root, tmp_path
):
    """A regular file reached through an ancestor pointing outside the root is
    out of root.

    The state the write side refuses and every other read reports as fine. Both
    of the other questions about this path are asserted alongside the answer, so
    the test records the whole discrepancy rather than only half of it: the leaf
    is not a link and the copy is present, yet the store will not write here.

    Anti-coincidental-pass: an implementation that lstats the leaf -- which is
    what ``source_is_symlink`` does -- answers False here, so the two questions
    are told apart by this fixture and by no other in this file.
    """
    real_imports = tmp_path / "elsewhere" / "imports"
    real_imports.mkdir(parents=True)
    (real_imports / "doc.md").write_bytes(b"an ordinary retained copy")
    (storage_root / "imports").symlink_to(real_imports)

    assert store.source_is_symlink(VID, storage_root, "imports/doc.md") is False
    assert store.source_exists(VID, storage_root, "imports/doc.md") is True

    assert store.source_is_out_of_root(VID, storage_root, "imports/doc.md") is True


def test_vsbb_063_out_of_root_is_false_under_an_ancestor_staying_inside_the_root(
    store, storage_root
):
    """An ancestor link resolving back *inside* the root is not out of root.

    Containment, not linkedness, is the question: the write side accepts this
    path today and must go on accepting it.

    Anti-coincidental-pass: this is the case that separates asking where the
    path resolves from asking whether reaching it crosses a link. VSBB-062
    passes against either rival; only an in-root ancestor link tells them apart,
    and an implementation that refused any linked ancestor would reject a safe
    long-standing arrangement. The ancestor is asserted to be a link and the leaf
    a real file, so a fixture that failed to build the condition cannot pass by
    accident.
    """
    imports = storage_root / "imports"
    imports.mkdir()
    (imports / "doc.md").write_bytes(b"an ordinary retained copy")
    (storage_root / "alias").symlink_to(imports)

    assert (storage_root / "alias").is_symlink(), "the ancestor must really be a link"
    assert (storage_root / "alias" / "doc.md").is_file(), "the leaf must really be a file"

    assert store.source_is_out_of_root(VID, storage_root, "alias/doc.md") is False


def test_vsbb_064_paths_the_binding_itself_produced_are_never_out_of_root(
    store, storage_root, tmp_path
):
    """Neither write path leaves a path the containment question then refuses.

    The unchanged-behaviour half: the new observation must not begin reporting
    ordinary retained files as unwritable. An absent in-root path is asserted
    too -- containment resolves a path that does not exist, so a missing copy
    stays a missing copy rather than being re-filed as out of root.

    Anti-coincidental-pass: asserted against paths the binding chose, so an
    implementation returning a constant True fails here while VSBB-062 fails a
    constant False.
    """
    ext = _external(tmp_path, "retained.md", b"copied in")
    retained_rel = store.retain_source(VID, storage_root, ext)
    store.write_source(
        VID, storage_root, "imports/written.md", _external(tmp_path, "w.md", b"put here")
    )

    assert store.source_is_out_of_root(VID, storage_root, retained_rel) is False
    assert store.source_is_out_of_root(VID, storage_root, "imports/written.md") is False
    assert store.source_is_out_of_root(VID, storage_root, "imports/absent.md") is False


def test_vsbb_065_out_of_root_is_true_for_a_path_refused_on_shape(store, storage_root):
    """An absolute path and one walking out of the tree are both out of root.

    These are the two shapes ``write_source`` refuses before it resolves
    anything, so the question has to carry them too or it would answer False
    about a path the store declines.

    Anti-coincidental-pass: the ``..`` case is the one that forces the shape
    check. It is written to land back *inside* the root after resolution, so an
    implementation that only resolves and compares answers False; only the shape
    check refuses it. The absolute path is kept alongside because joining it
    discards the root entirely, and an implementation that skipped the join
    would answer about the wrong path.
    """
    assert store.source_is_out_of_root(VID, storage_root, "/etc/passwd") is True
    assert store.source_is_out_of_root(VID, storage_root, "imports/../imports/doc.md") is True


def test_vsbb_066_out_of_root_agrees_with_what_write_source_refuses(store, storage_root, tmp_path):
    """The containment answer and the write guards' verdict match on every path.

    The property that makes one observation worth having: a caller reading this
    question learns what the write side will do, rather than holding a second
    predicate that has to be kept in step by hand.

    What this test is, and is not: against the implementation as written it
    cannot fail, because the containment question is answered by running the
    guards ``write_source`` itself runs -- it compares an implementation with
    itself. That is deliberate and is the whole of its value: it is a ratchet
    against a *future* rewrite that restates the rule instead of running it,
    which is the form the disagreement this fact exists to close would take if
    it returned. Read it as a regression guard on the derivation, not as
    evidence that two independently-derived answers were checked and agreed.

    Anti-coincidental-pass: the paths span all four verdicts -- accepted plain,
    accepted through an in-root ancestor link, refused on resolution, refused on
    shape -- so a pair of independently-written predicates that happened to agree
    on one case is caught by the others. The symlinked *leaf* is excluded by
    construction: ``write_source`` refuses it through a different guard, and this
    question deliberately does not answer it.
    """
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (storage_root / "escapes").symlink_to(outside)
    inside = storage_root / "imports"
    inside.mkdir()
    (storage_root / "alias").symlink_to(inside)

    probe = _external(tmp_path, "probe.md", b"probe")
    for rel in (
        "imports/plain.md",
        "alias/through_an_in_root_link.md",
        "escapes/through_an_out_of_root_link.md",
        "/etc/passwd",
        "imports/../imports/walked.md",
    ):
        refused = False
        try:
            store.write_source(VID, storage_root, rel, probe)
        except VaultRootEscapeError:
            refused = True
        assert store.source_is_out_of_root(VID, storage_root, rel) is refused, (
            f"the containment answer and the write refusal disagree about {rel!r}"
        )


def test_vsbb_008_open_source_states_the_size_it_yields(store, storage_root, tmp_path):
    """The size an opened source states is that of its bytes, which arrive bounded."""
    body = os.urandom(150_000)
    rel = store.retain_source(VID, storage_root, _external(tmp_path, "sized.bin", body))

    with store.open_source(VID, storage_root, rel) as source:
        chunks = list(source)

    assert source.size == len(body)
    assert b"".join(chunks) == body
    assert all(len(chunk) <= _SOURCE_CHUNK_BYTES for chunk in chunks)
    with pytest.raises(FileNotFoundError):
        store.open_source(VID, storage_root, "imports/absent.bin")


def test_an_opened_source_is_released_once_and_unread():
    """Closing releases what is held though nothing was read, and only the first time."""
    released = []
    source = OpenedSource(1, iter([b"x"]), lambda: released.append(True))
    source.close()
    source.close()
    assert released == [True]


def test_vsbb_009_hash_source_canonical_sha256(store, storage_root, tmp_path):
    """``hash_source`` returns ``sha256:<hex>`` over the retained bytes, matching a
    direct digest (streamed, so a large file is never loaded whole)."""
    body = b"x" * (65536 * 2 + 7)  # spans multiple read chunks
    ext = _external(tmp_path, "big.md", body)
    rel = store.retain_source(VID, storage_root, ext)

    assert store.hash_source(VID, storage_root, rel) == f"sha256:{hashlib.sha256(body).hexdigest()}"


def test_vsbb_011_iter_source_streams_in_bounded_chunks(store, storage_root, tmp_path):
    """``iter_source`` yields the retained bytes in chunks no larger than the
    delivery chunk size, so a large source is never materialized whole.

    Anti-coincidental: a 150 000-byte body must arrive in at least three chunks
    -- an implementation that reads the file whole (``read_bytes`` or a
    ``read_source`` delegation) yields a single oversized chunk and fails both
    the count and the per-chunk bound."""
    body = os.urandom(150_000)  # crosses the 65536 chunk boundary twice
    ext = _external(tmp_path, "big.bin", body)
    rel = store.retain_source(VID, storage_root, ext)

    chunks = list(store.iter_source(VID, storage_root, rel))

    assert b"".join(chunks) == body
    assert len(chunks) >= 3
    assert all(len(chunk) <= _SOURCE_CHUNK_BYTES for chunk in chunks)


def test_vsbb_012_iter_source_missing_file_raises(store, storage_root):
    """Consuming ``iter_source`` for an absent path raises ``FileNotFoundError``,
    matching ``read_source``'s behavior for the same miss.

    Anti-coincidental: a generator that silently yields nothing for a missing
    file would pass a join-only check; the raises-check catches fail-open."""
    with pytest.raises(FileNotFoundError):
        list(store.iter_source(VID, storage_root, "imports/absent.bin"))


# --------------------------------------------------------------------------- #
# CAS-ADR-016 UI-invisibility stripping on retain (macOS)
# --------------------------------------------------------------------------- #


@requires_macos
def test_vsbb_010_retain_strips_ui_invisibility(store, storage_root, tmp_path):
    """Retaining an external source carrying the BSD UF_HIDDEN chflag clears it on
    the vault copy while leaving the source untouched (CAS-ADR-016)."""
    ext = _external(tmp_path, "hidden.md", b"# Hidden\n")
    os.chflags(str(ext), stat.UF_HIDDEN)
    assert os.lstat(str(ext)).st_flags & stat.UF_HIDDEN != 0

    rel = store.retain_source(VID, storage_root, ext)

    # Source unchanged; vault copy sanitized.
    assert os.lstat(str(ext)).st_flags & stat.UF_HIDDEN != 0
    assert os.lstat(str(storage_root / rel)).st_flags & stat.UF_HIDDEN == 0
