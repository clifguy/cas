"""Persistence and serving guarantees for vault declarations (CAS-ADR-064)."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path

import httpx
import psycopg
import pytest
import yaml
from psycopg import sql
from psycopg.types.json import Jsonb

from sage import mcp_init
from sage.app import create_app
from sage.config import SageCoreConfig, StackPostgresConfig, VaultConfig
from sage.mcp_server import _vaults, get_vault_registry_service
from sage.models.schemas import CreateVaultRequest, UpdateVaultConfigRequest
from sage.services.vault_registry import VaultRegistryService
from sage.storage.postgres.schema import bootstrap_schema

VAULT = "b3_vault"
LEGACY = "b3_legacy"
EMPTY = "b3_empty"


@pytest.fixture
def config(tmp_path, minimal_vault_config_dict):
    document = deepcopy(minimal_vault_config_dict)
    document["vault"].update(
        id=VAULT,
        name="Vault",
        storage_root=str(tmp_path / VAULT / "sources"),
        brain_root=str(tmp_path / VAULT / "brain"),
    )
    return document


@pytest.fixture
async def connection(pg_dsn):
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@asynccontextmanager
async def serving(root, stack=None):
    prior = mcp_init.get_stack_config()
    app = create_app(vault_root=root, stack_config=stack or prior)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                yield client
    finally:
        mcp_init.set_stack_config(prior)


async def row(conn, vault_id=VAULT):
    exists = await (
        await conn.execute("SELECT to_regclass(%s)", (f"{vault_id}.vault_config",))
    ).fetchone()
    if not exists[0]:
        return None
    return await (
        await conn.execute(
            sql.SQL("SELECT config, generation FROM {}").format(
                sql.Identifier(vault_id, "vault_config"),
            )
        )
    ).fetchone()


async def create(client, config):
    response = await client.post("/sage_vaults", json={"config": config})
    assert response.status_code == 201, response.text
    return response.json()


async def read(client):
    response = await client.get(f"/sage_vaults/{VAULT}/config")
    assert response.status_code == 200, response.text
    return response.json()


async def update(client, sections):
    return await client.put(f"/sage_vaults/{VAULT}/config", json=sections)


async def other_writer(pg_dsn, *, name=None, owner=None):
    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        document, generation = await row(conn)
        if name is not None:
            document["vault"]["name"] = name
        if owner is not None:
            document["vault"]["owner"] = owner
        await conn.execute(
            "UPDATE b3_vault.vault_config SET config = %s, generation = %s",
            (Jsonb(document), generation + 1),
        )
        return document


async def legacy_schema(conn, vault_id=LEGACY):
    await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(vault_id)))
    await conn.execute(
        sql.SQL("CREATE TABLE {} (id text PRIMARY KEY)").format(
            sql.Identifier(vault_id, "documents"),
        )
    )


async def legacy_storage_schema(conn, vault_id):
    await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(vault_id)))
    async with conn.transaction():
        await conn.execute(
            sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(vault_id))
        )
        await conn.execute(
            Path(__file__).with_name("fixtures").joinpath("adr063_main_schema.sql").read_text()
        )


def legacy_file(root, config, vault_id=VAULT):
    path = root / vault_id / "vault_config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config))
    return path


def forbid_legacy_reads(monkeypatch):
    from builtins import open as builtin_open

    open_path = Path.open
    reads = []

    def checked_open(path, *args, **kwargs):
        if Path(path).name == "vault_config.yaml":
            reads.append(path)
        return open_path(path, *args, **kwargs)

    def checked_builtin(candidate, *args, **kwargs):
        if isinstance(candidate, (str, Path)) and Path(candidate).name == "vault_config.yaml":
            reads.append(candidate)
        return builtin_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", checked_open)
    monkeypatch.setattr("builtins.open", checked_builtin)
    return reads


async def test_row_with_mismatched_vault_id_cannot_be_stored(connection, config):
    await bootstrap_schema(connection, schema=VAULT)
    config["vault"]["id"] = "other_vault"
    with pytest.raises(psycopg.errors.CheckViolation) as refused:
        await connection.execute(
            "INSERT INTO b3_vault.vault_config (config) VALUES (%s)", (Jsonb(config),)
        )
    assert refused.value.diag.constraint_name == "vault_config_id_matches_schema"
    assert await row(connection) is None


async def test_startup_serves_exactly_the_schemas_holding_a_row(
    connection, config, tmp_path, caplog
):
    async with serving(tmp_path) as client:
        await create(client, config)
    assert (await row(connection))[1] == 1
    await bootstrap_schema(connection, schema=EMPTY)
    await legacy_schema(connection)
    await connection.execute("INSERT INTO b3_legacy.documents (id) VALUES ('retained')")
    caplog.clear()

    async with serving(tmp_path):
        assert set(_vaults) == {VAULT}
    diagnostics = [
        entry.message
        for entry in caplog.records
        if entry.levelname == "ERROR" and LEGACY in entry.message
    ]
    assert len(diagnostics) == 1, diagnostics
    assert (
        "no stored configuration, or missing required tables or edge keys; the vault is not served "
        "(remove the schema with delete_vault or restore it from a backup)"
    ) in diagnostics[0]
    assert "convert_vault" not in diagnostics[0]


async def test_startup_with_an_unreachable_database_serves_no_vaults(
    config, tmp_path, monkeypatch, caplog
):
    legacy_file(tmp_path, config)
    reads = forbid_legacy_reads(monkeypatch)
    stack = SageCoreConfig(postgres=StackPostgresConfig(host="127.0.0.1", port=1))
    async with serving(tmp_path, stack):
        assert not (await get_vault_registry_service().vault_list()).vaults
    diagnostics = [entry.message for entry in caplog.records if entry.levelname == "ERROR"]
    assert len(diagnostics) == 1
    assert "vault" in diagnostics[0].lower()
    assert reads == []


async def test_bootstrap_refuses_an_unmigrated_schema(connection):
    await legacy_storage_schema(connection, LEGACY)
    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match=LEGACY):
        await bootstrap_schema(connection, schema=LEGACY)
    tables = await (
        await connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s",
            (LEGACY,),
        )
    ).fetchall()
    assert {name for (name,) in tables} == {
        "documents",
        "edges",
        "staging_edges",
        "document_tags",
        "chunks",
        "document_surface",
    }


async def test_failed_create_stores_no_row(connection, config, tmp_path):
    async with serving(tmp_path):
        made_by_caller = Path(config["vault"]["storage_root"])
        made_by_caller.mkdir(parents=True)
        (made_by_caller / "keep").write_text("prior contents")

        async def failed_build(*args, **kwargs):
            await bootstrap_schema(connection, schema=VAULT)
            raise RuntimeError("build failed")

        registry = VaultRegistryService({}, failed_build)
        with pytest.raises(RuntimeError, match="build failed"):
            await registry.create_vault(CreateVaultRequest(config=config))

        assert await row(connection) is None
        assert (
            await (
                await connection.execute("SELECT to_regclass('b3_vault.vault_config')")
            ).fetchone()
        )[0] == "vault_config"
        assert (made_by_caller / "keep").read_text() == "prior contents"
        assert not Path(config["vault"]["brain_root"]).exists()


async def test_concurrent_creates_one_wins_on_the_primary_key(connection, config, tmp_path):
    async with serving(tmp_path):
        built = asyncio.Barrier(2)
        opened = []

        async def initialize(*args, **kwargs):
            services = await mcp_init.initialize_services(*args, **kwargs)
            opened.append(services)
            await asyncio.wait_for(built.wait(), timeout=3)
            return services

        # Independent registries simulate two create requests that haven't yet
        # installed services; each store opens its own database connections.
        registries = [{}, {}]
        writers = [VaultRegistryService(registry, initialize) for registry in registries]
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        writer.create_vault(CreateVaultRequest(config=deepcopy(config)))
                        for writer in writers
                    ),
                    return_exceptions=True,
                ),
                timeout=30,
            )
            winners = [item for item in results if not isinstance(item, BaseException)]
            losers = [item for item in results if isinstance(item, BaseException)]
            assert len(winners) == len(losers) == 1, results
            assert type(losers[0]).__name__ == "VaultAlreadyExistsError"
            assert isinstance(losers[0].__cause__, psycopg.errors.UniqueViolation)
            assert losers[0].__cause__.diag.constraint_name == "vault_config_pkey"
            assert (await row(connection))[1] == 1
            assert Path(config["vault"]["storage_root"]).is_dir()
            assert Path(config["vault"]["brain_root"]).is_dir()
        finally:
            for services in opened:
                await services.ingestion_service.stop_worker()
                services.close_timing()
                await services.close_storage()


async def test_update_merges_onto_the_stored_row(config, pg_dsn, tmp_path):
    async with serving(tmp_path) as client:
        await create(client, config)
        await other_writer(pg_dsn, owner="Another process")
        result = await update(client, {"timing": {"enabled": False}})
        assert result.status_code == 200, result.text
        assert (await read(client))["vault"]["owner"] == "Another process"


async def test_failed_update_build_leaves_the_row_unchanged(
    connection,
    config,
    tmp_path,
    monkeypatch,
):
    async with serving(tmp_path) as client:
        await create(client, config)
        before = await row(connection)
        assert before is not None
        old = _vaults.get(VAULT)

        async def refuse(*args, **kwargs):
            raise RuntimeError("build failed")

        monkeypatch.setattr(mcp_init, "initialize_services", refuse)
        with pytest.raises(RuntimeError, match="build failed"):
            await old.vault_config_service.update_config(
                VAULT,
                UpdateVaultConfigRequest(vault={**config["vault"], "name": "Next"}),
                False,
            )
        assert await row(connection) == before
        assert _vaults.get(VAULT) is old
        assert (await read(client))["vault"]["name"] == config["vault"]["name"]


async def test_stale_generation_update_is_refused(
    connection, config, pg_dsn, tmp_path, monkeypatch
):
    async with serving(tmp_path) as client:
        await create(client, config)
        initialize = mcp_init.initialize_services

        async def race(*args, **kwargs):
            await other_writer(pg_dsn, name="Racing update")
            return await initialize(*args, **kwargs)

        monkeypatch.setattr(mcp_init, "initialize_services", race)
        response = await update(client, {"vault": {**config["vault"], "name": "Stale"}})
        assert response.status_code == 409, response.text
        assert "stale_vault_config" in response.text
        stored, generation = await row(connection)
        assert (stored["vault"]["name"], generation) == ("Racing update", 2)
        assert (await read(client))["vault"]["name"] == config["vault"]["name"]


async def test_update_with_a_stale_expected_config_version_is_refused(
    connection,
    config,
    pg_dsn,
    tmp_path,
    monkeypatch,
):
    async with serving(tmp_path) as client:
        await create(client, config)
        await other_writer(pg_dsn, name="Current")
        before = await row(connection)
        initialized = False

        async def record_build(*args, **kwargs):
            nonlocal initialized
            initialized = True
            raise AssertionError("a stale request entered the build")

        monkeypatch.setattr(mcp_init, "initialize_services", record_build)
        response = await update(client, {"expected_config_version": "1"})
        assert response.status_code == 409, response.text
        assert "stale_vault_config" in response.text
        detail = response.json()["detail"]
        assert (detail["expected_config_version"], detail["current_config_version"]) == ("1", "2")
        assert not initialized
        assert await row(connection) == before


async def test_update_with_the_current_expected_config_version_returns_the_next(config, tmp_path):
    async with serving(tmp_path) as client:
        await create(client, config)
        version = (await read(client)).get("config_version")
        assert version == "1"
        payload = {"expected_config_version": version, "vault": {**config["vault"], "name": "Next"}}
        result = await update(client, payload)
        assert result.status_code == 200, result.text
        assert result.json()["config_version"] == "2"
        repeated = await update(client, payload)
        assert repeated.status_code == 409, repeated.text
        assert "stale_vault_config" in repeated.text


async def test_get_vault_config_returns_the_version_its_services_were_built_from(
    config,
    pg_dsn,
    tmp_path,
):
    async with serving(tmp_path) as client:
        await create(client, config)
        assert (await read(client)).get("config_version") == "1"
        result = await update(client, {"vault": {**config["vault"], "name": "Next"}})
        assert result.status_code == 200, result.text
        assert (await read(client))["config_version"] == "2"
        await other_writer(pg_dsn, name="Other")
        assert (await read(client))["config_version"] == "2"
        await get_vault_registry_service().reload_vault(VAULT)
        assert (await read(client))["config_version"] == "3"


async def test_dry_run_reports_a_stale_expected_config_version_as_a_warning(config, tmp_path):
    async with serving(tmp_path) as client:
        await create(client, config)
        result = await update(client, {"expected_config_version": "12", "dry_run": True})
        assert result.status_code == 200, result.text
        output = result.json()
        assert output["status"] == "previewed"
        assert output.get("config_version") == "1"
        (warning,) = output["warnings"]
        assert warning == (
            "Expected vault configuration version 12; current version is 1; "
            "force does not override this"
        )


async def test_malformed_supplied_config_versions_are_refused_on_both_wire_surfaces(
    config, connection, tmp_path
):
    from mcp.types import TextContent

    from sage.mcp_server import mcp

    async with serving(tmp_path) as client:
        await create(client, config)
        before = await row(connection)
        for dry_run in (True, False):
            for malformed in (None, 1, True, {}, [], "", "0", "01", "1\n", "-1"):
                parameters = {
                    "expected_config_version": malformed,
                    "dry_run": dry_run,
                    "timing": {"enabled": False},
                }
                rest = await update(client, parameters)
                assert rest.status_code == 400, rest.text
                assert rest.json()["code"] == "vault_config_validation_error"
                (reply,) = await mcp.call_tool(
                    "update_vault_config", {"vault_id": VAULT, **parameters}
                )
                assert isinstance(reply, TextContent), reply
                payload = json.loads(reply.text)
                assert payload["error"] == "vault_config_validation_error", payload
                assert await row(connection) == before

        (preview,) = await mcp.call_tool(
            "update_vault_config", {"vault_id": VAULT, "dry_run": True}
        )
        assert json.loads(preview.text)["status"] == "previewed"
        assert await row(connection) == before


async def test_commit_then_failed_install_leaves_row_and_reload_serves_it(
    connection,
    config,
    tmp_path,
    monkeypatch,
):
    async with serving(tmp_path) as client:
        await create(client, config)
        install = getattr(mcp_init, "install_vault_in_registry", None)
        assert install is not None, "the base reload does not separate build and install"

        async def failed_install(*args, **kwargs):
            raise RuntimeError("install failed")

        service = _vaults.get(VAULT).vault_config_service
        with monkeypatch.context() as patch:
            patch.setattr(mcp_init, "install_vault_in_registry", failed_install)
            with pytest.raises(RuntimeError, match="install failed"):
                await service.update_config(
                    VAULT,
                    UpdateVaultConfigRequest(vault={**config["vault"], "name": "Committed"}),
                    False,
                )
        stored, generation = await row(connection)
        assert (stored["vault"]["name"], generation) == ("Committed", 2)
        assert (await read(client))["vault"]["name"] == config["vault"]["name"]
        await get_vault_registry_service().reload_vault(VAULT)
        assert (await read(client))["vault"]["name"] == "Committed"


async def test_reload_reads_the_row_another_process_committed(connection, config, pg_dsn, tmp_path):
    async with serving(tmp_path) as client:
        await create(client, config)
        await other_writer(pg_dsn, name="Other")
        registry = get_vault_registry_service()
        await registry.reload_vault(VAULT)
        assert (await read(client))["vault"]["name"] == "Other"
        await connection.execute("DELETE FROM b3_vault.vault_config")
        with pytest.raises(Exception) as error:
            await registry.reload_vault(VAULT)
        assert type(error.value).__name__ == "VaultNotFoundError"
        assert VAULT not in _vaults


async def test_every_top_level_section_is_updatable_except_vault_id(config, tmp_path):
    assert set(VaultConfig.model_fields) == (
        set(UpdateVaultConfigRequest.model_fields) - {"dry_run", "expected_config_version"}
    )
    async with serving(tmp_path) as client:
        await create(client, config)
        result = await update(client, {"timing": {"enabled": False}})
        assert result.status_code == 200, result.text
        assert (await read(client))["timing"]["enabled"] is False
        result = await update(client, {"vault": {**config["vault"], "id": "other"}})
        assert result.status_code == 400, result.text
        assert "vault.id cannot be changed" in result.text


async def test_no_runtime_read_of_a_legacy_config(
    connection,
    config,
    tmp_path,
    monkeypatch,
):
    for legacy_present in (False, True):
        if legacy_present:
            legacy_file(tmp_path, config)
        with monkeypatch.context() as patch:
            reads = forbid_legacy_reads(patch)
            async with serving(tmp_path) as client:
                assert _vaults.get(VAULT) is None
                assert (await client.get(f"/sage_vaults/{VAULT}/config")).status_code == 404
            assert reads == []
        assert await row(connection) is None

    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    second = deepcopy(config)
    second["vault"].update(
        storage_root=str(scratch_root / VAULT / "sources"),
        brain_root=str(scratch_root / VAULT / "brain"),
    )
    async with serving(scratch_root) as client:
        await create(client, second)
    config["vault"]["name"] = "Do not serve this file"
    legacy_file(tmp_path, config)
    reads = forbid_legacy_reads(monkeypatch)
    async with serving(tmp_path) as client:
        assert (await read(client))["vault"]["name"] == second["vault"]["name"]
    assert reads == []


async def test_delete_vault_removes_trees_first_and_schema_last(
    connection,
    config,
    tmp_path,
    monkeypatch,
):
    from sage.maintenance.delete_vault import delete_vault

    async with serving(tmp_path) as client:
        await create(client, config)
    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    source = mcp_init.resolve_stack_vault_source_store(
        mcp_init.get_stack_config(), vault_root=tmp_path
    )
    drop_schema = provisioner.drop_vault_schema
    observations = []

    async def drop(vault):
        observations.append((tmp_path / VAULT).exists())
        if len(observations) == 1:
            raise RuntimeError("interrupted before dropping schema")
        await drop_schema(vault)

    monkeypatch.setattr(provisioner, "drop_vault_schema", drop)

    async def delete():
        return await delete_vault(
            vault_id=VAULT,
            source_store=source,
            provisioner=provisioner,
            vault_root=tmp_path,
            snapshot_dir=tmp_path / "audit",
            reason="fixture",
            apply=True,
            snapshot=False,
            input_fn=lambda _: VAULT,
        )

    assert await delete() == 4
    assert observations == [False]
    assert await row(connection) is not None
    assert await delete() == 0
    assert observations == [False, False]
    assert await row(connection) is None


async def test_maintenance_command_refuses_a_schema_with_no_row(
    connection,
    config,
    tmp_path,
    monkeypatch,
    capsys,
):
    from sage import storage_binding
    from sage.maintenance import purge_cloud, reabstract_cloud

    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    monkeypatch.setattr(
        storage_binding, "build_stack_storage_provisioner", lambda *a, **kw: provisioner
    )
    stack = mcp_init.get_stack_config()
    monkeypatch.setattr(purge_cloud, "_config_from_env", lambda _: stack)
    monkeypatch.setattr(reabstract_cloud, "_config_from_env", lambda _: stack)
    monkeypatch.setattr(
        mcp_init,
        "resolve_stack_vault_source_store",
        lambda *args, **kwargs: pytest.fail("runtime read a legacy declaration"),
    )
    import sage.vault_source_binding as source_binding

    monkeypatch.setattr(
        source_binding,
        "build_stack_vault_source_store",
        lambda *args, **kwargs: pytest.fail("runtime resolved legacy config"),
    )
    await bootstrap_schema(connection, schema=VAULT)
    legacy_file(tmp_path, config)
    request = {"SAGE_PURGE_DOCUMENT_ID": "unused", "SAGE_PURGE_REASON": "fixture"}
    assert await purge_cloud._run_cloud(command="purge_document", vault_id=VAULT, env=request) == 2
    assert (
        await reabstract_cloud._run_cloud(
            vault_id=VAULT,
            statuses=frozenset(),
            limit=None,
            reason="fixture",
            apply=False,
            env={},
        )
        == 2
    )
    assert capsys.readouterr().err.count(VAULT) == 2


@pytest.mark.parametrize("module", ["convert_vault", "convert_vault_cloud"])
def test_conversion_command_is_gone(module):
    assert importlib.util.find_spec(f"sage.maintenance.{module}") is None


def test_no_sage_module_reads_a_vault_config_file():
    root = Path(__file__).resolve().parents[2] / "sage"
    violations = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        excluded = set()
        if path.relative_to(root).as_posix() == "services/maintenance.py":
            for method in ast.walk(tree):
                if (
                    not isinstance(method, ast.AsyncFunctionDef)
                    or method.name != "verify_vault_source_files"
                ):
                    continue
                # Allow exactly the historical filename's use as an exclusion.
                # A second use, including a read via the name, fails this guard.
                expected = ast.parse('legacy_config_name = "vault_config.yaml"').body[0]
                use = ast.parse(
                    "names: dict[str, list[str]] = {legacy_config_name: [legacy_config_name]}"
                ).body[0]
                nodes = list(ast.walk(method))
                references = [
                    n for n in nodes if isinstance(n, ast.Name) and n.id == "legacy_config_name"
                ]
                if len(references) == 3 and any(ast.dump(n) == ast.dump(use) for n in nodes):
                    for n in nodes:
                        if ast.dump(n) == ast.dump(expected):
                            excluded.add(n.value)
        for node in ast.walk(tree):
            if node in excluded:
                continue
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "vault_config.yaml" in node.value
            ) or (
                isinstance(node, ast.ImportFrom)
                and any(
                    alias.name in {"load_vault_config", "warn_on_retired_sections"}
                    for alias in node.names
                )
            ):
                violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not violations, violations


@asynccontextmanager
async def paused_config_call(monkeypatch, owner, method, *, before=False):
    """Stop the first matching call either side of the real operation."""
    paused, resume = asyncio.Event(), asyncio.Event()
    original = getattr(owner, method)

    async def pause(*args, **kwargs):
        if paused.is_set() or (
            method == "read_vault_config" and not kwargs.get("include_definitions")
        ):
            return await original(*args, **kwargs)
        if not before:
            result = await original(*args, **kwargs)
        paused.set()
        await resume.wait()
        return await original(*args, **kwargs) if before else result

    monkeypatch.setattr(owner, method, pause)
    try:
        yield paused, resume
    finally:
        resume.set()


async def test_config_update_locks_documents_before_definitions(
    connection, config, tmp_path, pg_dsn, monkeypatch
):
    from tests.sage.test_tier3_unique_activation import _doc_types

    async with (
        serving(tmp_path) as client,
        await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as observer,
    ):
        await create(client, config)
        body = {
            "document_types": _doc_types(unique=True),
            "edge_type_registry": {
                "entries": [
                    dict(
                        edge_type="custom",
                        resolution_policy="none",
                        description="Related",
                        writable=True,
                    )
                ]
            },
        }
        async with (
            asyncio.timeout(30),
            asyncio.TaskGroup() as tasks,
            paused_config_call(
                monkeypatch, get_vault_registry_service(), "build_config_replacement"
            ) as (paused, resume),
        ):
            update = tasks.create_task(client.put(f"/sage_vaults/{VAULT}/config", json=body))
            await paused.wait()
            assert not resume.is_set() and not update.done()
            async with connection.transaction():
                await connection.execute("SET LOCAL lock_timeout = '2s'")
                await connection.execute("LOCK TABLE b3_vault.documents IN ACCESS EXCLUSIVE MODE")
                resume.set()
                deadline = asyncio.get_running_loop().time() + 10
                while not update.done() and asyncio.get_running_loop().time() < deadline:
                    waiting = await observer.execute("""
                        SELECT 1 FROM pg_locks JOIN pg_stat_activity USING (pid)
                        WHERE relation = 'b3_vault.documents'::regclass AND NOT granted
                        AND query LIKE '%CREATE UNIQUE INDEX%'
                    """)
                    if await waiting.fetchone():
                        break
                    await asyncio.sleep(0.02)
                else:
                    # The only conclusive no-wait path is an update that already
                    # committed without needing the locked documents table.
                    assert (await row(observer))[1] == 2, "update never reached the index build"
                await connection.execute(
                    "LOCK TABLE b3_vault.edge_type_definitions IN SHARE ROW EXCLUSIVE MODE"
                )
        assert update.result().status_code == 200, update.result().text
        assert await _vaults[VAULT].graph_store.tier3_unique_index_exists("ticket", "ticket_id")
        definition = await connection.execute(
            "SELECT origin FROM b3_vault.edge_type_definitions WHERE name = 'custom'"
        )
        assert await definition.fetchone() == ("auxiliary",)


async def test_losing_create_builds_no_unique_index(connection, config, tmp_path):
    from sage.api.errors import VaultAlreadyExistsError
    from tests.sage.test_tier3_unique_activation import _declared_unique_keys, _doc_types

    async with serving(tmp_path):
        entered = asyncio.Barrier(2)
        won = asyncio.Event()
        winner_registry = {}

        async def initialize_first(candidate, **kwargs):
            await entered.wait()
            assert not _declared_unique_keys(candidate.model_dump())
            return await mcp_init.initialize_services(candidate, **kwargs)

        async def initialize_second(candidate, **kwargs):
            await entered.wait()
            await won.wait()
            assert _declared_unique_keys(candidate.model_dump()) == ["ticket_id"]
            return await mcp_init.initialize_services(candidate, **kwargs)

        first = VaultRegistryService(winner_registry, initialize_first)
        second = VaultRegistryService({}, initialize_second)
        try:
            async with asyncio.timeout(30):
                loser = asyncio.create_task(
                    second.create_vault(
                        CreateVaultRequest(
                            config={**config, "document_types": _doc_types(unique=True)}
                        )
                    )
                )
                try:
                    await first.create_vault(
                        CreateVaultRequest(
                            config={**config, "document_types": _doc_types(unique=False)}
                        )
                    )
                    won.set()
                    with pytest.raises(VaultAlreadyExistsError) as error:
                        await loser
                    assert isinstance(error.value.__cause__, psycopg.errors.UniqueViolation)
                    assert error.value.__cause__.diag.constraint_name == "vault_config_pkey"
                    assert (await row(connection))[1] == 1
                    assert not await winner_registry[VAULT].graph_store.tier3_unique_index_exists(
                        "ticket", "ticket_id"
                    )
                finally:
                    loser.cancel()
                    await asyncio.gather(loser, return_exceptions=True)
        finally:
            for services in winner_registry.values():
                await mcp_init.close_vault_services(services)


async def _config_tool(name, parameters):
    from sage.mcp_server import mcp

    (reply,) = await mcp.call_tool(name, parameters)
    return json.loads(reply.text)


def _assert_unknown_key(payload, code, path):
    assert payload[code] == "vault_config_validation_error", payload
    assert payload["detail"]["errors"] == [f"{path}: Extra inputs are not permitted"]


@pytest.mark.parametrize("path", ["bogus_section", "vault.timezon"])
async def test_unknown_configuration_keys_are_refused_on_create_on_both_wire_surfaces(
    config, connection, tmp_path, path
):
    if path == "bogus_section":
        config[path] = {}
    else:
        config["vault"]["timezon"] = "UTC"
    async with serving(tmp_path) as client:
        body = {"config": config}
        rest = await client.post("/sage_vaults", json=body)
        assert rest.status_code == 400, rest.text
        _assert_unknown_key(rest.json(), "code", path)
        _assert_unknown_key(await _config_tool("create_vault", body), "error", path)
        assert await row(connection) is None
        listing = await client.get("/sage_vaults")
        assert listing.status_code == 200 and VAULT not in listing.text
        assert not (tmp_path / VAULT / "brain").exists()
        assert not (tmp_path / VAULT / "sources").exists()


@pytest.mark.parametrize(
    "section,key", [("vault", "timezon"), ("lifecycle", "zz"), ("abstraction", "zz")]
)
async def test_unknown_configuration_keys_are_refused_on_update_on_both_wire_surfaces(
    config, connection, tmp_path, section, key
):
    async with serving(tmp_path) as client:
        await create(client, config)
        before = await row(connection)
        served = await read(client)
        for dry_run in (True, False):
            body = {section: {**served[section], key: 1}, "dry_run": dry_run}
            rest = await update(client, body)
            assert rest.status_code == 400, rest.text
            _assert_unknown_key(rest.json(), "code", f"{section}.{key}")
            assert await row(connection) == before
            assert await read(client) == served
            reply = await _config_tool("update_vault_config", {"vault_id": VAULT, **body})
            _assert_unknown_key(reply, "error", f"{section}.{key}")
            assert await row(connection) == before
            assert await read(client) == served


async def test_a_served_configuration_can_be_sent_back(config, connection, tmp_path):
    async with serving(tmp_path) as client:
        await create(client, config)
        served = await read(client)
        assert "config_version" in served
        sections = {k: v for k, v in served.items() if k != "config_version"}
        for key, value in sections.items():
            body = {key: value, "dry_run": True}
            preview = await update(client, body)
            assert preview.json()["status"] == "previewed", preview.text
            reply = await _config_tool("update_vault_config", {"vault_id": VAULT, **body})
            assert reply["status"] == "previewed", reply
        result = await update(client, sections)
        assert result.json()["status"] == "updated", result.text
        for name in ("rest_copy", "mcp_copy"):
            copied = deepcopy(served)
            copied["vault"].update(
                id=name,
                storage_root=str(tmp_path / name / "sources"),
                brain_root=str(tmp_path / name / "brain"),
            )
            if name == "rest_copy":
                await create(client, copied)
            else:
                reply = await _config_tool("create_vault", {"config": copied})
                assert "config_version" not in reply["config"]
            assert "config_version" not in (await row(connection, name))[0]


async def test_a_stored_configuration_with_unknown_keys_still_loads_and_updates(
    config, connection, tmp_path
):
    def check(data):
        assert "bogus_section" not in data
        assert "legacy_field" not in data["vault"]
        assert "provider" not in data["abstraction"]

    async with serving(tmp_path) as client:
        await create(client, config)
        stale, generation = await row(connection)
        stale["bogus_section"] = {}
        stale["vault"]["legacy_field"] = 1
        stale["abstraction"]["provider"] = "old"
        await connection.execute("UPDATE b3_vault.vault_config SET config=%s", (Jsonb(stale),))
        await get_vault_registry_service().reload_vault(VAULT)
        check(await read(client))
        body = {"timing": {"enabled": False}}
        assert (await update(client, {**body, "dry_run": True})).json()["status"] == "previewed"
        assert await row(connection) == (stale, generation)
        assert (await update(client, body)).json()["status"] == "updated"
        check((await row(connection))[0])


async def test_a_vault_section_without_its_id_is_refused(config: dict, tmp_path: Path) -> None:
    async with serving(tmp_path) as client:
        await create(client, config)
        vault = (await read(client))["vault"]
        del vault["id"]
        result = await update(client, {"vault": vault})
        assert result.status_code == 400, result.text
        assert "vault.id cannot be changed" in result.text


async def test_create_answers_201_when_an_update_installs_the_next_generation_before_its_count(
    connection, config, tmp_path, monkeypatch
):
    async with serving(tmp_path) as client:
        async with (
            asyncio.timeout(30),
            paused_config_call(
                monkeypatch, mcp_init, "reconcile_declared_unique_indexes", before=False
            ) as (paused, resume),
        ):
            pending = asyncio.create_task(client.post("/sage_vaults", json={"config": config}))
            try:
                await paused.wait()
                assert (await row(connection))[1] == 1
                first = _vaults[VAULT]
                assert first.config_generation == 1
                changed = await update(client, {"timing": {"enabled": False}})
                assert changed.status_code == 200, changed.text
                stored, generation = await row(connection)
                assert generation == 2 and stored["timing"]["enabled"] is False
                assert _vaults[VAULT] is not first
                resume.set()
                response = await pending
            finally:
                resume.set()
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        assert response.status_code == 201, response.text
        assert response.json()["document_count"] == 0
        assert response.json()["id"] == VAULT
        assert (await read(client))["timing"]["enabled"] is False
        assert _vaults[VAULT].config_generation == 2
        assert await row(connection) == (stored, generation)


async def test_ordinary_create_reports_zero_documents(connection, config, tmp_path):
    async with serving(tmp_path) as client:
        result = await create(client, config)
        assert result["document_count"] == 0
        assert result["id"] == VAULT
        assert (await row(connection))[1] == 1


async def test_duplicate_create_is_refused_with_vault_already_exists(connection, config, tmp_path):
    async with serving(tmp_path) as client:
        await create(client, config)
        original = await row(connection)
        response = await client.post("/sage_vaults", json={"config": config})
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "vault_already_exists"
        assert await row(connection) == original


async def test_create_count_failure_precedes_publication(connection, config, tmp_path, monkeypatch):
    from sage.storage.postgres.graph_store import PostgresGraphStore

    async with serving(tmp_path) as client:
        original = PostgresGraphStore.get_total_document_count
        stores = []

        async def fail(store):
            stores.append(store)
            raise RuntimeError("count unavailable")

        monkeypatch.setattr(PostgresGraphStore, "get_total_document_count", fail)
        with pytest.raises(RuntimeError, match="count unavailable"):
            await create(client, config)
        assert await row(connection) is None
        assert VAULT not in _vaults
        assert len(stores) == 1
        with pytest.raises(RuntimeError, match="PostgresGraphStore is closed"):
            await original(stores[0])
        assert stores[0]._pool.closed
        assert not Path(config["vault"]["storage_root"]).exists()
        assert not Path(config["vault"]["brain_root"]).exists()


async def test_cancelled_create_count_closes_only_uninstalled_services(
    connection, config, tmp_path, monkeypatch
):
    from sage.storage.postgres.graph_store import PostgresGraphStore

    count = PostgresGraphStore.get_total_document_count
    entered = asyncio.Event()
    stores = []

    async def block(store):
        stores.append(store)
        entered.set()
        await asyncio.Event().wait()

    async with serving(tmp_path) as client, asyncio.timeout(30):
        monkeypatch.setattr(PostgresGraphStore, "get_total_document_count", block)
        pending = asyncio.create_task(create(client, config))
        try:
            await entered.wait()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert await row(connection) is None
        assert VAULT not in _vaults
        assert len(stores) == 1
        with pytest.raises(RuntimeError, match="PostgresGraphStore is closed"):
            await count(stores[0])
        assert stores[0]._pool.closed
        assert not Path(config["vault"]["storage_root"]).exists()
        assert not Path(config["vault"]["brain_root"]).exists()


def _roots(config):
    return [Path(config["vault"][key]) for key in ("storage_root", "brain_root")]


async def _race_creates(client, config, connection, monkeypatch, stage):
    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage.tier3_uniqueness import Tier3UniqueIndexBlockedError

    writer = get_vault_registry_service()
    provisioner = type(writer._provisioner())
    entered, resume, checked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_build = writer._initialize_services
    built = []
    original_count = PostgresGraphStore.get_total_document_count
    original_insert = provisioner.insert_vault_config
    original_list = provisioner.list_vault_schemas

    async def pause():
        entered.set()
        await resume.wait()

    async def build(*args, **kwargs):
        if not entered.is_set() and stage in {"success", "mcp", "build"}:
            await pause()
            if stage == "build":
                raise RuntimeError("first build failed")
        services = await original_build(*args, **kwargs)
        built.append(services)
        return services

    async def count(store):
        if stage == "count" and not entered.is_set():
            await pause()
            raise RuntimeError("first count failed")
        return await original_count(store)

    async def insert(*args, **kwargs):
        if stage == "index" and not entered.is_set():
            await pause()
            raise Tier3UniqueIndexBlockedError("note", "key", "blocked")
        return await original_insert(*args, **kwargs)

    async def observe(*args, **kwargs):
        if entered.is_set():
            checked.set()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(writer, "_initialize_services", build)
    monkeypatch.setattr(PostgresGraphStore, "get_total_document_count", count)
    monkeypatch.setattr(provisioner, "insert_vault_config", insert)
    monkeypatch.setattr(provisioner, "list_vault_schemas", observe)

    async def contender():
        if stage == "mcp":
            return await _config_tool("create_vault", {"config": deepcopy(config)})
        return await client.post("/sage_vaults", json={"config": config})

    async with asyncio.timeout(30):
        first = asyncio.create_task(client.post("/sage_vaults", json={"config": config}))
        tasks = [first]
        try:
            await entered.wait()
            assert all(root.is_dir() for root in _roots(config))
            assert await row(connection) is None and VAULT not in _vaults
            second = asyncio.create_task(contender())
            tasks.append(second)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(checked.wait(), 1)
            assert not second.done()
            resume.set()
            if stage in {"build", "count"}:
                with pytest.raises(RuntimeError, match=f"first {stage} failed"):
                    await first
            elif stage == "index":
                refusal = await first
                assert refusal.json()["code"] == "tier3_unique_activation_blocked", refusal.text
            else:
                assert (await first).status_code == 201
            result = await second
            assert checked.is_set()
        finally:
            resume.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    assert (await row(connection))[1] == 1
    assert _vaults[VAULT] is built[-1]
    if stage in {"success", "mcp"}:
        assert len(built) == 1
        if stage == "mcp":
            assert result["error"] == "vault_already_exists"
        else:
            assert result.status_code == 409 and result.json()["code"] == "vault_already_exists"
    else:
        assert result.status_code == 201 and result.json()["document_count"] == 0
        if stage != "build":
            assert len(built) == 2 and built[0].graph_store._pool.closed
        sources, brain = _roots(config)
        assert sources.is_dir() and brain.is_dir()
        await read(client)
        (sources / "winner.md").write_text("# Winner\n\nContent after retry.")
        ingested = await _config_tool(
            "ingest_document", {"vault_id": VAULT, "source": "winner.md", "source_type": "markdown"}
        )
        assert "id" in ingested, ingested
        assert await original_count(built[-1].graph_store) == 1
    assert writer._create_locks == {}


@pytest.mark.parametrize("stage", ["success", "mcp", "build", "index"])
async def test_same_id_waits_before_existence_check(
    connection, config, tmp_path, monkeypatch, stage
):
    async with serving(tmp_path) as client:
        await _race_creates(client, config, connection, monkeypatch, stage)


async def test_count_failure_lets_a_waiting_creator_succeed(
    connection, config, tmp_path, monkeypatch
):
    async with serving(tmp_path) as client:
        await _race_creates(client, config, connection, monkeypatch, "count")


async def test_idle_create_lock_retired(config, tmp_path, monkeypatch):
    from sage.api.errors import VaultAlreadyExistsError

    async with serving(tmp_path), asyncio.timeout(15):
        writer = get_vault_registry_service()
        async with paused_config_call(
            monkeypatch, type(writer._provisioner()), "insert_vault_config", before=True
        ) as (paused, resume):

            async def request():
                return await writer.create_vault(CreateVaultRequest(config=deepcopy(config)))

            first = asyncio.create_task(request())
            await paused.wait()
            second = asyncio.create_task(request())
            try:
                await asyncio.sleep(0)
                table = getattr(writer, "_create_locks", None)
                assert table is not None and VAULT in table
            finally:
                resume.set()
                results = await asyncio.gather(first, second, return_exceptions=True)
            assert results[0].id == VAULT and isinstance(results[1], VaultAlreadyExistsError)
            assert table == {}


@pytest.mark.parametrize("failure", [psycopg.OperationalError, asyncio.CancelledError])
@pytest.mark.parametrize("committed", [False, True])
async def test_uncertain_insert_preserves_roots(
    connection, config, tmp_path, monkeypatch, failure, committed
):
    from sage.api.errors import VaultAlreadyExistsError

    async with serving(tmp_path):
        opened = []

        async def initialize(*args, **kwargs):
            services = await mcp_init.initialize_services(*args, **kwargs)
            opened.append(services)
            return services

        writer = VaultRegistryService({}, initialize)
        cls = type(writer._provisioner())
        insert = cls.insert_vault_config
        error = failure("insert interrupted")

        async def fault(*args, **kw):
            if committed:
                await insert(*args, **kw)
            raise error

        monkeypatch.setattr(cls, "insert_vault_config", fault)
        with pytest.raises(failure) as caught:
            await writer.create_vault(CreateVaultRequest(config=deepcopy(config)))
        assert caught.value is error
        assert opened[0].graph_store._pool.closed
        assert bool(await row(connection)) == committed
        assert all(p.is_dir() for p in _roots(config))
        if committed:
            with pytest.raises(VaultAlreadyExistsError):
                await writer.create_vault(CreateVaultRequest(config=deepcopy(config)))


async def test_distinct_unique_violation_removes_roots(config, tmp_path, monkeypatch):
    async with serving(tmp_path):
        writer = get_vault_registry_service()
        failure = psycopg.errors.UniqueViolation("another index")

        async def fail(*args, **kwargs):
            assert all(p.is_dir() for p in _roots(config))
            raise failure

        monkeypatch.setattr(type(writer._provisioner()), "insert_vault_config", fail)
        with pytest.raises(psycopg.errors.UniqueViolation) as caught:
            await writer.create_vault(CreateVaultRequest(config=config))
        assert caught.value is failure
        assert not any(p.exists() for p in _roots(config))


async def test_primary_key_loser_keeps_roots_it_created(config, tmp_path, monkeypatch):
    from sage.api.errors import VaultAlreadyExistsError

    async with serving(tmp_path):
        writer = get_vault_registry_service()
        cls = type(writer._provisioner())
        insert = cls.insert_vault_config

        async def race(*args, **kw):
            await insert(*args, **kw)
            return await insert(*args, **kw)

        monkeypatch.setattr(cls, "insert_vault_config", race)
        with pytest.raises(VaultAlreadyExistsError) as caught:
            await writer.create_vault(CreateVaultRequest(config=config))
        assert caught.value.__cause__.diag.constraint_name == "vault_config_pkey"
        assert all(p.is_dir() for p in _roots(config))


@pytest.mark.parametrize("stage", ["build", "index", "cancel"])
async def test_retry_after_private_create_failure(config, tmp_path, monkeypatch, stage):
    from sage.api.errors import Tier3UniqueActivationBlockedError
    from sage.storage.tier3_uniqueness import Tier3UniqueIndexBlockedError

    async with serving(tmp_path), asyncio.timeout(15):
        writer = get_vault_registry_service()
        entered = asyncio.Event()

        async def fail(*args, **kw):
            assert all(p.is_dir() for p in _roots(config))
            entered.set()
            if stage == "cancel":
                await asyncio.Event().wait()
            if stage == "index":
                raise Tier3UniqueIndexBlockedError("note", "key", "blocked")
            raise RuntimeError("build failed")

        async def request():
            return await writer.create_vault(CreateVaultRequest(config=deepcopy(config)))

        with monkeypatch.context() as patch:
            if stage == "index":
                patch.setattr(type(writer._provisioner()), "insert_vault_config", fail)
            else:
                patch.setattr(writer, "_initialize_services", fail)
            if stage == "cancel":
                task = asyncio.create_task(request())
                await entered.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(
                    Tier3UniqueActivationBlockedError if stage == "index" else RuntimeError
                ):
                    await request()
        assert entered.is_set()
        assert not any(p.exists() for p in _roots(config))
        assert (await request()).id == VAULT
        assert all(p.is_dir() for p in _roots(config))


async def test_distinct_ids_build_together(config, tmp_path):
    async with serving(tmp_path), asyncio.timeout(10):
        barrier = asyncio.Barrier(2)

        async def build(*args, **kw):
            await barrier.wait()
            raise RuntimeError("overlap")

        writer = VaultRegistryService({}, build)

        async def request(name):
            candidate = deepcopy(config)
            candidate["vault"].update(
                id=name,
                storage_root=str(tmp_path / name / "sources"),
                brain_root=str(tmp_path / name / "brain"),
            )
            with pytest.raises(RuntimeError, match="overlap"):
                await writer.create_vault(CreateVaultRequest(config=candidate))

        await asyncio.gather(request(VAULT), request(EMPTY))


async def test_create_forwards_nonzero_document_count(connection, config, tmp_path, monkeypatch):
    from sage.storage.postgres.graph_store import PostgresGraphStore

    async with serving(tmp_path) as client:

        async def measured(store):
            assert VAULT not in _vaults
            assert await row(connection) is None
            return 17

        monkeypatch.setattr(PostgresGraphStore, "get_total_document_count", measured)
        result = await create(client, config)
        assert result["document_count"] == 17


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("step", ["timing close", "worker stop"])
async def test_count_error_survives_cleanup_failure(
    connection, config, tmp_path, monkeypatch, caplog, failure, step
):
    from sage.services.ingestion import IngestionService
    from sage.storage.postgres.graph_store import PostgresGraphStore

    count = PostgresGraphStore.get_total_document_count
    stop_worker = IngestionService.stop_worker
    close_timing = mcp_init.SAGEServices.close_timing
    stores = []
    error = failure("original count failure")

    async def fail(store):
        stores.append(store)
        raise error

    async def broken_stop(service, *, restamp=True):
        await stop_worker(service)
        raise OSError("worker stop failed")

    def broken_close(services):
        close_timing(services)
        raise OSError("timing close failed")

    async with serving(tmp_path) as client:
        monkeypatch.setattr(PostgresGraphStore, "get_total_document_count", fail)
        if step == "worker stop":
            monkeypatch.setattr(IngestionService, "stop_worker", broken_stop)
        else:
            monkeypatch.setattr(mcp_init.SAGEServices, "close_timing", broken_close)
        with pytest.raises(failure) as caught:
            await create(client, config)
        assert caught.value is error
        assert any(
            rec.exc_info
            and isinstance(rec.exc_info[1], OSError)
            and str(rec.exc_info[1]) == f"{step} failed"
            for rec in caplog.records
        )
        assert VAULT not in _vaults
        assert await row(connection) is None
        assert len(stores) == 1
        with pytest.raises(RuntimeError, match="PostgresGraphStore is closed"):
            await count(stores[0])
        assert stores[0]._pool.closed


async def test_blocked_index_survives_timing_failure(config, tmp_path, monkeypatch, caplog):
    from sage.services.vault_registry import (
        Tier3UniqueActivationBlockedError,
        Tier3UniqueIndexBlockedError,
    )

    blocked = Tier3UniqueIndexBlockedError("note", "key", "blocked")
    close = mcp_init.SAGEServices.close_timing

    async def refuse(*args, **kwargs):
        raise blocked

    def fail(services):
        close(services)
        raise OSError("timing")

    async with serving(tmp_path):
        writer = VaultRegistryService({}, mcp_init.initialize_services)
        monkeypatch.setattr(type(writer._provisioner()), "insert_vault_config", refuse)
        monkeypatch.setattr(mcp_init.SAGEServices, "close_timing", fail)
        with pytest.raises(Tier3UniqueActivationBlockedError) as caught:
            await writer.create_vault(CreateVaultRequest(config=config))
        assert caught.value.__cause__ is blocked
        assert any(r.exc_info and str(r.exc_info[1]) == "timing" for r in caplog.records)


@pytest.mark.parametrize("existing", [False, True])
async def test_nested_create_removes_only_new_roots(config, tmp_path, existing):
    parent = tmp_path / VAULT
    config["vault"]["brain_root"] = str(parent)
    marker = parent / "keep"
    if existing:
        parent.mkdir()
        marker.write_text("original")

    async def fail(*args, **kwargs):
        assert all(root.is_dir() for root in _roots(config))
        raise RuntimeError("nested build failed")

    async with serving(tmp_path):
        writer = VaultRegistryService({}, fail)
        with pytest.raises(RuntimeError, match="nested build failed"):
            await writer.create_vault(CreateVaultRequest(config=config))
        assert not Path(config["vault"]["storage_root"]).exists()
        assert parent.exists() == existing
        if existing:
            assert marker.read_text() == "original"


_TEARDOWN_SITES = [
    "create_primary_key",
    "create_other_unique",
    "create_uncertain_insert",
    "registry_reload_install",
    "reload_install",
    "install_reconcile",
    "update_blocked_index",
    "update_write",
    "update_install",
]


@pytest.mark.parametrize("site", _TEARDOWN_SITES)
async def test_teardown_failure_keeps_the_original_error(
    config, tmp_path, monkeypatch, caplog, site
):
    """A failing timing close at each handler is logged, never delivered."""
    from sage.api.errors import VaultAlreadyExistsError

    close = mcp_init.SAGEServices.close_timing
    original = RuntimeError(f"{site} failed")

    def broken_close(services):
        close(services)
        raise OSError("timing close failed")

    async def raise_original(*args, **kwargs):
        raise original

    async with serving(tmp_path) as client:
        writer = get_vault_registry_service()
        provisioner = type(writer._provisioner())
        if not site.startswith("create"):
            await create(client, config)
        monkeypatch.setattr(mcp_init.SAGEServices, "close_timing", broken_close)

        if site == "create_primary_key":
            insert = provisioner.insert_vault_config

            async def race(*args, **kw):
                await insert(*args, **kw)
                return await insert(*args, **kw)

            monkeypatch.setattr(provisioner, "insert_vault_config", race)
            with pytest.raises(VaultAlreadyExistsError):
                await writer.create_vault(CreateVaultRequest(config=config))
        elif site.startswith("create"):
            if site == "create_other_unique":
                original = psycopg.errors.UniqueViolation("another index")
            monkeypatch.setattr(provisioner, "insert_vault_config", raise_original)
            with pytest.raises(type(original)) as caught:
                await writer.create_vault(CreateVaultRequest(config=config))
            assert caught.value is original
        elif site == "update_blocked_index":
            from sage.services.vault_registry import Tier3UniqueIndexBlockedError

            async def blocked(*args, **kwargs):
                raise Tier3UniqueIndexBlockedError("note", "key", "blocked")

            monkeypatch.setattr(provisioner, "update_vault_config", blocked)
            response = await update(client, {"timing": {"enabled": False}})
            assert response.status_code == 409, response.text
            assert "tier3_unique_activation_blocked" in response.text
        elif site.startswith("update"):
            if site == "update_write":
                monkeypatch.setattr(provisioner, "update_vault_config", raise_original)
            else:
                monkeypatch.setattr(
                    VaultRegistryService, "install_config_replacement", raise_original
                )
            with pytest.raises(RuntimeError) as caught:
                await update(client, {"timing": {"enabled": False}})
            assert caught.value is original
        else:
            if site == "install_reconcile":
                monkeypatch.setattr(mcp_init, "reconcile_declared_unique_indexes", raise_original)
            else:
                monkeypatch.setattr(mcp_init, "install_vault_in_registry", raise_original)
            with pytest.raises(RuntimeError) as caught:
                if site == "registry_reload_install":
                    await writer.reload_vault(VAULT)
                else:
                    await mcp_init.reload_vault_in_registry(
                        _vaults, VAULT, _vaults[VAULT].config, writer
                    )
            assert caught.value is original
        assert any(
            rec.exc_info and str(rec.exc_info[1]) == "timing close failed" for rec in caplog.records
        )
