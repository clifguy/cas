"""Two retentions that overlap both keep their file, and what is kept is what was hashed."""

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

import sage.mcp_init as mcp_init
import sage.vault_source_binding as binding_module
import sage.vault_source_document_store as graph_module
from sage.config import StackDocumentStoreConfig
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.source_adapters.structured_data_adapter import StructuredDataAdapter
from sage.vault_source_binding import (
    DocumentStoreVaultSourceStore,
    FilesystemVaultSourceStore,
    hash_file,
)
from sage.vault_source_document_store import (
    _UPLOAD_FRAGMENT_QUANTUM,
    SharePointGraphClient,
    SourceStoreRefusalError,
)
from tests.helpers.writer_schedules import Seam, assert_refused, outcome

LIMIT = 10
WRITTEN = 1_000_000_000


def token(body):
    return hashlib.sha256(body).hexdigest()[:8]


class Library:
    """A document library. ``condition`` says what it makes of a create-only write."""

    def __init__(self, condition="honoured"):
        self.items, self.condition = {}, condition
        self.sessions, self.before_put, self.rewrite = {}, lambda: None, lambda body: body
        self.conditions = []
        self.lock = threading.Lock()

    def _store(self, path, behavior, body):
        with self.lock:
            if behavior == "fail" and self.condition == "honoured" and path in self.items:
                return httpx.Response(409, json={"error": {"code": "nameAlreadyExists"}})
            self.items[path] = self.rewrite(body)
        return httpx.Response(201, json={})

    def __call__(self, request):
        if request.url.host == "upload.example":
            path, behavior, held = self.sessions[request.url.path]
            if request.method == "DELETE":
                return httpx.Response(204)
            held.append(request.read())
            sent, _, size = request.headers["content-range"].removeprefix("bytes ").partition("/")
            if int(sent.split("-")[1]) + 1 < int(size):
                return httpx.Response(202, json={})
            self.before_put()
            return self._store(path, behavior, b"".join(held))
        raw = request.url.raw_path.decode().split("?")[0].split("root:/", 1)[1]
        path, _, verb = raw.partition(":/")
        path = unquote(path).removeprefix("vaults/v/")
        if request.method in ("PUT", "POST"):
            if request.method == "PUT":
                behavior = request.url.params.get("@microsoft.graph.conflictBehavior", "replace")
            else:
                behavior = json.loads(request.read())["item"]["@microsoft.graph.conflictBehavior"]
            self.conditions.append(behavior)
            if behavior == "fail" and self.condition == "unknown":
                return httpx.Response(400, json={"error": {"code": "invalidRequest"}})
            if request.method == "POST":
                url = f"/{len(self.sessions)}"
                self.sessions[url] = (path, behavior, [])
                return httpx.Response(200, json={"uploadUrl": f"https://upload.example{url}"})
            body = request.read()
            self.before_put()
            return self._store(path, behavior, body)
        with self.lock:
            if path not in self.items:
                return httpx.Response(404)
            body = self.items[path]
        if verb == "content":
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={"size": len(body)})

    def binding(self):
        client = SharePointGraphClient(
            site_id="s",
            drive_id="d",
            root_path="vaults",
            token_provider=lambda: "t",
            http_client=httpx.Client(transport=httpx.MockTransport(self)),
            sleep=lambda s: None,
        )
        return DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=client)


def deliver(tmp_path, body, name="x.md"):
    source = tmp_path / token(body) / name
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(body)
    return source


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    return root


def kept(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_name_taken_during_a_copy_is_not_replaced(root, tmp_path, monkeypatch):
    store = FilesystemVaultSourceStore(tmp_path)
    first, second = deliver(tmp_path, b"first"), deliver(tmp_path, b"second")
    copy, landed = binding_module.shutil.copystat, []

    def overtaken(*args, **kwargs):
        copy(*args, **kwargs)
        if not landed:
            landed.append("claimed")
            landed.append(store.retain_source("v", root, second))

    monkeypatch.setattr(binding_module.shutil, "copystat", overtaken)
    held = store.retain_source("v", root, first)
    assert landed[1] == "imports/x.md"
    assert held == f"imports/x_{token(b'first')}.md"
    assert kept(root) == {landed[1]: b"second", held: b"first"}


def without_links(monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(binding_module.os, "link", unsupported)


@pytest.mark.parametrize("other", [b"whole file", b"whole", b""], ids=["same", "start", "empty"])
def test_a_name_still_being_filled_is_not_taken_for_a_kept_copy(other, root, tmp_path, monkeypatch):
    without_links(monkeypatch)
    store = FilesystemVaultSourceStore(tmp_path)
    replace, paths = os.replace, []

    def overlapped(staged, dest):
        if not paths:
            paths.append("claimed")
            paths.append(store.retain_source("v", root, deliver(tmp_path, other)))
        replace(staged, dest)

    monkeypatch.setattr(binding_module.os, "replace", overlapped)
    held = store.retain_source("v", root, deliver(tmp_path, b"whole file"))
    assert held != paths[1]
    assert kept(root) == {held: b"whole file", paths[1]: other}


def test_a_name_that_could_not_be_filled_is_given_back(root, tmp_path, monkeypatch):
    without_links(monkeypatch)

    def failing(*args):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(binding_module.os, "replace", failing)
    with pytest.raises(OSError, match="Input/output"):
        FilesystemVaultSourceStore(tmp_path).retain_source("v", root, deliver(tmp_path, b"x"))
    assert kept(root) == {}


@pytest.mark.parametrize("links", [True, False])
def test_many_overlapping_copies_of_one_name_all_stay(links, root, tmp_path, monkeypatch):
    if not links:
        without_links(monkeypatch)
    store = FilesystemVaultSourceStore(tmp_path)
    bodies = [f"body {i}".encode() * 4000 for i in range(24)]
    sources = [deliver(tmp_path, body) for body in bodies]
    for source in sources:
        os.utime(source, (WRITTEN, WRITTEN))
    start = threading.Barrier(len(bodies))

    def retain(source):
        start.wait(LIMIT)
        return store.retain_source("v", root, source, hash_file(source))

    with ThreadPoolExecutor(len(bodies)) as pool:
        paths = list(pool.map(retain, sources))
    assert kept(root) == dict(zip(paths, bodies, strict=True))
    assert {(root / path).stat().st_mtime for path in paths} == {WRITTEN}


def test_an_occupied_hashed_name_is_not_replaced(root, tmp_path):
    store = FilesystemVaultSourceStore(tmp_path)
    (root / "imports").mkdir()
    (root / "imports/x.md").write_bytes(b"another")
    altered = root / f"imports/x_{token(b'new')}.md"
    altered.write_bytes(b"altered")
    path = store.retain_source("v", root, deliver(tmp_path, b"new"))
    assert path == f"imports/x_{token(b'new')}_2.md"
    assert altered.read_bytes() == b"altered"


@pytest.mark.parametrize("binding", ["filesystem", "document store"])
def test_a_source_is_refused_once_every_name_is_taken(binding, root, tmp_path):
    source = deliver(tmp_path, b"new")
    hashed = f"imports/x_{token(b'new')}"
    names = ["imports/x.md", f"{hashed}.md", *(f"{hashed}_{n}.md" for n in range(2, 10))]
    library = Library()
    (root / "imports").mkdir()
    for name in names:
        library.items[name] = b"another"
        (root / name).write_bytes(b"another")
    store = FilesystemVaultSourceStore(tmp_path)
    with pytest.raises(binding_module.VaultRootEscapeError, match="every name"):
        (store if binding == "filesystem" else library.binding()).retain_source("v", root, source)
    assert kept(root) == library.items == dict.fromkeys(names, b"another")


def test_a_source_that_changed_since_its_hash_is_not_kept(root, tmp_path):
    source = deliver(tmp_path, b"old")
    hashed = hash_file(source)
    source.write_bytes(b"new")
    with pytest.raises(binding_module.SourceChangedError):
        FilesystemVaultSourceStore(tmp_path).retain_source("v", root, source, hashed)
    assert kept(root) == {}


SIZES = {"single": 10, "session": _UPLOAD_FRAGMENT_QUANTUM * 2}


@pytest.fixture(params=SIZES)
def size(request, monkeypatch):
    monkeypatch.setattr(graph_module, "_UPLOAD_SESSION_THRESHOLD_BYTES", _UPLOAD_FRAGMENT_QUANTUM)
    monkeypatch.setattr(graph_module, "_UPLOAD_FRAGMENT_BYTES", _UPLOAD_FRAGMENT_QUANTUM)
    return SIZES[request.param]


def test_a_name_another_process_took_is_not_replaced(size, root, tmp_path):
    library = Library()
    ours = b"o" * size
    library.before_put = lambda: library.items.setdefault("imports/x.md", b"theirs")
    path = library.binding().retain_source("v", root, deliver(tmp_path, ours))
    assert path == f"imports/x_{token(ours)}.md"
    assert library.items == {"imports/x.md": b"theirs", path: ours}


@pytest.mark.parametrize("condition", ["honoured", "ignored", "unknown"])
def test_overlapping_uploads_of_one_name_both_stay(condition, size, root, tmp_path):
    """The second call arrives while the first one's bytes are on their way."""
    library = Library(condition)
    first, second = b"1" * size, b"2" * size
    later = deliver(tmp_path, second)

    with ThreadPoolExecutor(1) as pool:
        started = []

        def overlap():
            if not started:
                started.append(
                    pool.submit(lambda: library.binding().retain_source("v", root, later))
                )
                # It ends here only when nothing makes it wait.
                wait(started, timeout=0.3)

        library.before_put = overlap
        paths = [library.binding().retain_source("v", root, deliver(tmp_path, first))]
        paths.append(started[0].result(LIMIT))
    assert library.items == dict(zip(paths, [first, second], strict=True))


def test_a_new_source_does_not_overlap_a_restore_of_that_name(size, root, tmp_path):
    """The restore replaces what has the name, so nothing may arrive under it meanwhile."""
    library = Library("ignored")
    restored, later = b"1" * size, deliver(tmp_path, b"2" * size)

    with ThreadPoolExecutor(1) as pool:
        started = []

        def overlap():
            if not started:
                started.append(
                    pool.submit(lambda: library.binding().retain_source("v", root, later))
                )
                wait(started, timeout=0.3)

        library.before_put = overlap
        library.binding().write_source("v", root, "imports/x.md", deliver(tmp_path, restored))
        path = started[0].result(LIMIT)
    assert library.items == {"imports/x.md": restored, path: b"2" * size}


def test_names_that_differ_only_in_case_wait_for_each_other():
    """A document library takes them for one name."""
    entered = threading.Event()

    def other():
        with binding_module._holding_name("v", "imports/x.md"):
            entered.set()

    thread = threading.Thread(target=other)
    with binding_module._holding_name("v", "imports/X.md"):
        thread.start()
        assert not entered.wait(0.2)
    thread.join(LIMIT)
    assert entered.is_set()


def test_a_condition_the_store_does_not_know_does_not_stop_an_upload(size, root, tmp_path):
    library = Library("unknown")
    path = library.binding().retain_source("v", root, deliver(tmp_path, b"o" * size))
    assert library.items == {path: b"o" * size}
    assert library.conditions == ["fail", "replace"]


def test_a_name_taken_while_the_store_refuses_the_condition_is_not_replaced(size, root, tmp_path):
    """The store does not take the condition, so only a second look finds the other file."""
    library, answer = Library("unknown"), Library.__call__

    def taken_meanwhile(request):
        response = answer(library, request)
        if response.status_code == 400:
            library.items.setdefault("imports/x.md", b"theirs")
        return response

    client = library.binding()._get_client()
    client._http = httpx.Client(transport=httpx.MockTransport(taken_meanwhile))
    ours = b"o" * size
    path = DocumentStoreVaultSourceStore(StackDocumentStoreConfig(), client=client).retain_source(
        "v", root, deliver(tmp_path, ours)
    )
    assert path == f"imports/x_{token(ours)}.md"
    assert library.items == {"imports/x.md": b"theirs", path: ours}


def test_an_upload_refused_for_another_reason_is_still_refused(size, root, tmp_path):
    library = Library()
    library.before_put = lambda: None
    library._store = lambda *args: httpx.Response(409, json={})
    with pytest.raises(SourceStoreRefusalError) as failure:
        library.binding().retain_source("v", root, deliver(tmp_path, b"o" * size))
    assert failure.value.status == 409


def test_a_copy_the_store_rewrote_is_not_replaced(root, tmp_path):
    library = Library()
    stamps = iter(range(9))
    library.rewrite = lambda body: body + b" stamp %d" % next(stamps)
    source = deliver(tmp_path, b"office", name="x.csv")
    paths = [library.binding().retain_source("v", root, source) for _ in range(4)]
    assert len(set(paths)) == 4
    assert [library.items[p] for p in paths] == [b"office stamp %d" % i for i in range(4)]


@pytest.mark.parametrize(
    "where", ["outside", "in the vault", "in the vault, by its full path", "a link into the vault"]
)
async def test_a_source_rewritten_while_it_is_ingested_is_refused(
    where, ingestion_service, tmp_vault_dir, tmp_path, monkeypatch
):
    sources = tmp_vault_dir / "sources"
    if where == "outside":
        (tmp_path / "x.md").write_text("# old")
        source, request = tmp_path / "x.md", str(tmp_path / "x.md")
    else:
        sources.mkdir(exist_ok=True)
        (sources / "x.md").write_text("# old")
        source, request = sources / "x.md", "x.md"
        if where.endswith("full path"):
            request = str(source)
        elif where.startswith("a link"):
            (tmp_path / "link.md").symlink_to(source)
            request = str(tmp_path / "link.md")
    before = kept(sources) if sources.exists() else {}
    old, new = hash_file(source), "# new\n\nbody"
    call = ingestion_service.ingest(IngestRequest(source=request, source_type=SourceType.MARKDOWN))
    if where == "outside":
        seam = Seam(monkeypatch, ingestion_service._store, "find_documents_by_hashes")
        async with seam.holding(call) as task:
            source.write_text(new)
        result = await outcome(task)
    else:
        # On this path nothing is copied: the file is hashed, then projected.
        real = binding_module.hash_file

        def hash_then_rewrite(path):
            digest = real(path)
            source.write_text(new)
            return digest

        monkeypatch.setattr(binding_module, "hash_file", hash_then_rewrite)
        result = await outcome(call)
        before = {name: new.encode() for name in before}
    found = "sha256:" + hashlib.sha256(new.encode()).hexdigest()
    assert_refused(
        result,
        "source_digest_mismatch",
        400,
        source=request,
        declared_sha256=old,
        delivered_sha256=found,
    )
    assert "changed while" in result.message
    assert await ingestion_service._store.list_all_documents() == []
    assert kept(sources) == before


async def test_a_copy_the_library_rewrites_is_not_taken_for_a_changed_source(
    ingestion_service, tmp_vault_dir, monkeypatch
):
    """The source has the path of its copy, but the copy that is read is the library's."""
    library = Library()
    library.rewrite = lambda body: body + b" stamp"
    monkeypatch.setattr(
        mcp_init, "resolve_stack_vault_source_store", lambda config: library.binding()
    )
    ingestion_service._adapters[SourceType.STRUCTURED_DATA] = StructuredDataAdapter()
    source = tmp_vault_dir / "sources/imports/x.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("name\nold")
    result = await ingestion_service.ingest(
        IngestRequest(source=str(source), source_type=SourceType.STRUCTURED_DATA)
    )
    assert result.document.source_path == "imports/x.csv"
    assert result.document.stored_content_hash != hash_file(source)
    assert result.document.source_content_hash == hash_file(source)


def test_failed_claim_cleanup_preserves_the_original_error(root, tmp_path, monkeypatch, caplog):
    without_links(monkeypatch)
    dest = root / "imports/x.md"
    error = OSError("replace failed")
    unlink = Path.unlink

    def fail_replace(*args):
        raise error

    def fail_unlink(path, *args, **kwargs):
        if path == dest:
            raise OSError("could not release claim")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(OSError) as caught:
        FilesystemVaultSourceStore(tmp_path).retain_source("v", root, deliver(tmp_path, b"x"))
    assert caught.value is error
    assert "could not release claim" in caplog.text
    assert list(kept(root)) == ["imports/x.md"]


def test_failed_exclusive_open_does_not_release_another_writers_name(root, tmp_path, monkeypatch):
    without_links(monkeypatch)
    dest = root / "imports/x.md"
    original = Path.open
    occupied = []

    def open_after_rival(path, *args, **kwargs):
        if path == dest and args == ("xb",) and not occupied:
            occupied.append(path)
            with original(path, "xb") as rival:
                rival.write(b"rival")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_after_rival)
    store = FilesystemVaultSourceStore(tmp_path)
    path = store.retain_source("v", root, deliver(tmp_path, b"mine"))
    assert occupied == [dest]
    assert path != "imports/x.md"
    assert kept(root) == {"imports/x.md": b"rival", path: b"mine"}
