"""SAGE marks its progress streams as not to be compressed on the way."""

import json

import httpx
import pytest

from tests.sage.test_batch_ingest_endpoint import _md_part, batch_app  # noqa: F401

BATCH = {
    "files": [_md_part("a.md", b"# A\n\nBody.")],
    "data": {"metadata": json.dumps({"files": [{"source_type": "markdown"}]})},
}


@pytest.mark.parametrize(
    ("route", "body"),
    [("documents:batch", BATCH), ("maintenance/reabstract-deferred", {"json": {}})],
)
async def test_both_progress_streams_forbid_compression(batch_app, route, body):  # noqa: F811
    app, vault_id, _ = batch_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/sage_vaults/{vault_id}/{route}", **body)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers.get("cache-control") == "no-cache, no-transform"
    assert response.headers.get("content-encoding") == "identity"
