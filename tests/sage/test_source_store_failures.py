"""Every way the document store can fail a request reaches the caller typed."""

import http.server
from urllib.parse import unquote

import httpx
import pytest

from sage.api.errors import VaultSourceStoreUnavailableError
from sage.config import StackDocumentStoreConfig
from sage.models.enums import SourceType
from sage.models.schemas import IngestRequest
from sage.services.vault_source_errors import wrap_vault_source_store
from sage.vault_source_binding import DocumentStoreVaultSourceStore
from sage.vault_source_document_store import (
    _UPLOAD_FRAGMENT_QUANTUM,
    SharePointGraphClient,
    SourceStoreRefusalError,
    build_sharepoint_graph_client,
)
from tests.deploy._stub_server import serve_threaded

SESSION = "https://upload.sharepoint.example/session"


def graph(handler, sleep=lambda s: None):
    return SharePointGraphClient(
        site_id="s",
        drive_id="d",
        root_path="vaults",
        token_provider=lambda: "t",
        http_client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
        sleep=sleep,
    )


def _upload(client, tmp_path, size):
    source = tmp_path / "delivered"
    source.write_bytes(b"x" * size)
    client.upload_source("v", "imports/x.md", source)


READS = {
    "metadata": lambda c, t: c.source_item("v", "imports/x.md"),
    "whole file": lambda c, t: c.read_source_bytes("v", "imports/x.md"),
    "hash": lambda c, t: c.hash_source_bytes("v", "imports/x.md"),
    "stream": lambda c, t: list(c.stream_source_bytes("v", "imports/x.md")),
    "download url": lambda c, t: c.source_download_url("v", "imports/x.md"),
}
UPLOADS = {
    "single upload": lambda c, t: _upload(c, t, 1),
    "session upload": lambda c, t: _upload(c, t, 2 * _UPLOAD_FRAGMENT_QUANTUM),
}
CONTENT = ["whole file", "hash", "stream"]
OPERATIONS = READS | UPLOADS


@pytest.fixture(autouse=True)
def small_fragments(monkeypatch):
    import sage.vault_source_document_store as module

    monkeypatch.setattr(module, "_UPLOAD_SESSION_THRESHOLD_BYTES", _UPLOAD_FRAGMENT_QUANTUM)
    monkeypatch.setattr(module, "_UPLOAD_FRAGMENT_BYTES", _UPLOAD_FRAGMENT_QUANTUM)


def retryable(operation, client, tmp_path):
    with pytest.raises(SourceStoreRefusalError) as failure:
        operation(client, tmp_path)
    assert failure.value.retryable
    return failure.value


@pytest.mark.parametrize("name", OPERATIONS)
@pytest.mark.parametrize(
    "fault", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError]
)
def test_a_failed_connection_is_retryable(name, fault, tmp_path):
    def handler(request):
        raise fault("dropped", request=request)

    retryable(OPERATIONS[name], graph(handler), tmp_path)


def test_a_failed_fragment_cancels_its_session(tmp_path):
    sent = []

    def handler(request):
        sent.append((request.method, str(request.url).startswith(SESSION)))
        if request.method == "POST":
            return httpx.Response(200, json={"uploadUrl": SESSION})
        if request.method == "PUT":
            raise httpx.ReadError("dropped", request=request)
        return httpx.Response(204)

    failure = retryable(UPLOADS["session upload"], graph(handler), tmp_path)
    assert sent == [("POST", False), ("PUT", True), ("DELETE", True)]
    assert failure.operation == "write source"


def test_a_failed_upload_does_not_say_that_nothing_was_written(tmp_path):
    def handler(request):
        raise httpx.ReadError("dropped", request=request)

    binding = DocumentStoreVaultSourceStore(
        StackDocumentStoreConfig(site_id="s", drive_id="d"), client=graph(handler)
    )
    (tmp_path / "f").write_bytes(b"x")
    with pytest.raises(VaultSourceStoreUnavailableError) as failure:
        wrap_vault_source_store(binding).write_source("v", tmp_path, "imports/x.md", tmp_path / "f")
    text = f"{failure.value} {failure.value.__cause__}".lower()
    assert "nothing" not in text and "not written" not in text


@pytest.fixture
def short_reply():
    """A real server whose reply ends before the length it declared."""

    class Short(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"part")

        def log_message(self, *args):
            pass

    with serve_threaded(lambda base_url: Short) as base_url:
        yield base_url


@pytest.mark.parametrize("name", READS)
def test_a_body_shorter_than_declared_is_retryable(name, short_reply, monkeypatch, tmp_path):
    import sage.vault_source_document_store as module

    monkeypatch.setattr(module, "_GRAPH_BASE", short_reply)
    client = SharePointGraphClient(
        site_id="s",
        drive_id="d",
        root_path="",
        token_provider=lambda: "t",
        http_client=httpx.Client(timeout=5, trust_env=False),
    )
    failure = retryable(READS[name], client, tmp_path)
    assert isinstance(failure.__cause__, httpx.RemoteProtocolError)
    client.close()


@pytest.mark.parametrize("name", OPERATIONS)
def test_a_failed_credential_request_is_retryable(name, monkeypatch, tmp_path):
    from azure.core.exceptions import ClientAuthenticationError

    class Refusing:
        def get_token(self, scope):
            raise ClientAuthenticationError("no identity")

    monkeypatch.setattr("azure.identity.DefaultAzureCredential", Refusing)
    client = build_sharepoint_graph_client(StackDocumentStoreConfig(site_id="s", drive_id="d"))
    retryable(OPERATIONS[name], client, tmp_path)


@pytest.mark.parametrize("name", ["metadata", "download url"])
@pytest.mark.parametrize("body", [b"[]", b"null", b'"x"', b"", b"\xff\xfe<html>"])
def test_metadata_that_is_not_an_object_is_retryable(name, body, tmp_path):
    retryable(READS[name], graph(lambda r: httpx.Response(200, content=body)), tmp_path)


@pytest.mark.parametrize("item", [{}, {"size": None}, {"size": "7"}, {"size": True}])
def test_an_item_without_a_size_is_retryable(item, tmp_path):
    binding = DocumentStoreVaultSourceStore(
        StackDocumentStoreConfig(site_id="s", drive_id="d"),
        client=graph(lambda r: httpx.Response(200, json=item)),
    )
    with pytest.raises(SourceStoreRefusalError) as failure:
        binding.source_size("v", tmp_path, "imports/x.md")
    assert failure.value.retryable


@pytest.mark.parametrize("name", OPERATIONS)
@pytest.mark.parametrize("header", ["11", "3600", "inf", "Wed, 21 Oct 2099 07:28:00 GMT"])
def test_a_long_wait_is_left_to_the_caller(name, header, tmp_path):
    slept, requests = [], []

    def handler(request):
        requests.append(request)
        return httpx.Response(503, headers={"Retry-After": header})

    retryable(OPERATIONS[name], graph(handler, slept.append), tmp_path)
    assert (slept, len(requests)) == ([], 1)


def test_a_long_wait_on_a_fragment_is_left_to_the_caller(tmp_path):
    slept = []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"uploadUrl": SESSION})
        return httpx.Response(429, headers={"Retry-After": "3600"})

    retryable(UPLOADS["session upload"], graph(handler, slept.append), tmp_path)
    assert slept == []


@pytest.mark.parametrize("name", OPERATIONS)
@pytest.mark.parametrize("header", ["10", "soon", "Wed, 21 Oct 2015 07:28:00 GMT"])
def test_a_short_wait_is_slept_through(name, header, tmp_path):
    slept = []
    retryable(
        OPERATIONS[name],
        graph(lambda r: httpx.Response(503, headers={"Retry-After": header}), slept.append),
        tmp_path,
    )
    assert slept == [10.0 if header == "10" else 0.0]


@pytest.mark.parametrize("name", CONTENT)
@pytest.mark.parametrize("status", [201, 204, 206, 302, 304])
def test_a_content_reply_other_than_200_is_not_the_file(name, status, tmp_path):
    body = b"" if status in (204, 304) else b"part"
    client = graph(lambda r: httpx.Response(status, content=body))
    assert retryable(READS[name], client, tmp_path).status == status


@pytest.mark.parametrize("name", READS)
@pytest.mark.parametrize("status", [408, 500, 502, 504, 507, 509])
def test_a_store_fault_on_a_read_is_retryable(name, status, tmp_path):
    slept, requests = [], []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, headers={"Retry-After": "1"})

    failure = retryable(READS[name], graph(handler, slept.append), tmp_path)
    assert failure.status == status
    assert (slept, len(requests)) == ([], 1)


@pytest.mark.parametrize(
    ("name", "status"),
    [
        (name, status)
        for name in READS
        for status in (400, 401, 403, 404, 409, 410, 416, 423)
        # A metadata read answered 404 is how the store says an item is absent.
        if status != 404 or name in CONTENT
    ],
)
def test_a_client_fault_on_a_read_keeps_its_refusal(name, status, tmp_path):
    with pytest.raises(SourceStoreRefusalError) as failure:
        READS[name](graph(lambda r: httpx.Response(status)), tmp_path)
    assert (failure.value.status, failure.value.retryable) == (status, False)


@pytest.mark.parametrize("name", UPLOADS)
@pytest.mark.parametrize("status", [408, 500, 507])
def test_a_store_fault_on_an_upload_keeps_its_refusal(name, status, tmp_path):
    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"uploadUrl": SESSION})
        return httpx.Response(status if request.method == "PUT" else 204)

    with pytest.raises(SourceStoreRefusalError) as failure:
        UPLOADS[name](graph(handler), tmp_path)
    assert (failure.value.status, failure.value.retryable) == (status, False)


@pytest.mark.parametrize("name", CONTENT)
def test_a_redirect_that_leads_to_the_file_is_followed(name, tmp_path):
    def handler(request):
        if request.url.host == "graph.microsoft.com":
            return httpx.Response(302, headers={"Location": "https://blob.example/x"})
        return httpx.Response(200, content=b"whole")

    assert READS[name](graph(handler), tmp_path)


class Library:
    """A store that keeps each item under the path it decodes from the request."""

    def __init__(self):
        self.items = {}
        self.partial = False

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode().split("?")[0].split("root:/", 1)[1])
        content = path.endswith(":/content")
        path = path.removesuffix(":/content").removesuffix(":/createUploadSession")
        if request.method == "PUT":
            self.items[path] = request.read()
            return httpx.Response(201, json={})
        if path not in self.items:
            return httpx.Response(404)
        if content and self.partial:
            return httpx.Response(206, content=self.items[path][:4])
        if content:
            return httpx.Response(200, content=self.items[path])
        return httpx.Response(200, json={"size": len(self.items[path])})

    def binding(self):
        config = StackDocumentStoreConfig(site_id="s", drive_id="d")
        return DocumentStoreVaultSourceStore(config, client=graph(self))


NAMES = ["Issue #3.md", "a%20b.md", "100% done.md", "Résumé ٣.md", "a+b.md", "plain.md"]


@pytest.mark.parametrize("name", NAMES)
def test_a_name_is_kept_as_recorded(name, tmp_path):
    library = Library()
    store = library.binding()
    (tmp_path / name).write_bytes(b"body")
    recorded = store.retain_source("v", tmp_path, tmp_path / name)
    assert recorded == f"imports/{name}"
    assert library.items == {f"vaults/v/{recorded}": b"body"}
    assert store.source_exists("v", tmp_path, recorded)
    assert store.read_source("v", tmp_path, recorded) == b"body"
    assert store.retain_source("v", tmp_path, tmp_path / name) == recorded


@pytest.mark.parametrize(
    ("name", "wire"),
    [
        ("Issue #3.md", b"Issue%20%233.md"),
        ("a%20b.md", b"a%2520b.md"),
        ("100% done.md", b"100%25%20done.md"),
    ],
)
def test_a_name_is_escaped_on_the_wire(name, wire, tmp_path):
    seen = []
    (tmp_path / "f").write_bytes(b"x")
    client = graph(lambda r: (seen.append(r.url.raw_path), httpx.Response(201, json={}))[1])
    client.upload_source("v", f"imports/{name}", tmp_path / "f")
    assert seen[0].endswith(b"/imports/" + wire + b":/content")


def test_an_archive_name_is_escaped():
    library = Library()
    graph(library).write_archive("_teardown_archives/v/a #1 100%.json", b"x")
    assert library.items == {"_teardown_archives/v/a #1 100%.json": b"x"}


@pytest.fixture
def library(monkeypatch):
    library = Library()
    monkeypatch.setattr(
        "sage.mcp_init.resolve_stack_vault_source_store",
        lambda *a, **k: wrap_vault_source_store(library.binding()),
    )
    return library


async def test_a_partial_reply_does_not_blame_the_source(ingestion_service, library, tmp_path):
    from tests.helpers.pipeline_wait import await_pipeline_idle

    (tmp_path / "x.md").write_text("# X\n\nbody")
    result = await ingestion_service.ingest(
        IngestRequest(source=str(tmp_path / "x.md"), source_type=SourceType.MARKDOWN)
    )
    await await_pipeline_idle(
        ingestion_service._store, result.document.id, service=ingestion_service
    )
    library.partial = True
    with pytest.raises(VaultSourceStoreUnavailableError):
        await ingestion_service.recompute_pipeline(result.document.id)
    library.partial = False
    assert (await ingestion_service.recompute_pipeline(result.document.id))["status"]


@pytest.mark.parametrize("root", ["shared/vaults", "a #1/50%"])
def test_a_library_root_keeps_its_folders(root, tmp_path):
    seen = []
    (tmp_path / "f").write_bytes(b"x")
    client = SharePointGraphClient(
        site_id="s",
        drive_id="d",
        root_path=root,
        token_provider=lambda: "t",
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: (seen.append(r.url.raw_path.decode()), httpx.Response(201, json={}))[1]
            )
        ),
        sleep=lambda s: None,
    )
    client.upload_source("v", "imports/x.md", tmp_path / "f")
    folders = seen[0].split("root:/", 1)[1].partition(":/")[0].split("/")
    assert [unquote(folder) for folder in folders] == [*root.split("/"), "v", "imports", "x.md"]
