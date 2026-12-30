"""Tests for the cloud document-store vault-source binding (CAS-ADR-043).

Two layers are exercised:

* The binding (:class:`DocumentStoreVaultSourceStore`) against an in-memory fake
  Graph client, exercising retained files, their metadata, and vault-tree deletion.
* The raw Graph client (:class:`SharePointGraphClient`) against an
  ``httpx.MockTransport``, proving it issues site/drive-scoped, authenticated
  requests, fails closed on Graph errors, tolerates a missing item on delete, and
  retries once on a throttling response.

No live tenant is touched: every Graph call is mocked, so the suite runs offline
and unconditionally. Test IDs follow VSB-DS-NNN (Vault-Source Binding, Document
Store).
"""

import hashlib
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import httpx
import pytest

import sage.vault_source_document_store as graph_module
from sage.config import StackDocumentStoreConfig
from sage.vault_source_binding import (
    DocumentStoreVaultSourceStore,
    VaultRootEscapeError,
)
from sage.vault_source_document_store import (
    SharePointGraphClient,
    SourceStoreRefusalError,
    build_sharepoint_graph_client,
)
from tests.helpers.bounded_reads import refuse_whole_reads
from tests.helpers.fake_graph_client import (
    STREAM_CHUNK_BYTES,
)
from tests.helpers.fake_graph_client import (
    FakeGraphClient as _FakeGraphClient,
)

_SITE = "contoso.sharepoint.com,site-guid,web-guid"
_DRIVE = "b!drive-id"


# --------------------------------------------------------------------------
# Binding tests, against an in-memory fake Graph client
# (shared with the MCP profile-invariance suite; see tests/helpers)
# --------------------------------------------------------------------------


def _binding(fake: _FakeGraphClient) -> DocumentStoreVaultSourceStore:
    return DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=fake)


def _delivered(tmp_path: Path, name: str, body: bytes) -> Path:
    """A caller-side file holding the bytes to write, outside any vault tree."""
    p = tmp_path / "delivered" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(body)
    return p


def _minimal_office_package(path: Path) -> Path:
    """The smallest ZIP the fake's at-rest stamping will reopen and re-stamp."""
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("word/document.xml", "<w:document/>")
    return path


# --------------------------------------------------------------------------
# Binding source-byte tests, against the in-memory fake Graph client
# --------------------------------------------------------------------------


def test_vsb_ds_030_retain_external_uploads_and_returns_vault_relative(tmp_path):
    """``retain_source`` uploads an external file's bytes to ``imports/<name>``
    and returns that vault-relative path.

    Anti-coincidental-pass: assert exactly one upload occurred *and* the stored
    bytes match — a stub returning the path without uploading, or uploading
    elsewhere, would fail.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)
    external = tmp_path / "report.md"
    external.write_bytes(b"# Report\n\nbody")

    rel = store.retain_source("v", tmp_path, external)

    assert rel == "imports/report.md"
    assert fake.source_uploads == 1
    assert fake.sources["imports/report.md"] == b"# Report\n\nbody"


def test_vsb_ds_048_planned_source_path_always_re_homes_under_imports(tmp_path):
    """This binding homes every source at ``imports/<name>``, whether or not the
    caller's path happens to sit under the (unused) storage root.

    Anti-coincidental-pass: the second case passes a path *inside* ``tmp_path``,
    which is exactly the shape the filesystem binding treats as already-internal
    and returns unchanged. Asserting it still re-homes here is what proves the
    binding answers for itself rather than inheriting the other binding's rule.
    Nothing is uploaded, so planning is confirmed side-effect-free.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)

    external = tmp_path / "elsewhere" / "report.md"
    assert store.planned_source_path("v", tmp_path, external) == "imports/report.md"

    inside_root = tmp_path / "reports" / "report.md"
    assert store.planned_source_path("v", tmp_path, inside_root) == "imports/report.md"

    assert fake.source_uploads == 0
    assert fake.sources == {}


def test_vsb_ds_049_retain_lands_at_the_planned_path(tmp_path):
    """An uncontested retain puts the bytes where ``planned_source_path`` said it
    would, so a caller that skips a redundant retain names the path the binding
    would actually have written to.

    Asserts the bytes landed at the planned key, not merely that the two calls
    return equal strings: ``retain_source`` computes its target *through*
    ``planned_source_path``, so a returned-value comparison alone is nearly
    tautological and would survive a binding that returned one path while
    uploading to another.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)
    external = tmp_path / "report.md"
    external.write_bytes(b"# Report\n\nbody")

    planned = store.planned_source_path("v", tmp_path, external)
    rel = store.retain_source("v", tmp_path, external)

    assert rel == planned
    assert fake.sources[planned] == b"# Report\n\nbody"


def test_vsb_ds_031_retain_collision_identical_content_reuses(tmp_path):
    """A name collision whose content is identical reuses the existing path and
    does not re-upload.

    Boundary: dedup. Anti-coincidental-pass: assert the upload counter stays at
    zero — a binding that always re-uploaded would still return the right path
    but bump the counter.

    The read counter carries a second, independent claim: the collision decision
    is taken from a streamed digest of the stored copy, never by pulling that
    copy down to hash it locally. ``source_reads == 0`` is the discriminator (an
    implementation that downloads the copy makes it 1), and ``source_hashes ==
    1`` is its positive control — without that, "no reads" would also be
    satisfied by a binding that consulted the stored copy not at all.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/x.md"] = b"same-bytes"
    store = _binding(fake)
    external = tmp_path / "x.md"
    external.write_bytes(b"same-bytes")

    rel = store.retain_source("v", tmp_path, external)

    assert rel == "imports/x.md"
    assert fake.source_uploads == 0  # reused, no upload
    assert fake.source_reads == 0  # the stored copy was never materialized
    assert fake.source_hashes == 1  # ...but it was consulted, by streamed digest


def test_vsb_ds_032_retain_collision_different_content_suffixes(tmp_path):
    """A name collision whose content differs uploads under a content-hash
    suffix and leaves the original untouched.

    Boundary: disambiguation. Anti-coincidental-pass: assert the returned path
    carries the 8-char hash suffix, the new bytes land there, and the original
    path's bytes are unchanged. As in VSB-DS-031, the read/hash counters pin
    *how* the differing content was detected: by streamed digest, not by pulling
    the stored copy down.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/x.md"] = b"original"
    store = _binding(fake)
    external = tmp_path / "x.md"
    external.write_bytes(b"different")

    rel = store.retain_source("v", tmp_path, external)

    expected_suffix = hashlib.sha256(b"different").hexdigest()[:8]
    assert rel == f"imports/x_{expected_suffix}.md"
    assert fake.sources[rel] == b"different"
    assert fake.sources["imports/x.md"] == b"original"  # original untouched
    assert fake.source_reads == 0
    assert fake.source_hashes == 1


def test_vsb_ds_067_retain_consumes_the_supplied_digest_rather_than_recomputing(tmp_path):
    """``retain_source`` uses the digest its caller already computed for the
    delivered bytes instead of taking a second one.

    Anti-coincidental-pass: the supplied digest is deliberately wrong, so the
    disambiguation suffix can only carry it if the parameter was actually read —
    a binding that accepted the argument and silently recomputed would produce
    the suffix of the real digest and fail. The default-to-computing path stays
    covered by VSB-DS-030/031/032, none of which pass a digest. The format is one
    the store may rewrite: a verbatim one is held to the supplied digest instead.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/x.csv"] = b"original"
    store = _binding(fake)
    external = tmp_path / "x.csv"
    external.write_bytes(b"different")

    rel = store.retain_source("v", tmp_path, external, delivered_hash=f"sha256:{'0' * 64}")

    assert rel == "imports/x_00000000.csv"
    assert rel != f"imports/x_{hashlib.sha256(b'different').hexdigest()[:8]}.csv"
    assert fake.sources[rel] == b"different"


def test_vsb_ds_070_write_source_replaces_bytes_at_the_named_path(tmp_path):
    """``write_source`` uploads the caller's bytes to the path the caller named,
    replacing whatever the store held there.

    Anti-coincidental-pass: assert the store still holds exactly one ``x``-keyed
    entry. An implementation that delegated to ``retain_source`` would upload the
    right bytes to a *disambiguated* key and leave the drifted copy at the named
    path — the failure mode this primitive exists to avoid.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/x.md"] = b"drifted out of band"
    store = _binding(fake)

    store.write_source("v", tmp_path, "imports/x.md", _delivered(tmp_path, "x.md", b"original"))

    assert fake.source_uploads == 1
    assert fake.sources["imports/x.md"] == b"original"
    assert [k for k in fake.sources if k.startswith("imports/x")] == ["imports/x.md"]


def test_vsb_ds_071_write_source_refuses_paths_that_leave_the_vault_tree(tmp_path):
    """``write_source`` refuses an absolute path or one walking out of the tree,
    on this binding too.

    Anti-coincidental-pass: the port's contract promises this refusal, and until
    now only the filesystem binding delivered it — a containment check written as
    a realpath comparison has nothing to compare against here, since this binding
    has no local tree. The segments would otherwise be handed to a URL builder
    that joins them verbatim. The upload counter is asserted at zero, so a
    binding that refused *after* uploading fails as well.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)

    delivered = _delivered(tmp_path, "d.md", b"data")
    for bad in ("../escape.md", "imports/../../escape.md", "/etc/passwd"):
        with pytest.raises(VaultRootEscapeError):
            store.write_source("v", tmp_path, bad, delivered)

    assert fake.source_uploads == 0
    assert fake.sources == {}


def test_vsb_ds_074_write_source_returns_the_digest_of_what_the_store_holds(tmp_path):
    """``write_source`` returns the digest of the copy as the store now keeps
    it, which for a format the store rewrites at rest is not the delivered
    digest.

    This binding cannot learn the as-stored digest from the upload itself, so
    the answer is a streamed re-read of the stored copy -- the one place the
    post-write read still belongs, because here it can differ from what was
    sent.

    Anti-coincidental-pass: the key is an Office package, so the fake stamps
    it and the two digests genuinely diverge (``stamped_uploads`` is the
    positive control). Returning the delivered digest fails the inequality;
    pulling the copy down to hash it locally fails ``source_reads == 0``; not
    consulting the store at all fails ``source_hashes == 1``.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)
    delivered = _minimal_office_package(tmp_path / "probe.docx")
    delivered_digest = "sha256:" + hashlib.sha256(delivered.read_bytes()).hexdigest()

    digest = store.write_source("v", tmp_path, "imports/probe.docx", delivered)

    assert fake.stamped_uploads == 1, "the store must actually have rewritten the copy"
    assert digest == fake.hash_source_bytes("v", "imports/probe.docx")
    assert digest != delivered_digest
    assert fake.source_hashes == 2  # one inside write_source, one by this test's control
    assert fake.source_reads == 0


def test_vsb_ds_075_retain_source_does_not_materialize_the_delivered_file(tmp_path, monkeypatch):
    """``retain_source`` hands the delivered file to the client by path and
    never loads it whole.

    Anti-coincidental-pass: whole-file reads of the delivered file are refused
    for the duration of the call -- ``read_bytes`` and any unsized read on an
    open handle alike -- so the bytes the fake ends up holding can only have
    arrived through bounded reads. The upload counter and the stored bytes are
    both asserted, so a retain that refused the file (and so never read it)
    fails too.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)
    external = tmp_path / "report.md"
    external.write_bytes(b"# Report\n\nbody")

    with monkeypatch.context() as m:
        refuse_whole_reads(m, external, graph_module._SOURCE_CHUNK_BYTES)
        rel = store.retain_source("v", tmp_path, external)

    assert rel == "imports/report.md"
    assert fake.source_uploads == 1
    assert fake.sources["imports/report.md"] == b"# Report\n\nbody"


def test_vsb_ds_033_source_exists_true_and_false():
    """``source_exists`` reports a retained source present and an absent one
    absent."""
    fake = _FakeGraphClient()
    fake.sources["imports/here.md"] = b"x"
    store = _binding(fake)

    assert store.source_exists("v", Path("/unused"), "imports/here.md") is True
    assert store.source_exists("v", Path("/unused"), "imports/gone.md") is False


def test_vsb_ds_072_no_source_is_symlinked_on_this_binding():
    """``source_is_symlink`` is False for every path under the document store.

    Not a stub: an item in a document library is a stored object, and nothing in
    this binding's write path can produce a link, so False is the true answer
    rather than an unimplemented one. That is what keeps the question on the
    port -- satisfiable by its weakest binding -- instead of behind an optional
    capability probe.

    Anti-coincidental-pass: the store-call counters are asserted at zero, so an
    implementation that reached for item metadata and inferred an answer from
    its shape fails here even while returning the right boolean. A present key
    and an absent one are both asserted, so the answer cannot be riding on
    lookup failure.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/here.md"] = b"x"
    store = _binding(fake)

    assert store.source_is_symlink("v", Path("/unused"), "imports/here.md") is False
    assert store.source_is_symlink("v", Path("/unused"), "imports/gone.md") is False
    assert fake.source_stats == 0
    assert fake.source_reads == 0


def test_vsb_ds_073_out_of_root_is_answered_from_the_path_shape():
    """``source_is_out_of_root`` answers from the path alone on this binding.

    There is no local tree here for a resolver to walk, so the shape of the
    recorded path is the whole of the containment question this store can be
    asked -- and exactly what its ``write_source`` refuses on those grounds.

    Anti-coincidental-pass: unlike this binding's ``source_is_symlink``, the
    answer is not a constant. A constant False fails the absolute and
    ``..``-bearing paths; a constant True fails the ordinary one. The store-call
    counters are asserted at zero, so an implementation that went to the store
    for an answer the path already carries fails while returning the right
    boolean, and a present key and an absent one are both asserted so the answer
    cannot be riding on lookup failure.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/here.md"] = b"x"
    store = _binding(fake)

    assert store.source_is_out_of_root("v", Path("/unused"), "imports/here.md") is False
    assert store.source_is_out_of_root("v", Path("/unused"), "imports/gone.md") is False
    assert store.source_is_out_of_root("v", Path("/unused"), "/etc/passwd") is True
    assert store.source_is_out_of_root("v", Path("/unused"), "imports/../escaped.md") is True
    assert fake.source_stats == 0
    assert fake.source_reads == 0


def test_vsb_ds_034_open_source_does_not_ask_for_metadata():
    """Opening a source sizes it from its content, with no item metadata read.

    Anti-coincidental-pass: the size alone would also come from the metadata of a
    store that keeps it current, so the metadata read is what must not happen.
    """
    fake = _FakeGraphClient()
    fake.sources["imports/s.md"] = b"abcde"

    with _binding(fake).open_source("v", Path("/unused"), "imports/s.md") as source:
        assert (source.size, b"".join(source)) == (5, b"abcde")
    assert fake.source_stats == 0


def test_open_source_bytes_declines_encodings_and_retries_a_throttle_once():
    """The content request asks for an unencoded reply, and a throttle is retried."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(429) if len(seen) == 1 else httpx.Response(200, content=b"SRC")

    with _client(handler).open_source_bytes("vault_a", "imports/x.md") as source:
        assert (source.size, b"".join(source)) == (3, b"SRC")
    assert [request.headers["accept-encoding"] for request in seen] == ["identity"] * 2
    assert str(seen[1].url).endswith("/vaults/vault_a/imports/x.md:/content")


def test_vsb_ds_035_read_source_round_trips_bytes():
    """``read_source`` returns the exact retained bytes, binary-safe."""
    fake = _FakeGraphClient()
    payload = b"\x00\x01binary\xffpayload"
    fake.sources["imports/b.bin"] = payload
    store = _binding(fake)

    assert store.read_source("v", Path("/unused"), "imports/b.bin") == payload


def test_vsb_ds_036_hash_source_canonical_form():
    """``hash_source`` returns the canonical ``sha256:<hex>`` of the retained
    bytes."""
    fake = _FakeGraphClient()
    payload = b"hash me"
    fake.sources["imports/h.md"] = payload
    store = _binding(fake)

    assert store.hash_source("v", Path("/unused"), "imports/h.md") == (
        "sha256:" + hashlib.sha256(payload).hexdigest()
    )


def test_vsb_ds_037_iter_source_delegates_to_client_stream():
    """``iter_source`` yields the chunks the Graph client streams and never
    routes through the buffered whole-body read.

    Anti-coincidental-pass: the payload spans more than one stream chunk, so a
    multi-chunk reassembly can only come from the fake's
    ``stream_source_bytes``; assert ``source_reads == 0`` so a binding wired to
    ``read_source_bytes`` (the easy wrong delegation) fails, and assert the
    chunk count so a whole-body single yield would too.
    """
    fake = _FakeGraphClient()
    payload = b"x" * (STREAM_CHUNK_BYTES + 10)
    fake.sources["imports/x.md"] = payload
    store = _binding(fake)

    chunks = list(store.iter_source("v1", Path("/unused"), "imports/x.md"))

    assert b"".join(chunks) == payload
    assert len(chunks) == 2
    assert fake.source_streams == [("v1", "imports/x.md")]
    assert fake.source_reads == 0


def test_vsb_ds_050_download_url_delegates_to_client(tmp_path):
    """``download_url`` returns the URL the Graph client mints for a retained
    source, so the browser fetches the bytes directly from the store.

    Anti-coincidental-pass: assert the exact URL the client would issue is
    returned -- a binding that ignored the client or returned a stub would not
    match. This is the document-store binding's half of the browser-delivery path
    (CAS-ADR-043).
    """
    fake = _FakeGraphClient()
    fake.sources["imports/x.pdf"] = b"%PDF-1.4"
    store = _binding(fake)

    assert store.download_url("v", tmp_path, "imports/x.pdf") == (
        "https://sp.example/download/imports/x.pdf?t=fake"
    )


def test_vsb_ds_051_download_url_none_when_source_absent(tmp_path):
    """``download_url`` returns ``None`` for a source not retained on the store, so
    the service can distinguish "not retained" from a real URL.

    Boundary: a document record whose bytes are missing from the store yields no
    URL rather than a bogus one.
    """
    store = _binding(_FakeGraphClient())  # nothing retained
    assert store.download_url("v", tmp_path, "imports/missing.pdf") is None


def test_vsb_ds_060_delete_source_tree_removes_the_vault_folder(minimal_vault_config_dict):
    """``delete_source_tree`` delegates to the client's folder delete (by vault id),
    removing every retained source in the folder.
    ``storage_root`` is unused under this binding (passed ``None`` by the core).

    Anti-coincidental-pass: assert both the recorded ``delete_tree`` call *and* that
    no retained source remains in the fake.
    """
    fake = _FakeGraphClient()
    store = _binding(fake)
    fake.sources["imports/source.md"] = b"retained source"

    store.delete_source_tree("v", None)

    assert fake.deleted_trees == ["v"]
    assert fake.sources == {}


def test_vsb_ds_061_delete_source_tree_idempotent(minimal_vault_config_dict):
    """A second ``delete_source_tree`` on an already-removed vault does not raise --
    the client tolerates a missing folder."""
    fake = _FakeGraphClient()
    store = _binding(fake)
    fake.sources["imports/source.md"] = b"retained source"

    store.delete_source_tree("v", None)
    store.delete_source_tree("v", None)  # idempotent second pass

    assert fake.deleted_trees == ["v", "v"]
    assert fake.sources == {}


# --------------------------------------------------------------------------
# Graph client tests, against httpx.MockTransport
# --------------------------------------------------------------------------


def _client(handler, *, root_path: str = "vaults", sleep=lambda _s: None) -> SharePointGraphClient:
    transport = httpx.MockTransport(handler)
    return SharePointGraphClient(
        site_id=_SITE,
        drive_id=_DRIVE,
        root_path=root_path,
        token_provider=lambda: "tok",
        http_client=httpx.Client(transport=transport),
        sleep=sleep,
    )


def test_vsb_ds_009_close_closes_http_client():
    """``SharePointGraphClient.close`` closes its underlying ``httpx.Client`` so a
    short-lived job releases the connection pool at shutdown.

    Anti-coincidental-pass: assert the real client reports ``is_closed`` after the
    call -- a ``close`` that did not delegate to ``self._http.close()`` would leave
    it open (``is_closed`` False).
    """
    client = _client(lambda r: httpx.Response(200, json={"value": []}))
    assert client._http.is_closed is False

    client.close()

    assert client._http.is_closed is True


def test_vsb_ds_010_client_issues_scoped_authenticated_requests(tmp_path):
    """Each operation issues the expected method against a site/drive-scoped path
    carrying a bearer token.

    Anti-coincidental-pass: assert the path is rooted at
    ``/sites/{site}/drives/{drive}/root`` (least privilege per CAS-ADR-043 §3),
    never a tenant-wide ``/drives`` path, and that every request carries
    ``Authorization: Bearer tok`` — a client that walked a tenant-wide path or
    dropped the token would still satisfy a permissive mock.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url)
        if request.method == "GET" and url.endswith("source.txt:/content"):
            return httpx.Response(200, content=b"source")
        if request.method == "PUT":
            return httpx.Response(201, json={})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(500, text="unexpected")

    client = _client(handler)

    assert client.read_source_bytes("vault_a", "source.txt") == b"source"
    source = tmp_path / "source.txt"
    source.write_bytes(b"source")
    client.upload_source("vault_a", "source.txt", source)
    client.delete_tree("vault_a")

    scope = f"/sites/{_SITE}/drives/{_DRIVE}/root"
    methods = {r.method for r in seen}
    assert methods == {"GET", "PUT", "DELETE"}
    for r in seen:
        assert r.headers["authorization"] == "Bearer tok"
        assert scope in str(r.url)
        # No tenant-wide drive path leaks in.
        assert "/drives/" + _DRIVE in str(r.url)
        assert str(r.url).split("/drives/")[0].endswith(f"/sites/{_SITE}")

    # The PUT and the content read both target the file content endpoint.
    put = next(r for r in seen if r.method == "PUT")
    assert str(put.url).endswith("/vaults/vault_a/source.txt:/content")


def test_vsb_ds_011_fail_closed_and_404_tolerant():
    """A Graph 4xx/5xx fails closed as a ``SourceStoreRefusalError`` naming the status; a 404
    on read is the absent case (``None``); a 404 on delete is tolerated.

    Anti-coincidental-pass: a client that swallowed errors would pass a naive
    happy path — assert the raise on 403/500 and the distinct 404 handling per
    operation.
    """
    denied = _client(lambda r: httpx.Response(403, text="denied"))
    with pytest.raises(SourceStoreRefusalError, match="403"):
        denied.source_item("v", "imports/source.md")

    absent = _client(lambda r: httpx.Response(404))
    assert absent.source_item("v", "imports/source.md") is None
    absent.delete_tree("v")  # 404 on delete is tolerated, no raise

    broken = _client(lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(SourceStoreRefusalError, match="500"):
        broken.delete_tree("v")


def test_vsb_ds_012_single_retry_on_throttle():
    """A single 429 with ``Retry-After`` is retried once and then succeeds; a
    persistent 429 raises after exactly one retry.

    Anti-coincidental-pass: assert the request count (2, not 1 and not infinite)
    and that the sleep honored ``Retry-After`` — a client that never retried, or
    that looped forever, would fail.
    """
    calls = {"n": 0}
    sleeps: list[float] = []

    def transient(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, content=b"ok")

    client = _client(transient, sleep=sleeps.append)
    assert client.read_source_bytes("v", "imports/source.md") == b"ok"
    assert calls["n"] == 2
    assert sleeps == [2.0]

    persistent = {"n": 0}

    def always_429(request: httpx.Request) -> httpx.Response:
        persistent["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"})

    client2 = _client(always_429)
    with pytest.raises(SourceStoreRefusalError, match="429"):
        client2.read_source_bytes("v", "imports/source.md")
    assert persistent["n"] == 2  # original attempt + one retry, then give up


def test_vsb_ds_013_client_requires_configured_site_and_drive():
    """With site_id/drive_id unset, an operation fails loud rather than
    addressing a malformed path.

    Boundary: the builder constructs offline with empty coordinates (so the cloud
    boot's positive control can resolve the binding), but an actual Graph call
    must refuse rather than issue a request to ``/sites//drives//root``.
    """
    client = SharePointGraphClient(
        site_id=None,
        drive_id=None,
        root_path="vaults",
        token_provider=lambda: "tok",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
    )
    with pytest.raises(RuntimeError, match="site_id"):
        client.list_sources("v")


class _StubToken:
    token = "tok"


class _StubCredential:
    """Offline stand-in for ``DefaultAzureCredential``: mints a fixed token."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def get_token(self, *scopes, **kwargs) -> _StubToken:
        return _StubToken()


def _built_client(handler, monkeypatch) -> SharePointGraphClient:
    """Build the client through the production builder, wiring its ``httpx.Client``
    to a ``MockTransport`` and stubbing the managed-identity credential.

    Exercises the builder's *own* client construction -- crucially its
    ``follow_redirects`` setting -- rather than a client hand-built by the test, so
    a builder that does not follow redirects is caught.
    """
    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client
    monkeypatch.setattr("azure.identity.DefaultAzureCredential", _StubCredential)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *a, **kw: real_client_cls(*a, **{**kw, "transport": transport}),
    )
    config = StackDocumentStoreConfig(site_id=_SITE, drive_id=_DRIVE)
    return build_sharepoint_graph_client(config)


def test_vsb_ds_021_content_reads_follow_graph_302_redirect(monkeypatch):
    """Graph's ``.../:/content`` endpoint answers a content GET with a 302 to a
    short-lived download URL; the built client must follow it and return the body.

    Anti-coincidental-pass: the client is built through the production builder with
    the redirect served by the transport, so a builder that does not enable
    ``follow_redirects`` yields the empty 302 body and both assertions fail.
    """
    body = b"# Retained source\n"
    download_host = "download.sharepoint.example"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.microsoft.com":
            # The content endpoint redirects to a short-lived, pre-signed download
            # URL on a different host -- exactly Graph's behavior.
            return httpx.Response(
                302, headers={"Location": f"https://{download_host}/blob?sig=abc"}
            )
        # The download URL serves the real bytes. httpx strips Authorization across
        # the host hop, matching the pre-signed URL contract.
        return httpx.Response(200, content=body)

    client = _built_client(handler, monkeypatch)

    assert client.read_source_bytes("vault_a", "imports/x.md") == body
    assert client.hash_source_bytes("vault_a", "imports/x.md") == (
        "sha256:" + hashlib.sha256(body).hexdigest()
    )


def test_vsb_ds_020_graph_client_builder_resolves_in_clean_interpreter():
    """In a fresh interpreter, ``build_sharepoint_graph_client`` imports ``azure``
    and constructs the credential without ``ImportError``.

    Mirrors ``test_cloud_async_transport_resolves_in_a_clean_interpreter``: an
    ``ImportError`` here is a packaging defect (the locked image would omit the
    sync credential's transport and the binding would fail on first use); a
    network/auth failure of an *actual* Graph call is a separate, tolerated
    condition not exercised by mere construction.
    """
    code = textwrap.dedent(
        """
        import sys
        from sage.config import StackDocumentStoreConfig
        from sage.vault_source_document_store import build_sharepoint_graph_client

        client = build_sharepoint_graph_client(StackDocumentStoreConfig())
        assert any(m == "azure" or m.startswith("azure.") for m in sys.modules), (
            "the Graph client builder did not import the azure SDK"
        )
        print("OK")
        """
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "OK" in result.stdout


# --------------------------------------------------------------------------
# Graph client source-byte tests, against httpx.MockTransport
# --------------------------------------------------------------------------


def test_vsb_ds_040_source_ops_hit_scoped_content_and_item_urls(tmp_path):
    """``upload_source`` / ``read_source_bytes`` / ``source_item`` address the
    site/drive-scoped content and item endpoints under a bearer token.

    Anti-coincidental-pass: assert the PUT and content GET end at
    ``imports/x.md:/content`` and the stat GET ends at the bare item path (no
    ``:/content``), every request is site/drive-scoped and bearer-authenticated,
    and no tenant-wide path leaks.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url)
        if request.method == "PUT":
            return httpx.Response(201, json={})
        if request.method == "GET" and url.endswith(":/content"):
            return httpx.Response(200, content=b"SRC")
        if request.method == "GET":
            return httpx.Response(200, json={"name": "x.md", "size": 3})
        return httpx.Response(500, text="unexpected")

    client = _client(handler)
    client.upload_source("vault_a", "imports/x.md", _delivered(tmp_path, "x.md", b"SRC"))
    assert client.read_source_bytes("vault_a", "imports/x.md") == b"SRC"
    assert client.source_item("vault_a", "imports/x.md") == {"name": "x.md", "size": 3}

    scope = f"/sites/{_SITE}/drives/{_DRIVE}/root"
    for r in seen:
        assert r.headers["authorization"] == "Bearer tok"
        assert scope in str(r.url)
        assert str(r.url).split("/drives/")[0].endswith(f"/sites/{_SITE}")

    put = next(r for r in seen if r.method == "PUT")
    assert str(put.url).endswith("/vaults/vault_a/imports/x.md:/content")
    content_get = next(r for r in seen if r.method == "GET" and str(r.url).endswith(":/content"))
    assert str(content_get.url).endswith("/vaults/vault_a/imports/x.md:/content")
    stat_get = next(r for r in seen if r.method == "GET" and not str(r.url).endswith(":/content"))
    assert str(stat_get.url).endswith("/vaults/vault_a/imports/x.md")


def test_vsb_ds_041_source_ops_fail_closed_and_404_tolerant(tmp_path):
    """A Graph 4xx/5xx on a source op fails closed as ``SourceStoreRefusalError``; a 404 on
    ``source_item`` is the absent case (``None``).

    Anti-coincidental-pass: assert the raise on 403/500 *and* the distinct 404
    handling — a client that swallowed errors would pass a naive happy path.
    """
    denied = _client(lambda r: httpx.Response(403, text="denied"))
    with pytest.raises(SourceStoreRefusalError, match="403"):
        denied.read_source_bytes("v", "imports/x.md")

    absent = _client(lambda r: httpx.Response(404))
    assert absent.source_item("v", "imports/x.md") is None

    broken = _client(lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(SourceStoreRefusalError, match="500"):
        broken.upload_source("v", "imports/x.md", _delivered(tmp_path, "x.md", b"data"))


def test_vsb_ds_042_source_read_retries_once_on_throttle():
    """A single 429 on a source read is retried once and then succeeds.

    Anti-coincidental-pass: assert exactly two attempts (one retry, not zero and
    not infinite).
    """
    calls = {"n": 0}

    def transient(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, content=b"SRC")

    client = _client(transient)
    assert client.read_source_bytes("v", "imports/x.md") == b"SRC"
    assert calls["n"] == 2


def test_vsb_ds_043_hash_source_streams_multi_chunk_body():
    """``hash_source_bytes`` streams the content and returns the canonical
    ``sha256:<hex>`` over a body larger than one read chunk.

    Anti-coincidental-pass: drive a multi-chunk body and assert the streaming GET
    path was taken (spy on ``_http.stream``) and the digest matches — an
    implementation that loaded the whole body via ``read_source_bytes`` would not
    exercise ``stream``.
    """
    body = b"abcdefgh" * 40000  # 320 KB: spans several 64 KiB read chunks

    client = _client(lambda r: httpx.Response(200, content=body))
    streamed: list[tuple] = []
    real_stream = client._http.stream

    def spy(*args, **kwargs):
        streamed.append((args, kwargs))
        return real_stream(*args, **kwargs)

    client._http.stream = spy

    digest = client.hash_source_bytes("v", "imports/big.bin")
    assert digest == "sha256:" + hashlib.sha256(body).hexdigest()
    assert streamed, "hash_source_bytes did not use the streaming GET path"


def test_vsb_ds_044_stream_source_bytes_scoped_url_and_multichunk():
    """``stream_source_bytes`` GETs the site/drive-scoped ``:/content`` endpoint
    under a bearer and yields the body in multiple bounded chunks.

    Anti-coincidental-pass: a >64 KiB body must surface as more than one chunk
    (a whole-body ``resp.content`` implementation joins correctly but yields
    once); the scoped-URL assertions kill tenant-wide-path regressions.
    """
    body = b"abcdefgh" * 40000  # 320 KB: spans several 64 KiB read chunks
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=body)

    client = _client(handler)
    chunks = list(client.stream_source_bytes("vault_a", "imports/x.md"))

    assert b"".join(chunks) == body
    assert len(chunks) > 1
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert f"/sites/{_SITE}/drives/{_DRIVE}/root" in str(seen[0].url)
    assert str(seen[0].url).endswith("/vaults/vault_a/imports/x.md:/content")


def test_vsb_ds_045_stream_source_retries_once_on_throttle():
    """A 429 before any chunk has flowed is retried once, honoring
    ``Retry-After``, and the stream then delivers.

    Anti-coincidental-pass: assert exactly two requests and the recorded sleep
    -- a stream that skipped the retry loop surfaces the 429 as a refusal.
    """
    calls = {"n": 0}
    slept: list[float] = []

    def transient(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1.5"})
        return httpx.Response(200, content=b"SRC")

    client = _client(transient, sleep=slept.append)
    assert b"".join(client.stream_source_bytes("v", "imports/x.md")) == b"SRC"
    assert calls["n"] == 2
    assert slept == [1.5]


def test_vsb_ds_046_stream_source_fails_loud_on_error():
    """A Graph 4xx on the streaming read fails closed as ``SourceStoreRefusalError`` naming
    the op and target.

    Anti-coincidental-pass: a generator that yielded the error body as content
    would pass a join-only check; the raises-check catches fail-open.
    """
    client = _client(lambda r: httpx.Response(404, text="gone"))
    with pytest.raises(SourceStoreRefusalError, match="stream source.*imports/x.md"):
        list(client.stream_source_bytes("v", "imports/x.md"))


def test_vsb_ds_047_abandoned_stream_closes_response():
    """Closing the iterator early unwinds the streaming context and releases
    the HTTP response.

    Anti-coincidental-pass: an implementation not structured around the
    ``with self._http.stream(...)`` block (e.g. a manual ``send``) leaks the
    connection and never records the context exit.
    """
    exits: list[bool] = []

    class _Resp:
        status_code = 200
        headers: dict = {}

        def iter_bytes(self, chunk_size: int):
            while True:
                yield b"chunk"

    class _StreamCM:
        def __enter__(self):
            return _Resp()

        def __exit__(self, *exc) -> None:
            exits.append(True)

    class _StubHttp:
        def stream(self, method: str, url: str, **kwargs):
            return _StreamCM()

    client = SharePointGraphClient(
        site_id=_SITE,
        drive_id=_DRIVE,
        root_path="vaults",
        token_provider=lambda: "tok",
        http_client=_StubHttp(),  # type: ignore[arg-type]
    )

    it = client.stream_source_bytes("v", "imports/endless.bin")
    assert next(it) == b"chunk"
    assert exits == []  # still streaming
    it.close()
    assert exits == [True]


def test_vsb_ds_052_source_download_url_reads_graph_annotation():
    """``source_download_url`` returns the driveItem's
    ``@microsoft.graph.downloadUrl`` -- a pre-authenticated, time-limited URL Graph
    returns on an item metadata GET -- and ``None`` when the annotation is absent
    or the item is missing.

    Anti-coincidental-pass: assert the exact annotated URL is returned (a client
    reading a wrong key, or the bare item URL, would yield ``None``), and that both
    the missing-annotation and 404 paths resolve to ``None``. The metadata GET
    carries no ``:/content`` suffix, so the bytes are never pulled through this
    process.
    """
    dl = "https://contoso.sharepoint.com/_layouts/15/download.aspx?tempauth=abc123"
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"name": "x.pdf", "size": 8, "@microsoft.graph.downloadUrl": dl}
        )

    assert _client(handler).source_download_url("vault_a", "imports/x.pdf") == dl
    # An item metadata GET, not a content download.
    assert not str(seen[0].url).endswith(":/content")


def test_vsb_ds_062_delete_tree_issues_scoped_authenticated_folder_delete():
    """``delete_tree`` issues one DELETE against the vault *folder* URL
    (site/drive-scoped, bearer-authed), not the config item and not a content
    endpoint.

    Anti-coincidental-pass: assert the DELETE targets ``.../root:/vaults/v`` with no
    ``vault_config.yaml`` and no ``:/content`` suffix -- a delegate that deleted only
    the config file (the existing ``delete_config`` behaviour) would leave the
    sources, and a tenant-wide path would breach least privilege (CAS-ADR-043 §3).
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    client = _client(handler)
    client.delete_tree("v")

    assert len(seen) == 1
    req = seen[0]
    assert req.method == "DELETE"
    assert req.headers["authorization"] == "Bearer tok"
    url = str(req.url)
    assert url.endswith(f"/sites/{_SITE}/drives/{_DRIVE}/root:/vaults/v")
    assert "vault_config.yaml" not in url
    assert ":/content" not in url


def test_vsb_ds_063_delete_tree_is_404_tolerant_and_fails_closed():
    """A 404 (folder already gone) is tolerated; any other 4xx/5xx fails closed."""
    absent = _client(lambda r: httpx.Response(404))
    absent.delete_tree("v")  # no raise

    denied = _client(lambda r: httpx.Response(403, text="denied"))
    with pytest.raises(SourceStoreRefusalError, match="403"):
        denied.delete_tree("v")


def test_vsb_ds_064_delete_tree_retries_once_on_throttle():
    """A single 429 with ``Retry-After`` is retried once and then succeeds (reusing
    the shared ``_request`` retry).

    Anti-coincidental-pass: assert exactly two attempts and that the sleep honored
    ``Retry-After`` -- a delete that never retried, or looped forever, would fail.
    """
    calls = {"n": 0}
    sleeps: list[float] = []

    def transient(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(204)

    client = _client(transient, sleep=sleeps.append)
    client.delete_tree("v")
    assert calls["n"] == 2
    assert sleeps == [0.0]


def test_vsb_ds_065_write_archive_targets_drive_root_sibling_of_root_path():
    """``write_archive`` PUTs to a drive-root-relative content path that is NOT under
    the vault ``root_path``, so the archive survives the vault-folder delete and is
    invisible to vault discovery.

    Anti-coincidental-pass: the archive URL must contain ``/root:/_teardown_archives/``
    and must NOT contain the ``/vaults/`` root_path segment -- an archive written
    under ``root_path/<vault_id>/`` would be deleted with the vault folder, and one
    written under ``root_path`` would be enumerated as a stray vault by discovery.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={})

    client = _client(handler)  # root_path defaults to "vaults"
    client.write_archive("_teardown_archives/v-20260101T000000Z/schema.dump", b"DUMP")

    assert len(seen) == 1
    req = seen[0]
    assert req.method == "PUT"
    assert req.headers["authorization"] == "Bearer tok"
    url = str(req.url)
    assert f"/sites/{_SITE}/drives/{_DRIVE}/root:/_teardown_archives/" in url
    assert url.endswith("/schema.dump:/content")
    assert "/vaults/" not in url  # NOT under the vault root_path


def test_vsb_ds_066_list_sources_enumerates_vault_folder_recursively():
    """``list_sources`` walks the vault folder, recursing into subfolders, and
    returns each file's vault-relative path and size, ordered by path.

    Anti-coincidental-pass: the fixture nests a file one folder deep, so a
    non-recursive walk (top-level only) would miss it; assert both the nested path
    and its size are present.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/vaults/v:/children"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"name": "notes.md", "file": {}, "size": 4},
                        {"name": "imports", "folder": {}},
                    ]
                },
            )
        if url.endswith("/vaults/v/imports:/children"):
            return httpx.Response(200, json={"value": [{"name": "a.pdf", "file": {}, "size": 9}]})
        return httpx.Response(500, text="unexpected")

    client = _client(handler)
    assert client.list_sources("v") == [
        {"path": "imports/a.pdf", "size": 9},
        {"path": "notes.md", "size": 4},
    ]

    # Item exists but Graph returned no downloadUrl -> None.
    no_anno = _client(lambda r: httpx.Response(200, json={"name": "x.pdf", "size": 8}))
    assert no_anno.source_download_url("v", "imports/x.pdf") is None

    # Item absent (404) -> None.
    absent = _client(lambda r: httpx.Response(404))
    assert absent.source_download_url("v", "imports/x.pdf") is None


# --------------------------------------------------------------------------
# Graph client streaming upload: single PUT below the session threshold, an
# upload session above it
# --------------------------------------------------------------------------

_FRAGMENT = 327_680  # Graph's fragment quantum: 320 KiB
_SESSION_URL = "https://up.example/session-1"


def _small_thresholds(monkeypatch) -> None:
    """Pin the session threshold and fragment size to one Graph quantum so a
    test file of a few hundred KiB exercises the multi-fragment path."""
    monkeypatch.setattr(graph_module, "_UPLOAD_SESSION_THRESHOLD_BYTES", _FRAGMENT)
    monkeypatch.setattr(graph_module, "_UPLOAD_FRAGMENT_BYTES", _FRAGMENT)


def _session_handler(seen: list[httpx.Request], *, fragment_status):
    """A Graph stand-in for the session flow: answers the session create with
    an ``uploadUrl`` and each fragment ``PUT`` with ``fragment_status(index,
    request)``. Every request is recorded, with its body read, so a test can
    assert ranges and reassemble the payload."""
    fragments = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        url = str(request.url)
        if request.method == "POST" and url.endswith(":/createUploadSession"):
            return httpx.Response(
                200, json={"uploadUrl": _SESSION_URL, "expirationDateTime": "2099-01-01T00:00:00Z"}
            )
        if request.method == "PUT" and url == _SESSION_URL:
            index = fragments["n"]
            fragments["n"] += 1
            return fragment_status(index, request)
        if request.method == "DELETE" and url == _SESSION_URL:
            return httpx.Response(204)
        return httpx.Response(500, text=f"unexpected {request.method} {url}")

    return handler


def _accept_fragments(total_fragments: int):
    """Fragment responses for a clean upload: 202 until the last, then 201."""

    def respond(index: int, request: httpx.Request) -> httpx.Response:
        if index < total_fragments - 1:
            return httpx.Response(202, json={"nextExpectedRanges": ["?-"]})
        return httpx.Response(201, json={"id": "item", "size": 0, "file": {}})

    return respond


def _fragment_puts(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in seen if r.method == "PUT" and str(r.url) == _SESSION_URL]


def test_vsb_ds_076_small_source_is_one_streaming_put_with_a_fixed_length(tmp_path, monkeypatch):
    """A source at or below the session threshold is uploaded with a single
    ``PUT`` to the content endpoint whose body is streamed from the file and
    declared with an explicit ``Content-Length``.

    Anti-coincidental-pass: whole-file reads of the source are refused for the
    duration -- ``read_bytes`` and any unsized read on an open handle -- so a
    body assembled from one fails; ``content-length`` is asserted equal to the
    size and ``transfer-encoding`` asserted absent, so an iterator body sent
    chunked -- which Graph's simple upload does not accept -- fails; exactly
    one request excludes a session for a small file.
    """
    body = (bytes(range(256)) * 1200)[:300_000]
    source = _delivered(tmp_path, "x.bin", body)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return httpx.Response(201, json={"id": "item", "size": len(body), "file": {}})

    client = _client(handler)
    with monkeypatch.context() as m:
        refuse_whole_reads(m, source, graph_module._SOURCE_CHUNK_BYTES)
        client.upload_source("vault_a", "imports/x.bin", source)

    assert len(seen) == 1
    put = seen[0]
    assert put.method == "PUT"
    assert str(put.url).endswith("/vaults/vault_a/imports/x.bin:/content")
    assert put.headers["authorization"] == "Bearer tok"
    assert put.headers["content-length"] == "300000"
    assert "transfer-encoding" not in put.headers
    assert put.content == body


def test_vsb_ds_077_large_source_is_an_upload_session_of_ranged_unauthenticated_fragments(
    tmp_path, monkeypatch
):
    """A source above the session threshold is uploaded through an upload
    session: one site/drive-scoped, bearer-authenticated ``createUploadSession``
    asking to replace the item, then sequential fragment ``PUT``s to the
    session's ``uploadUrl`` carrying ``Content-Range`` / ``Content-Length`` and
    no bearer, the whole file never held in memory.

    Anti-coincidental-pass: a whole-file ``PUT`` to ``:/content`` fails the
    session-create assertion; a bearer on a fragment ``PUT`` (which Graph
    answers with 401) fails the header assertion; the three ``Content-Range``
    values are asserted exactly, so an off-by-one on either end or a wrong
    total fails; the fragments reassemble to the file, so a boundary error
    that dropped or duplicated bytes fails; whole-file and whole-fragment reads
    are refused throughout, so each fragment must itself be streamed.
    """
    _small_thresholds(monkeypatch)
    body = (bytes(range(256)) * ((2 * _FRAGMENT + 100) // 256 + 1))[: 2 * _FRAGMENT + 100]
    source = _delivered(tmp_path, "big.bin", body)
    seen: list[httpx.Request] = []

    client = _client(_session_handler(seen, fragment_status=_accept_fragments(3)))
    with monkeypatch.context() as m:
        refuse_whole_reads(m, source, graph_module._SOURCE_CHUNK_BYTES)
        client.upload_source("vault_a", "imports/big.bin", source)

    create = [r for r in seen if r.method == "POST"]
    assert len(create) == 1
    assert str(create[0].url).endswith("/vaults/vault_a/imports/big.bin:/createUploadSession")
    assert create[0].headers["authorization"] == "Bearer tok"
    assert f"/sites/{_SITE}/drives/{_DRIVE}/root" in str(create[0].url)
    import json

    assert json.loads(create[0].content) == {
        "item": {"@microsoft.graph.conflictBehavior": "replace"}
    }

    puts = _fragment_puts(seen)
    total = len(body)
    assert [p.headers["content-range"] for p in puts] == [
        f"bytes 0-{_FRAGMENT - 1}/{total}",
        f"bytes {_FRAGMENT}-{2 * _FRAGMENT - 1}/{total}",
        f"bytes {2 * _FRAGMENT}-{total - 1}/{total}",
    ]
    assert [int(p.headers["content-length"]) for p in puts] == [_FRAGMENT, _FRAGMENT, 100]
    assert all("authorization" not in p.headers for p in puts)
    assert b"".join(p.content for p in puts) == body
    assert not any(str(r.url).endswith(":/content") for r in seen)
    assert not any(r.method == "DELETE" for r in seen)


def test_vsb_ds_078_fragment_geometry_honors_the_store_rules():
    """The fragment size is a multiple of Graph's 320 KiB quantum and under its
    60 MiB per-request ceiling, and the session threshold sits under the simple
    upload's 250 MB limit.

    Pinned rather than trusted to a comment: a fragment that is not a multiple
    of the quantum fails only when the *last* range is committed, which no
    offline test can reproduce.
    """
    assert graph_module._UPLOAD_FRAGMENT_BYTES % _FRAGMENT == 0
    assert graph_module._UPLOAD_FRAGMENT_BYTES < 60 * 1024 * 1024
    assert 0 < graph_module._UPLOAD_SESSION_THRESHOLD_BYTES <= 250 * 1000 * 1000


def test_vsb_ds_079_failed_fragment_cancels_the_session_and_fails_closed(tmp_path, monkeypatch):
    """A fragment the store refuses fails closed as a ``SourceStoreRefusalError`` naming
    the op, the target and the status -- after cancelling the session, so no
    half-uploaded temporary lingers until the store expires it.

    Anti-coincidental-pass: the cancel is asserted as a ``DELETE`` on the
    session URL issued after the failing fragment, so an implementation that
    raised without cleaning up, or cleaned up first and then continued, fails;
    the absence of a third fragment excludes an upload that ignored the error.
    """
    _small_thresholds(monkeypatch)
    body = bytes(2 * _FRAGMENT + 100)
    source = _delivered(tmp_path, "big.bin", body)
    seen: list[httpx.Request] = []

    def refuse_second(index: int, request: httpx.Request) -> httpx.Response:
        if index == 1:
            return httpx.Response(500, text="store refused")
        return _accept_fragments(3)(index, request)

    client = _client(_session_handler(seen, fragment_status=refuse_second))
    with pytest.raises(SourceStoreRefusalError, match=r"write source.*imports/big\.bin.*500"):
        client.upload_source("vault_a", "imports/big.bin", source)

    methods = [(r.method, str(r.url)) for r in seen]
    assert methods.count(("PUT", _SESSION_URL)) == 2, "no fragment may follow the refusal"
    assert methods[-1] == ("DELETE", _SESSION_URL), "the session must be cancelled last"


def test_vsb_ds_080_throttled_fragment_is_retried_once_with_the_same_range(tmp_path, monkeypatch):
    """A 429 on a fragment is retried once, honoring ``Retry-After``, and the
    retry re-sends the *same* range.

    Anti-coincidental-pass: the two ``Content-Range`` headers for the first
    range are asserted identical, so a retry that advanced the offset (which
    the store would answer with 416) fails; the fragment count is four, so no
    retry or an unbounded one fails.
    """
    _small_thresholds(monkeypatch)
    body = bytes(2 * _FRAGMENT + 100)
    source = _delivered(tmp_path, "big.bin", body)
    seen: list[httpx.Request] = []
    slept: list[float] = []
    throttled = {"done": False}

    def throttle_first(index: int, request: httpx.Request) -> httpx.Response:
        if index == 0 and not throttled["done"]:
            throttled["done"] = True
            return httpx.Response(429, headers={"Retry-After": "0"})
        # The retry re-sends fragment 0, so the accepting sequence is offset by one.
        return _accept_fragments(3)(index - 1, request)

    client = _client(_session_handler(seen, fragment_status=throttle_first), sleep=slept.append)
    client.upload_source("vault_a", "imports/big.bin", source)

    puts = _fragment_puts(seen)
    assert len(puts) == 4
    assert puts[0].headers["content-range"] == puts[1].headers["content-range"]
    assert slept == [0.0]
    assert b"".join(p.content for p in puts[1:]) == body


def test_vsb_ds_081_refused_session_creation_fails_closed_before_any_bytes_flow(
    tmp_path, monkeypatch
):
    """A store that declines to open a session (507 Insufficient Storage, say)
    fails closed naming the status, and no fragment is sent.

    Anti-coincidental-pass: a client that checked only fragment responses would
    treat the missing ``uploadUrl`` as some other error, or send bytes nowhere;
    the ``PUT`` count of zero is the discriminator.
    """
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "big.bin", bytes(2 * _FRAGMENT + 100))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(507, text="insufficient storage")

    client = _client(handler)
    with pytest.raises(SourceStoreRefusalError, match="507"):
        client.upload_source("vault_a", "imports/big.bin", source)

    assert [r.method for r in seen] == ["POST"]


def test_vsb_ds_082_premature_completion_is_an_error(tmp_path, monkeypatch):
    """A store reporting the item complete before the last fragment has been
    sent is an error, not a success: the copy it holds is not the file.

    Anti-coincidental-pass: an implementation returning on the first 2xx
    regardless of remaining bytes returns normally here; the raise is the
    discriminator, and the cancel proves the session was not left open.
    """
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "big.bin", bytes(2 * _FRAGMENT + 100))
    seen: list[httpx.Request] = []

    def complete_early(index: int, request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"id": "item", "size": 0, "file": {}})

    client = _client(_session_handler(seen, fragment_status=complete_early))
    with pytest.raises(SourceStoreRefusalError, match=r"write source.*imports/big\.bin"):
        client.upload_source("vault_a", "imports/big.bin", source)

    assert (seen[-1].method, str(seen[-1].url)) == ("DELETE", _SESSION_URL)


def test_vsb_ds_083_small_source_put_is_retried_once_with_a_fresh_body(tmp_path):
    """A 429 on the single-request upload is retried once, honoring
    ``Retry-After``, and the retry carries the whole file again.

    Anti-coincidental-pass: the retried request's body is asserted equal to
    the file, so a retry that replayed the first attempt's exhausted generator
    (an empty second body) fails; its ``Content-Length`` is asserted too, so a
    resend that rebuilt the body but not the fixed-length framing fails;
    exactly two requests excludes no retry.
    """
    body = bytes(range(256)) * 300
    source = _delivered(tmp_path, "x.bin", body)
    seen: list[httpx.Request] = []
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(201, json={"id": "item", "size": len(body), "file": {}})

    client = _client(handler, sleep=slept.append)
    client.upload_source("vault_a", "imports/x.bin", source)

    assert [r.method for r in seen] == ["PUT", "PUT"]
    assert slept == [0.0]
    assert seen[1].content == body
    assert seen[1].headers["content-length"] == str(len(body))
    assert "transfer-encoding" not in seen[1].headers


def test_vsb_ds_084_small_source_put_gives_up_after_one_retry(tmp_path):
    """A persistent 429 on the single-request upload fails closed naming the
    status after exactly one retry.

    Anti-coincidental-pass: the request count is the whole claim. A loop that
    retried without bound never returns to raise; one that dropped its bound
    but kept its two attempts falls through to a different error, so the
    ``429`` match fails; no retry gives one request.
    """
    source = _delivered(tmp_path, "x.bin", b"payload")
    seen: list[httpx.Request] = []

    def always_429(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(429, headers={"Retry-After": "0"})

    client = _client(always_429)
    with pytest.raises(SourceStoreRefusalError, match=r"write source.*imports/x\.bin.*429"):
        client.upload_source("vault_a", "imports/x.bin", source)

    assert len(seen) == 2


def test_vsb_ds_085_persistently_throttled_fragment_gives_up_after_one_retry_and_cancels(
    tmp_path, monkeypatch
):
    """A fragment the store keeps throttling is re-sent once, then the upload
    fails closed naming the status and the session is cancelled.

    Anti-coincidental-pass: exactly two PUTs of the same range, then the raise
    matching ``429`` and a trailing ``DELETE``. An unbounded retry never
    returns; a bound without the status check raises the wrong error; a
    give-up that skipped the cancel leaves no ``DELETE``.
    """
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "big.bin", bytes(2 * _FRAGMENT + 100))
    seen: list[httpx.Request] = []

    def always_throttled(index: int, request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "0"})

    client = _client(_session_handler(seen, fragment_status=always_throttled))
    with pytest.raises(SourceStoreRefusalError, match=r"write source.*imports/big\.bin.*429"):
        client.upload_source("vault_a", "imports/big.bin", source)

    puts = _fragment_puts(seen)
    assert len(puts) == 2
    assert puts[0].headers["content-range"] == puts[1].headers["content-range"]
    assert (seen[-1].method, str(seen[-1].url)) == ("DELETE", _SESSION_URL)


# --------------------------------------------------------------------------
# Graph client refusals: the shape a refusal carries upward
# --------------------------------------------------------------------------


def test_vsb_ds_086_a_refused_write_is_a_typed_non_retryable_refusal(tmp_path):
    """A store that declines the write on its merits refuses non-retryably,
    naming the operation, the target and the status it answered with.

    Anti-coincidental-pass: ``retryable`` is asserted False against a 403 while
    VSB-DS-087 asserts True against a 429 through the same call, so a
    classifier hardcoded either way fails one of the pair. The operation and
    target are asserted as fields rather than read out of the message, so a
    refusal that only formatted them into prose fails.
    """
    source = _delivered(tmp_path, "x.bin", b"payload")

    client = _client(lambda r: httpx.Response(403, text="permission withdrawn"))
    with pytest.raises(SourceStoreRefusalError) as excinfo:
        client.upload_source("vault_a", "imports/x.bin", source)

    exc = excinfo.value
    assert exc.retryable is False
    assert exc.status == 403
    assert exc.operation == "write source"
    assert exc.target == "vault_a/imports/x.bin"


def test_vsb_ds_087_throttling_past_the_single_retry_is_a_typed_transient_refusal(tmp_path):
    """A store still throttling after the one retry refuses *retryably*: the
    request was never judged, only deferred.

    Anti-coincidental-pass: the paired negative is VSB-DS-086, and the request
    count is asserted at two so a refusal raised before the retry (which would
    also report ``retryable``) fails.
    """
    source = _delivered(tmp_path, "x.bin", b"payload")
    seen: list[httpx.Request] = []

    def always_429(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(429, headers={"Retry-After": "0"})

    client = _client(always_429)
    with pytest.raises(SourceStoreRefusalError) as excinfo:
        client.upload_source("vault_a", "imports/x.bin", source)

    assert excinfo.value.retryable is True
    assert excinfo.value.status == 429
    assert len(seen) == 2


def test_vsb_ds_088_a_session_reply_without_an_upload_url_is_a_refusal_not_a_crash(
    tmp_path, monkeypatch
):
    """A store that answers the session request 2xx and names no ``uploadUrl``
    has refused to open a session, however it phrased that.

    Anti-coincidental-pass: the raised object is asserted *not* to be a
    ``KeyError``, which is what indexing the reply produces and what a caller
    has no way to interpret; ``status`` is asserted None because the store
    reported no error status, so a classifier reading one off the reply fails.
    Both shapes of unusable reply are driven -- a well-formed body missing the
    key, and a body that is not JSON at all -- because a handler catching only
    the KeyError passes the first while the second still crashes, and the two
    are indistinguishable from either case alone.
    """
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "big.bin", bytes(2 * _FRAGMENT + 100))

    unusable_replies = (
        httpx.Response(200, json={"expirationDateTime": "2099-01-01T00:00:00Z"}),
        httpx.Response(200, text="<html>not the reply the api documents</html>"),
    )
    for reply in unusable_replies:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request, _reply=reply) -> httpx.Response:
            seen.append(request)
            return _reply

        client = _client(handler)
        with pytest.raises(SourceStoreRefusalError) as excinfo:
            client.upload_source("vault_a", "imports/big.bin", source)

        exc = excinfo.value
        assert not isinstance(exc, KeyError)
        assert exc.retryable is False
        assert exc.status is None
        assert exc.operation == "write source"
        assert [r.method for r in seen] == ["POST"], (
            "no fragment may follow a session that never opened"
        )


def test_vsb_ds_089_an_expired_session_fragment_is_a_typed_transient_refusal(tmp_path, monkeypatch):
    """A fragment answered 404 says the session is gone -- expired by the store
    or interrupted -- which a fresh session can still satisfy, so the refusal
    is retryable and the dead session is still cancelled.

    Anti-coincidental-pass: VSB-DS-079 sends the same fragment a 500 and
    asserts non-retryable, so a classifier that called every fragment failure
    transient fails there. The trailing ``DELETE`` excludes a give-up that
    skipped the cancel because it had decided the session was already gone.
    """
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "big.bin", bytes(2 * _FRAGMENT + 100))
    seen: list[httpx.Request] = []

    def session_expired(index: int, request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="session not found")

    client = _client(_session_handler(seen, fragment_status=session_expired))
    with pytest.raises(SourceStoreRefusalError) as excinfo:
        client.upload_source("vault_a", "imports/big.bin", source)

    assert excinfo.value.retryable is True
    assert excinfo.value.status == 404
    assert (seen[-1].method, str(seen[-1].url)) == ("DELETE", _SESSION_URL)


def test_vsb_ds_090_session_gone_statuses_are_transient_only_inside_a_session(tmp_path):
    """A 404 against the item path says the item is not there, which retrying
    does not change; the same status on a session fragment says the session is
    gone, which a fresh one can still satisfy. The status alone does not decide
    it, so where it arrived has to.

    Anti-coincidental-pass: VSB-DS-089 sends the identical status *inside* a
    session and asserts the opposite classification. The pair is the only thing
    excluding a classifier that reads the session-gone statuses off the status
    code wherever they arrive -- which every other test in this file passes
    against, because none of them sends one outside a session.
    """
    source = _delivered(tmp_path, "x.bin", b"payload")

    client = _client(lambda r: httpx.Response(404, text="item not found"))
    with pytest.raises(SourceStoreRefusalError) as excinfo:
        client.upload_source("vault_a", "imports/x.bin", source)

    assert excinfo.value.retryable is False
    assert excinfo.value.status == 404


def test_vsb_ds_091_a_refused_fragment_on_its_merits_stays_non_retryable(tmp_path, monkeypatch):
    """The paired negative for VSB-DS-089: a fragment refused with a status that
    is not about the session's liveness is not made retryable by having arrived
    mid-session.

    Anti-coincidental-pass: an implementation that widened "in a session" to
    "retryable" passes VSB-DS-089 and fails here, which is the only place the
    two differ inside a session. VSB-DS-090 covers the mirror direction, a
    session-gone status arriving outside one.
    """
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "big.bin", bytes(2 * _FRAGMENT + 100))
    seen: list[httpx.Request] = []

    def refused(index: int, request: httpx.Request) -> httpx.Response:
        return httpx.Response(507, text="insufficient storage")

    client = _client(_session_handler(seen, fragment_status=refused))
    with pytest.raises(SourceStoreRefusalError) as excinfo:
        client.upload_source("vault_a", "imports/big.bin", source)

    assert excinfo.value.retryable is False
    assert excinfo.value.status == 507


@pytest.mark.parametrize("method", ["list_vault_ids", "_has_config", "read_config_bytes"])
def test_document_store_client_has_no_configuration_surface(method):
    assert not hasattr(SharePointGraphClient, method)


def _paged_listing(request, *, fail_second=False):
    assert request.url.host == "graph.microsoft.com"
    assert request.headers["Authorization"] == "Bearer tok"

    def page(name, size, folder=None, next_url=None):
        data = {"value": [{"name": name, "file": {}, "size": size}]}
        if folder:
            data["value"].append({"name": folder, "folder": {}})
        if next_url:
            data["@odata.nextLink"] = "https://graph.microsoft.com/" + next_url
        return httpx.Response(200, json=data)

    path = request.url.path
    if path.endswith("/vaults/v:/children"):
        return page("f1.md", 1, "imports", "second")
    if path.endswith("/imports:/children"):
        return page("a.pdf", 3, next_url="more")
    if path == "/more":
        return page("b.pdf", 4)
    if path == "/second":
        return httpx.Response(500) if fail_second else page("f2.md", 2, "late")
    assert path.endswith("/late:/children")
    return page("c.md", 5)


_PAGED_FILES = [
    {"path": "f1.md", "size": 1},
    {"path": "f2.md", "size": 2},
    {"path": "imports/a.pdf", "size": 3},
    {"path": "imports/b.pdf", "size": 4},
    {"path": "late/c.md", "size": 5},
]


def test_list_sources_follows_every_continuation_page():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return _paged_listing(request)

    assert _client(handler).list_sources("v") == _PAGED_FILES
    assert paths.count("/second") == paths.count("/more") == 1


@pytest.mark.parametrize(
    "case", ["host", "repeat", 404, 500, 302, "missing", "type", "empty", "fragment", "userinfo"]
)
def test_list_sources_refuses_a_listing_it_cannot_complete(case, monkeypatch):
    root = (
        f"https://graph.microsoft.com/v1.0/sites/{_SITE}/drives/{_DRIVE}/root:/vaults/v:/children"
    )
    next_page = "https://graph.microsoft.com/next"
    requests = []

    def handler(request):
        requests.append(str(request.url))
        assert request.url.host == "graph.microsoft.com"
        assert len(requests) <= 2, "listing followed a forbidden link"
        if len(requests) == 1:
            link = next_page
        elif case == 302:
            return httpx.Response(
                302, headers={"Location": "https://graph.microsoft.com/other"}, json={"value": []}
            )
        elif isinstance(case, int):
            return httpx.Response(case, json={"value": []})
        elif case == "missing":
            return httpx.Response(200, json={})
        else:
            link = {
                "host": "https://other.example/more",
                "repeat": root,
                "type": 5,
                "empty": "",
                "fragment": "https://graph.microsoft.com/x#f",
                "userinfo": "https://user@graph.microsoft.com/y",
            }[case]
        return httpx.Response(200, json={"value": [], "@odata.nextLink": link})

    client = _built_client(handler, monkeypatch)
    try:
        with pytest.raises(SourceStoreRefusalError):
            client.list_sources("v")
        assert requests == [root, next_page]
    finally:
        client.close()


@pytest.mark.parametrize("root", [True, False])
def test_list_sources_tolerates_an_absent_folder(root):
    def handler(request):
        if root or request.url.path.endswith("/imports:/children"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "value": [
                    {"name": "f1.md", "size": 1, "file": {}},
                    {"name": "imports", "folder": {}},
                ]
            },
        )

    assert _client(handler).list_sources("v") == ([] if root else _PAGED_FILES[:1])


@pytest.mark.parametrize(
    ("method", "operation"),
    [
        ("source_item", "stat source"),
        ("read_source_bytes", "read source"),
        ("hash_source_bytes", "hash source"),
        ("stream_source_bytes", "stream source"),
        ("open_source_bytes", "stream source"),
        ("source_download_url", "stat source"),
    ],
)
def test_graph_retained_read_routes_classify_connection_failures(method, operation):
    from sage.vault_source_document_store import SourceStoreRefusalError

    def unavailable(request):
        raise httpx.ConnectError("fixture connection dropped", request=request)

    client = _client(unavailable)
    with pytest.raises(SourceStoreRefusalError) as failure:
        result = getattr(client, method)("vault_a", "imports/x.md")
        if method == "stream_source_bytes":
            list(result)
    assert failure.value.operation == operation
    assert failure.value.retryable


@pytest.mark.parametrize(
    ("header", "delay"),
    [
        ("1.5", 1.5),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 5.0),
        ("Wed, 21 Oct 2015 07:27:00 GMT", 0.0),
        ("temporarily unavailable", 0.0),
        ("NaN", 0.0),
        ("90", None),
        pytest.param("9" * 400, None, id="oversized-delay"),
        ("Wed, 21 Oct 2015 07:29:00 GMT", None),
    ],
)
def test_graph_retry_delay_respects_dates_and_declines_long_inline_waits(
    monkeypatch, header, delay
):
    from datetime import datetime, timezone

    from sage import vault_source_document_store
    from sage.vault_source_document_store import SourceStoreRefusalError

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz):
            assert tz == timezone.utc
            return cls(2015, 10, 21, 7, 27, 55, tzinfo=tz)

    monkeypatch.setattr(vault_source_document_store, "datetime", FixtureClock, raising=False)
    slept = []
    requests = []

    def answer(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, headers={"Retry-After": header})
        return httpx.Response(200, json={"file": {}})

    client = _client(answer, sleep=slept.append)
    if delay is None:
        with pytest.raises(SourceStoreRefusalError) as failure:
            client.source_item("vault_a", "imports/x.md")
        assert failure.value.status == 503 and failure.value.retryable
        assert len(requests) == 1 and not slept
    else:
        assert client.source_item("vault_a", "imports/x.md") == {"file": {}}
        assert len(requests) == 2 and slept == [delay]


@pytest.mark.parametrize(
    "fault", ["root", "child", "continuation", "missing_time", "bad_size", None]
)
def test_audit_requires_complete_file_metadata(fault):
    def handler(request):
        path = request.url.path
        if path.endswith("/v:/children"):
            if fault == "root":
                return httpx.Response(404)
            return httpx.Response(200, json={"value": [{"name": "nest", "folder": {}}]})
        if path.endswith("/nest:/children"):
            if fault == "child":
                return httpx.Response(404)
            return httpx.Response(
                200, json={"value": [], "@odata.nextLink": "https://graph.microsoft.com/page"}
            )
        assert path == "/page"
        if fault == "continuation":
            return httpx.Response(503)
        item = {
            "name": "x.md",
            "file": {},
            "size": 3,
            "lastModifiedDateTime": "2026-12-27T12:00:00Z",
        }
        if fault == "missing_time":
            del item["lastModifiedDateTime"]
        if fault == "bad_size":
            item["size"] = -1
        return httpx.Response(200, json={"value": [item]})

    client = _client(handler)
    if fault:
        with pytest.raises(SourceStoreRefusalError):
            client.list_sources("v", strict=True)
    else:
        assert client.list_sources("v", strict=True) == [
            {"path": "nest/x.md", "size": 3, "modified_at": "2026-12-27T12:00:00Z"}
        ]


@pytest.mark.parametrize("status", [204, 412])
def test_recycle_only_the_uploaded_item(tmp_path, status):
    path = tmp_path / "x.md"
    path.write_bytes(b"abc")
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "PUT":
            return httpx.Response(201, json={"id": "id", "eTag": '"version"'})
        assert request.method == "DELETE"
        assert request.headers["If-Match"] == '"version"'
        assert request.url.path.endswith("/root:/vaults/v/imports/x.md")
        return httpx.Response(status)

    client = _client(handler)
    created = []
    assert client.upload_source("v", "imports/x.md", path, new=True, created=created.append)
    [version] = created
    if status == 412:
        with pytest.raises(SourceStoreRefusalError):
            client.recycle_source("v", "imports/x.md", version)
    else:
        client.recycle_source("v", "imports/x.md", version)
    assert calls == ["PUT", "DELETE"]


@pytest.mark.parametrize("status", [201, 200, 0])
def test_creation_receipt_comes_only_from_session_commit(tmp_path, monkeypatch, status):
    _small_thresholds(monkeypatch)
    source = _delivered(tmp_path, "large.bin", b"x" * (_FRAGMENT + 1))
    requests = []

    def answer(index, request):
        if index == 0:
            return httpx.Response(202, json={"eTag": '"intermediate"'})
        if not status:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(status, json={"eTag": '"final"'})

    client = _client(_session_handler(requests, fragment_status=answer))
    created = []
    if not status:
        with pytest.raises(SourceStoreRefusalError):
            client.upload_source("v", "imports/large.bin", source, new=True, created=created.append)
    else:
        assert client.upload_source(
            "v", "imports/large.bin", source, new=True, created=created.append
        )
    assert len(_fragment_puts(requests)) == 2
    assert created == (['"final"'] if status == 201 else [])


@pytest.mark.parametrize("status", [206, 408, 500])
def test_strict_listing_requires_a_complete_read(status):
    client = _client(lambda request: httpx.Response(status, json={"value": []}))
    with pytest.raises(SourceStoreRefusalError) as caught:
        client.list_sources("v", strict=True)
    assert caught.value.status == status
    assert caught.value.retryable == (status != 206)


@pytest.mark.parametrize("count", [1, 2, 3, -1, "2"])
def test_strict_folder_count_matches_all_immediate_children(count):
    def handler(request):
        if request.url.path.endswith("/v:/children"):
            return httpx.Response(
                200, json={"value": [{"name": "inside", "folder": {"childCount": count}}]}
            )
        page = {
            "value": [
                {
                    "name": "b.md" if request.url.path == "/next" else "a.md",
                    "file": {},
                    "size": 1,
                    "lastModifiedDateTime": "2026-12-27T12:00:00Z",
                }
            ]
        }
        if request.url.path != "/next":
            page["@odata.nextLink"] = "https://graph.microsoft.com/next"
        return httpx.Response(200, json=page)

    client = _client(handler)
    if count == 2:
        assert len(client.list_sources("v", strict=True)) == 2
    else:
        with pytest.raises(SourceStoreRefusalError):
            client.list_sources("v", strict=True)
    assert len(client.list_sources("v")) == 2


@pytest.mark.parametrize("kind", ["root", "same", "folded", "id", "nested"])
def test_strict_inventory_rejects_duplicate_children(kind):
    def entry(name, item_id):
        return {
            "name": name,
            "id": item_id,
            "file": {},
            "size": 4,
            "lastModifiedDateTime": "2026-12-27T12:00:00Z",
        }

    def respond(request):
        path = request.url.path
        if path.endswith("/v:/children") and kind != "root":
            folder = {"name": "docs", "folder": {"childCount": 2}, "id": "folder"}
            return httpx.Response(200, json={"value": [folder]})
        if path.endswith("/children"):
            return httpx.Response(
                200,
                json={
                    "value": [entry("x.md", "item")],
                    "@odata.nextLink": "https://graph.microsoft.com/next",
                },
            )
        assert path == "/next"
        name = "y.md" if kind in {"id", "nested"} else "X.MD" if kind == "folded" else "x.md"
        item_id = "folder" if kind == "nested" else "second" if kind == "folded" else "item"
        return httpx.Response(200, json={"value": [entry(name, item_id)]})

    client = _client(respond)
    with pytest.raises(SourceStoreRefusalError):
        client.list_sources("v", strict=True)
    assert len(client.list_sources("v")) == 2


@pytest.mark.parametrize("response", [206, 202])
def test_partial_metadata_is_not_a_version_confirmation(response):
    client = _client(lambda request: httpx.Response(response, json={"eTag": '"untrusted"'}))
    with pytest.raises(SourceStoreRefusalError):
        client.source_item("v", "imports/x.md")


@pytest.mark.parametrize("problem", ["bad_name", "bad_id", "bad_facet", "bad_etag"])
def test_strict_inventory_validates_child_shape(problem):
    entry = {
        "name": "x.md",
        "id": "item",
        "eTag": '"v"',
        "file": {},
        "size": 2,
        "lastModifiedDateTime": "2026-12-27T12:00:00Z",
    }
    if problem == "bad_name":
        entry["name"] = r"x\y.md"
    if problem == "bad_id":
        entry["id"] = ""
    if problem == "bad_facet":
        entry["file"] = None
    if problem == "bad_etag":
        entry["eTag"] = "*"
    client = _client(lambda request: httpx.Response(200, json={"value": [entry]}))
    with pytest.raises(SourceStoreRefusalError):
        client.list_sources("v", strict=True)
