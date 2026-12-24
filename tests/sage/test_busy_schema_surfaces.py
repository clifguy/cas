"""What callers and operators see when a vault's schema cannot take its locks."""

from pathlib import Path

import jsonschema
import psycopg
import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from sage.mcp_server import _vaults
from sage.models.error_contract import tool_error_schema
from sage.storage.postgres import schema as schema_module
from sage.storage_binding import PostgresVaultStorageProvisioner
from tests.sage.test_vault_config_postgres import VAULT, create, row, serving
from tests.sage.test_vault_config_postgres import config as config_fixture
from tests.sage.test_vault_config_postgres import connection as postgres_connection

config = config_fixture
connection = postgres_connection

CODE = "vault_schema_busy"
SPECIFICATIONS = Path(__file__).parents[2] / "docs" / "fs"


def _storage_failure() -> Exception:
    """What the storage layer raises when the schema could not take its locks."""
    error = getattr(schema_module, "SchemaLockUnavailableError", None)
    if error is None:
        return psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
    return error(VAULT, 10, "55P03")


def _busy_storage(monkeypatch) -> list[str]:
    """Every later storage open fails on its locks; returns the vaults asked for."""
    opened: list[str] = []

    async def open_vault_storage(self, vault_id, *args, **kwargs):
        opened.append(vault_id)
        raise _storage_failure()

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "open_vault_storage", open_vault_storage)
    return opened


@pytest.mark.parametrize("surface", ["rest", "mcp"])
@pytest.mark.parametrize("operation", ["reload_vault", "update_vault_config"])
async def test_a_busy_schema_is_a_typed_retryable_refusal(
    operation, surface, config, connection, tmp_path, monkeypatch, tool_payload
):
    """Both operations name the vault, and leave it serving what it served before."""
    change = {"timing": {"enabled": False}}
    async with serving(tmp_path) as client:
        await create(client, config)
        before = _vaults[VAULT], await row(connection)
        opened = _busy_storage(monkeypatch)
        app = client._transport.app

        if surface == "mcp":
            arguments = {"vault_id": VAULT}
            if operation == "update_vault_config":
                arguments |= change
            tools = app.state.mcp_mounts["/mcp_maint"]
            body = tool_payload(await tools.call_tool(operation, arguments))
            code = body["error"]
            jsonschema.validate(body, tool_error_schema("", operation))
        else:
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(transport=transport, base_url="http://test") as raw:
                if operation == "reload_vault":
                    response = await raw.post(f"/sage_vaults/{VAULT}/maintenance/reload")
                else:
                    response = await raw.put(f"/sage_vaults/{VAULT}/config", json=change)
            assert response.status_code == 503, response.text
            body = response.json()
            code = body["code"]

        assert opened == [VAULT]
        assert code == CODE
        assert body["detail"] == {"vault_id": VAULT}
        assert _vaults[VAULT] is before[0]
        assert await row(connection) == before[1]


async def test_server_start_names_a_vault_left_out_and_why(config, tmp_path, monkeypatch, caplog):
    """The server starts without the vault, and its log says what was in the way."""
    async with serving(tmp_path) as client:
        await create(client, config)
    opened = _busy_storage(monkeypatch)
    caplog.clear()

    async with serving(tmp_path) as client:
        assert VAULT not in _vaults
        assert (await client.get("/sage_vaults")).status_code == 200

    assert opened == [VAULT]
    skipped = [r.getMessage() for r in caplog.records if "Skipping vault" in r.getMessage()]
    assert len(skipped) == 1
    assert VAULT in skipped[0]
    assert "schema needs a change that could not take its locks" in skipped[0]


def test_the_busy_code_is_published_for_exactly_two_tools():
    expected = {"reload_vault", "update_vault_config"}
    documents = {
        name: yaml.safe_load((SPECIFICATIONS / name).read_text())
        for name in ("sage/sage_core_api.openapi.yaml", "cas_app_api.openapi.yaml")
    }
    for name, document in documents.items():
        table = document["components"]["schemas"]["ErrorResponse"]["x-mcp-tool-errors"]
        assert {tool for tool, codes in table.items() if CODE in codes} == expected, name

    core = documents["sage/sage_core_api.openapi.yaml"]
    declaring = {
        operation["operationId"]
        for path in core["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict)
        and CODE in operation.get("responses", {}).get("503", {}).get("description", "")
    }
    assert declaring == expected
