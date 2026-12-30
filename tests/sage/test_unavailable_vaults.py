"""A vault that exists but cannot be served is reported, not omitted.

The listing names every known vault it cannot serve with a reason code, and a
call naming a vault skipped at startup is refused as ``vault_unavailable``
rather than ``vault_not_found``, on both request surfaces (CAS-ADR-052).

- UV-1 breaks one stored vault per startup reason, beside a healthy vault and an
  unknown id, and reads the listing and the refusal over REST and MCP.
- UV-2 holds the startup failure's own text to the log.
- UV-3 covers what must not be reported: a schema that is no vault, a create
  that never finished, and a vault torn down since startup, until it is put back.
- UV-4 covers a server that could not enumerate its vaults.
- UV-5 covers a vault that becomes available again, and one that cannot be
  replaced while it is unavailable.
- UV-6 covers the storage failures the listing itself meets.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import yaml
from psycopg import sql

from sage import mcp_init
from sage.api.errors import VaultNotFoundError, VaultUnavailableError
from sage.app import create_app
from sage.config import SageCoreConfig, StackPostgresConfig
from sage.mcp_server import get_vault_registry_service
from sage.models.enums import VaultUnavailableReason
from sage.storage.postgres.schema import bootstrap_schema, drop_schema
from tests.sage.test_vault_config_postgres import legacy_schema, legacy_storage_schema

HEALTHY = "healthy_vault"
BROKEN = "broken_vault"
UNKNOWN = "ghost_vault"
SECRET_PATH = "/srv/private/vaults/broken"
SECRET_DSN = "postgresql://operator:hunter2@db.internal/sage"


@pytest.fixture
async def connection(pg_dsn: str) -> AsyncIterator[psycopg.AsyncConnection]:
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture
def declare(tmp_path, minimal_vault_config_dict, declare_vault) -> Callable[[str], Any]:
    """Store a complete, loadable vault under the given id."""

    async def declare_one(vault_id: str) -> dict:
        document = deepcopy(minimal_vault_config_dict)
        document["vault"].update(
            id=vault_id,
            name=vault_id,
            storage_root=str(tmp_path / vault_id / "sources"),
            brain_root=str(tmp_path / vault_id / "brain"),
        )
        await declare_vault(document)
        return document

    return declare_one


class Surfaces:
    """The same request on REST and on the MCP mounts of one running app."""

    def __init__(self, app, client, decode) -> None:
        self.app, self.client, self._decode = app, client, decode

    async def tool(self, name: str, mount: str = "/mcp", **arguments: Any) -> dict:
        return self._decode(await self.app.state.mcp_mounts[mount].call_tool(name, arguments))

    async def listings(self) -> list[dict]:
        response = await self.client.get("/sage_vaults")
        assert response.status_code == 200, response.text
        return [response.json(), await self.tool("list_vaults")]

    async def refusals(self, vault_id: str) -> list[tuple[int, str, dict, str]]:
        """Status, code, detail and message from a read on each surface."""
        response = await self.client.get(f"/sage_vaults/{vault_id}/stats")
        rest = response.json()
        tool = await self.tool("get_vault_stats", "/mcp_maint", vault_id=vault_id)
        return [
            (response.status_code, rest["code"], rest["detail"], rest["message"]),
            (response.status_code, tool["error"], tool["detail"], tool["message"]),
        ]


@pytest.fixture
def serving(tmp_path, tool_payload):
    @asynccontextmanager
    async def serve(stack: SageCoreConfig | None = None) -> AsyncIterator[Surfaces]:
        prior = mcp_init.get_stack_config()
        app = create_app(vault_root=tmp_path, stack_config=stack or prior)
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                yield Surfaces(app, client, tool_payload)
        finally:
            mcp_init.set_stack_config(prior)

    return serve


def _statement(template: str, vault_id: str = BROKEN) -> sql.Composed:
    return sql.SQL(template).format(sql.Identifier(vault_id))


async def _break(reason: str, connection, declare, monkeypatch) -> None:
    """Leave BROKEN stored but unloadable for exactly ``reason``."""
    if reason == "configuration_missing":
        await legacy_storage_schema(connection, BROKEN)
        return
    await declare(BROKEN)
    if reason == "configuration_invalid":
        await connection.execute(
            _statement("UPDATE {}.vault_config SET config = config || '{{\"lifecycle\": 7}}'")
        )
    elif reason == "storage_outdated":
        await connection.execute(
            _statement("ALTER TABLE {}.edges DROP CONSTRAINT edges_edge_type_policy_fkey")
        )
    else:
        _fail_initialization(monkeypatch)


async def _store_document(connection, vault_id: str = BROKEN) -> None:
    await connection.execute(
        _statement(
            "INSERT INTO {}.documents (id, title, source_type, source_path, source_content_hash, "
            "adapter_version, created_by, created_at, last_modified_by, updated_at) "
            "VALUES ('00000000_kept', 'Kept', 'markdown', 'kept.md', 'x', '1', 'test', 'now', "
            "'test', 'now')",
            vault_id,
        )
    )


def _fail_initialization(monkeypatch) -> None:
    import sage.app

    initialize = sage.app.initialize_services

    async def failing(config, **kwargs):
        if config.vault.id == BROKEN:
            raise RuntimeError(f"cannot open {SECRET_PATH} through {SECRET_DSN}")
        return await initialize(config, **kwargs)

    monkeypatch.setattr("sage.app.initialize_services", failing)


STARTUP_REASONS = [
    "configuration_missing",
    "configuration_invalid",
    "storage_outdated",
    "load_failed",
]


@pytest.mark.parametrize("reason", STARTUP_REASONS)
async def test_a_vault_skipped_at_startup_is_listed_and_refused_with_its_reason(
    reason, connection, declare, serving, monkeypatch
) -> None:
    """UV-1: both surfaces give the reason; healthy and unknown ids are the controls."""
    await declare(HEALTHY)
    await _break(reason, connection, declare, monkeypatch)

    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["vaults"]] == [HEALTHY]
            assert listing["count"] == 1
            assert listing["unavailable_vaults"] == [{"id": BROKEN, "reason": reason}]
            assert listing["inventory_complete"] is True

        rest, tool = await surfaces.refusals(BROKEN)
        assert rest == tool
        status, code, detail, message = rest
        assert (status, code) == (503, "vault_unavailable")
        assert detail == {"vault_id": BROKEN, "reason": reason}
        assert "exists" in message
        assert "reload" not in message

        for status, code, detail, _ in await surfaces.refusals(UNKNOWN):
            assert (status, code) == (404, "vault_not_found")
            assert detail == {"vault_id": UNKNOWN, "available_vaults": [HEALTHY]}

        assert (await surfaces.client.get(f"/sage_vaults/{HEALTHY}/stats")).status_code == 200


async def test_an_unreadable_configuration_is_a_load_failure(
    connection, declare, serving, monkeypatch
) -> None:
    """UV-1: a read that errors says nothing about whether the document is valid."""
    from sage.storage_binding import PostgresVaultStorageProvisioner

    await declare(HEALTHY)
    await declare(BROKEN)
    read = PostgresVaultStorageProvisioner.read_vault_config

    async def failing(self, vault_id, **kwargs):
        if vault_id == BROKEN:
            raise psycopg.OperationalError("connection reset")
        return await read(self, vault_id, **kwargs)

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "read_vault_config", failing)
    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert listing["unavailable_vaults"] == [{"id": BROKEN, "reason": "load_failed"}]


@pytest.mark.parametrize("keyed", [True, False], ids=["loadable-schema", "no-edge-keys"])
async def test_documents_without_their_configuration_are_a_vault(
    keyed, connection, declare, serving, caplog
) -> None:
    """UV-1: an emptied configuration table is an unfinished create only while the
    schema holds no document; the second vault, without one, is the control."""
    await declare(HEALTHY)
    for vault_id in (BROKEN, "unfinished_create"):
        await declare(vault_id)
        await connection.execute(_statement("DELETE FROM {}.vault_config", vault_id))
        if not keyed:
            await connection.execute(
                _statement(
                    "ALTER TABLE {}.edges DROP CONSTRAINT edges_edge_type_policy_fkey", vault_id
                )
            )
    await _store_document(connection)

    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert listing["unavailable_vaults"] == [
                {"id": BROKEN, "reason": "configuration_missing"}
            ]
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_unavailable"}
    assert f"Skipping vault {BROKEN}" in caplog.text
    assert "unfinished_create" not in caplog.text


@pytest.mark.parametrize("also_missing", [None, "staging_edges"])
async def test_a_configuration_without_its_documents_table_is_a_vault(
    also_missing, connection, declare, serving, caplog
) -> None:
    """UV-1: it is not served either, since loading it would present an empty vault."""
    await declare(HEALTHY)
    await declare(BROKEN)
    await connection.execute(_statement("DROP TABLE {}.documents CASCADE"))
    if also_missing:
        await connection.execute(_statement("DROP TABLE {}." + also_missing))
    # Another component's table of the same name, with none of the vault's others.
    await connection.execute("CREATE SCHEMA other_component")
    await connection.execute("CREATE TABLE other_component.vault_config (setting text)")
    await connection.execute("INSERT INTO other_component.vault_config VALUES ('x')")

    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["vaults"]] == [HEALTHY]
            assert listing["unavailable_vaults"] == [{"id": BROKEN, "reason": "storage_outdated"}]
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_unavailable"}
    assert f"Skipping vault {BROKEN}" in caplog.text
    assert "other_component" not in caplog.text


async def test_a_reserved_schema_with_vault_tables_is_no_vault(connection, declare) -> None:
    """UV-3: no vault can be named after it, whatever it holds."""
    from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner

    await declare(HEALTHY)
    tables = ("documents", "edges", "staging_edges")
    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    try:
        for table in tables:
            await connection.execute(f"CREATE TABLE public.{table} (id text)")
        assert await provisioner.holds_vault("public") is False
        assert await provisioner.holds_vault(HEALTHY) is True
    finally:
        for table in tables:
            await connection.execute(f"DROP TABLE IF EXISTS public.{table}")


async def test_a_schema_dropped_while_it_is_read_holds_nothing(connection, declare) -> None:
    """UV-3: startup reads the inventory while another process may delete a vault."""
    from sage.storage_binding import _holds_rows

    await declare(HEALTHY)
    tables = ["vault_config", "documents"]
    assert await _holds_rows(connection, HEALTHY, tables) is True
    assert await _holds_rows(connection, "dropped_vault", tables) is False


@pytest.mark.parametrize(
    "path", ["sage/sage_core_api.openapi.yaml", "cas_app_api.openapi.yaml"], ids=["core", "app"]
)
def test_the_specifications_publish_every_reason(path) -> None:
    """UV-6: each reason list, in the listing and in the refusal, is the whole set."""
    published = []

    def collect(node) -> None:
        if isinstance(node, dict):
            if "configuration_missing" in node.get("enum", ()):
                published.append(node["enum"])
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    specification = Path(__file__).parents[2] / "docs" / "fs" / path
    collect(yaml.safe_load(specification.read_text(encoding="utf-8")))
    assert published
    for reasons in published:
        assert reasons == [reason.value for reason in VaultUnavailableReason]


async def test_an_unread_configuration_of_an_unloadable_schema_does_not_stop_startup(
    connection, declare, serving, monkeypatch
) -> None:
    """UV-1: finding out why a schema was never a candidate can fail as well."""
    from sage.storage_binding import PostgresVaultStorageProvisioner

    await declare(HEALTHY)
    await _break("storage_outdated", connection, declare, monkeypatch)
    read = PostgresVaultStorageProvisioner.read_vault_config

    async def failing(self, vault_id, **kwargs):
        if vault_id == BROKEN:
            raise psycopg.OperationalError("connection reset")
        return await read(self, vault_id, **kwargs)

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "read_vault_config", failing)
    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["vaults"]] == [HEALTHY]
            assert listing["unavailable_vaults"] == [{"id": BROKEN, "reason": "load_failed"}]


async def test_failure_text_stays_in_the_log(
    connection, declare, serving, monkeypatch, caplog
) -> None:
    """UV-2: the path and the connection string reach the log and no response."""
    await declare(HEALTHY)
    await _break("load_failed", connection, declare, monkeypatch)

    async with serving() as surfaces:
        assert SECRET_PATH in caplog.text and SECRET_DSN in caplog.text
        listed = await surfaces.client.get("/sage_vaults")
        refused = await surfaces.client.get(f"/sage_vaults/{BROKEN}/stats")
        answers = [
            listed.text,
            refused.text,
            str(await surfaces.tool("list_vaults")),
            str(await surfaces.tool("get_vault_stats", "/mcp_maint", vault_id=BROKEN)),
        ]
    for answer in answers:
        assert BROKEN in answer
        assert SECRET_PATH not in answer
        assert SECRET_DSN not in answer
        assert "RuntimeError" not in answer


async def test_a_schema_that_is_no_vault_is_not_reported(
    connection, declare, serving, caplog
) -> None:
    """UV-3: another component's schema, a create that never stored its row, and a
    schema whose name no vault can have."""
    await declare(HEALTHY)
    await legacy_schema(connection, "other_component")
    await bootstrap_schema(connection, schema="unfinished_create")
    await legacy_storage_schema(connection, "_not_a_vault_id")
    await legacy_storage_schema(connection, BROKEN)

    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["unavailable_vaults"]] == [BROKEN]
        # Startup did meet both, so leaving them out is a decision, not an accident.
        for schema in ("other_component", "_not_a_vault_id"):
            assert f"Skipping vault {schema}" in caplog.text
        for vault_id in ("other_component", "unfinished_create"):
            assert {code for _, code, *_ in await surfaces.refusals(vault_id)} == {
                "vault_not_found"
            }


@pytest.mark.parametrize("recreating", [False, True], ids=["gone", "being-recreated"])
@pytest.mark.parametrize("first", ["listing", "call"])
async def test_a_vault_torn_down_since_startup_is_not_found(
    first, recreating, connection, declare, serving
) -> None:
    """UV-3: deletion runs in another process, so each answer checks for itself.

    So does a create that reuses the id, which has tables before it has a
    configuration.
    """
    await declare(HEALTHY)
    await legacy_storage_schema(connection, BROKEN)

    async with serving() as surfaces:
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_unavailable"}
        await drop_schema(connection, BROKEN)
        if recreating:
            await bootstrap_schema(connection, schema=BROKEN)
        if first == "listing":
            for listing in await surfaces.listings():
                assert listing["unavailable_vaults"] == []
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_not_found"}
        for listing in await surfaces.listings():
            assert listing["unavailable_vaults"] == []


async def test_a_skipped_vault_put_back_after_a_check_is_reported_again(
    connection, declare, serving
) -> None:
    """UV-3: a restore replaces the schema, so an answer given meanwhile is not final."""
    await declare(HEALTHY)
    await legacy_storage_schema(connection, BROKEN)

    async with serving() as surfaces:
        await connection.execute(f"ALTER SCHEMA {BROKEN} RENAME TO set_aside")
        for listing in await surfaces.listings():
            assert listing["unavailable_vaults"] == []
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_not_found"}
        await connection.execute(f"ALTER SCHEMA set_aside RENAME TO {BROKEN}")
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["unavailable_vaults"]] == [BROKEN]
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_unavailable"}


async def test_unavailable_vaults_are_listed_by_id(
    connection, declare, serving, monkeypatch
) -> None:
    """UV-6: whether startup skipped them or the listing met the failure."""
    await declare("m_loaded")
    for skipped in ("a_skipped", "z_skipped"):
        await legacy_storage_schema(connection, skipped)
    async with serving() as surfaces:

        async def absent(vault_id):
            return False

        store = surfaces.app.state.vault_registry["m_loaded"].graph_store
        monkeypatch.setattr(store, "storage_present", absent)
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["unavailable_vaults"]] == [
                "a_skipped",
                "m_loaded",
                "z_skipped",
            ]


async def test_a_reload_of_a_skipped_vault_is_refused_by_the_service(
    connection, declare, serving
) -> None:
    """UV-1: the reload both surfaces share refuses for itself; an unknown id is the control."""
    await declare(HEALTHY)
    await legacy_storage_schema(connection, BROKEN)
    async with serving():
        service = get_vault_registry_service()
        with pytest.raises(VaultUnavailableError):
            await service.reload_vault(BROKEN)
        with pytest.raises(VaultNotFoundError):
            await service.reload_vault(UNKNOWN)


async def test_a_failed_check_leaves_the_vault_reported(
    connection, declare, serving, monkeypatch
) -> None:
    """UV-3: a store that cannot answer is no evidence that the vault is gone."""
    from sage.storage_binding import PostgresVaultStorageProvisioner

    await declare(HEALTHY)
    await legacy_storage_schema(connection, BROKEN)
    async with serving() as surfaces:

        async def unreachable(self, vault_id):
            raise psycopg.OperationalError("connection refused")

        monkeypatch.setattr(PostgresVaultStorageProvisioner, "holds_vault", unreachable)
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["unavailable_vaults"]] == [BROKEN]
        assert {code for _, code, *_ in await surfaces.refusals(BROKEN)} == {"vault_unavailable"}


async def test_a_server_that_could_not_enumerate_vaults_says_so(declare, serving) -> None:
    """UV-4: an unread inventory is not an empty one; a readable one is the control."""
    unreachable = SageCoreConfig(postgres=StackPostgresConfig(host="127.0.0.1", port=1))
    async with serving(unreachable) as surfaces:
        for listing in await surfaces.listings():
            assert listing["vaults"] == [] and listing["unavailable_vaults"] == []
            assert listing["inventory_complete"] is False
        for _, code, _, message in await surfaces.refusals(UNKNOWN):
            assert code == "vault_not_found"
            assert "inventory" in message

    async with serving() as surfaces:
        for listing in await surfaces.listings():
            assert listing["inventory_complete"] is True
        for *_, message in await surfaces.refusals(UNKNOWN):
            assert "inventory" not in message


async def test_a_restart_forgets_the_previous_run(connection, declare, serving) -> None:
    """The records describe one startup, though the service outlives it in-process."""
    await declare(HEALTHY)
    await legacy_storage_schema(connection, BROKEN)
    async with serving() as surfaces:
        assert (await surfaces.listings())[0]["unavailable_vaults"]
    listing = await get_vault_registry_service().vault_list()
    assert listing.unavailable_vaults == []


async def test_an_unavailable_vault_cannot_be_replaced_and_returns_once_loaded(
    connection, declare, serving, monkeypatch
) -> None:
    """UV-5: creation is refused; an installed vault leaves the unavailable list."""
    await declare(HEALTHY)
    document = await declare(BROKEN)
    with monkeypatch.context() as patched:
        _fail_initialization(patched)
        running = serving()
        surfaces = await running.__aenter__()
    try:
        refused = await surfaces.client.post("/sage_vaults", json={"config": document})
        assert (refused.status_code, refused.json()["code"]) == (409, "vault_already_exists")
        assert (await surfaces.listings())[0]["unavailable_vaults"] == [
            {"id": BROKEN, "reason": "load_failed"}
        ]

        from sage.app import _initialize_vault
        from sage.config import VaultConfig

        await _initialize_vault(surfaces.app, VaultConfig.model_validate(document), generation=1)
        for listing in await surfaces.listings():
            assert [v["id"] for v in listing["vaults"]] == [HEALTHY, BROKEN]
            assert listing["unavailable_vaults"] == []
        assert (await surfaces.client.get(f"/sage_vaults/{BROKEN}/stats")).status_code == 200
    finally:
        await running.__aexit__(None, None, None)


@pytest.mark.parametrize("reason", ["storage_absent", "storage_error"])
async def test_a_registered_vault_with_failing_storage_is_listed_as_unavailable(
    reason, declare, serving, monkeypatch
) -> None:
    """UV-6: over both surfaces; it returns to the ordinary list once storage answers."""
    await declare(HEALTHY)
    await declare(BROKEN)
    async with serving() as surfaces:
        store = surfaces.app.state.vault_registry[BROKEN].graph_store
        with monkeypatch.context() as patched:

            async def absent(vault_id):
                return False

            async def failing(*args):
                raise psycopg.OperationalError(SECRET_DSN)

            if reason == "storage_absent":
                patched.setattr(store, "storage_present", absent)
            else:
                patched.setattr(store, "get_total_document_count", failing)
            for listing in await surfaces.listings():
                assert [v["id"] for v in listing["vaults"]] == [HEALTHY]
                assert listing["count"] == 1
                assert listing["unavailable_vaults"] == [{"id": BROKEN, "reason": reason}]
                assert SECRET_DSN not in str(listing)
        for listing in await surfaces.listings():
            assert {v["id"] for v in listing["vaults"]} == {HEALTHY, BROKEN}
            assert listing["unavailable_vaults"] == []


def test_the_reason_codes_are_the_documented_set() -> None:
    assert {reason.value for reason in VaultUnavailableReason} == {
        *STARTUP_REASONS,
        "storage_absent",
        "storage_error",
    }
