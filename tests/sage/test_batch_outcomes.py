"""A batch and a scan say what happened to every file."""

import os

import pytest

from sage.mcp_server import _vaults
from sage.services.scan import build_extension_map, scan_directory
from tests.sage.test_batch_ingest_endpoint import batch_app  # noqa: F401


@pytest.fixture
def vault(batch_app):  # noqa: F811
    return next(iter(_vaults.values()))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
async def test_scan_names_an_unreadable_file_and_lists_the_rest(vault, tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    for name in ("a.md", "b.md", "c.md"):
        (folder / name).write_text(name)
    (folder / "b.md").chmod(0)
    result = await scan_directory(
        folder,
        vault.config,
        vault.graph_store,
        build_extension_map(vault.ingestion_service.registered_adapters),
    )
    assert [os.path.basename(f.file_path) for f in result.files] == ["a.md", "c.md"]
    assert any("b.md" in warning for warning in result.warnings)
