"""Persistence and serving guarantees for vault declarations (CAS-ADR-063)."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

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
        "no stored configuration; the vault is not served "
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
        assert not await get_vault_registry_service().list_vaults()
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


async def convert(path, *, apply=False, legacy_reader=None):
    from importlib.util import find_spec

    assert find_spec("sage.maintenance.convert_vault"), "the base has no conversion command"
    from sage.maintenance.convert_vault import convert_vault

    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    return await convert_vault(
        provisioner,
        VAULT,
        legacy_reader or path.read_bytes,
        source=str(path),
        apply=apply,
    )


async def test_config_import_dry_run_changes_nothing(connection, config, tmp_path):
    await legacy_storage_schema(connection, VAULT)
    path = legacy_file(tmp_path, config)
    before = path.read_bytes()
    result = await convert(path)
    assert result.config_action == "would store"
    assert (
        result.fingerprint_before
        == result.fingerprint_after
        == VaultConfig.model_validate(config).fingerprint()
    )
    assert (
        await (await connection.execute("SELECT to_regclass('b3_vault.vault_config')")).fetchone()
    )[0] is None
    assert path.read_bytes() == before


async def test_config_import_stores_a_config_with_the_same_fingerprint(
    connection,
    config,
    tmp_path,
):
    await bootstrap_schema(connection, schema=VAULT)
    await connection.execute("DROP TABLE IF EXISTS b3_vault.vault_config")
    path = legacy_file(tmp_path, config)
    result = await convert(path, apply=True)
    assert result.config_action == "stored"
    document, generation = await row(connection)
    assert generation == 1
    assert (
        VaultConfig.model_validate(document).fingerprint()
        == VaultConfig.model_validate(config).fingerprint()
    )
    async with serving(tmp_path) as client:
        assert (await read(client))["config_version"] == "1"


@pytest.mark.parametrize("problem", ["different_id", "different_fingerprint"])
async def test_config_import_refuses_a_document_that_does_not_round_trip(
    problem,
    connection,
    config,
    tmp_path,
    monkeypatch,
):
    from importlib.util import find_spec

    assert find_spec("sage.maintenance.convert_vault"), "the base has no conversion command"
    from sage.maintenance import convert_vault

    await legacy_storage_schema(connection, VAULT)
    if problem == "different_id":
        config["vault"]["id"] = "wrong_vault"
    else:
        build_document = convert_vault.stored_config_document

        def wrong_document(validated):
            stored = build_document(validated)
            stored["vault"]["name"] = "Different effective config"
            return stored

        monkeypatch.setattr(convert_vault, "stored_config_document", wrong_document)
    path = legacy_file(tmp_path, config)
    with pytest.raises(ValueError, match="fingerprint|vault.id"):
        await convert(path, apply=True)
    assert await row(connection) is None


async def test_convert_vault_leaves_the_legacy_config_in_place(connection, config, tmp_path):
    await legacy_storage_schema(connection, VAULT)
    path = legacy_file(tmp_path, config)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    for apply, action in ((False, "would store"), (True, "stored"), (True, "already stored")):
        flags = ["--apply"] if apply else []
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "sage.maintenance.convert_vault",
            "--vault",
            VAULT,
            *flags,
            env={**os.environ, "SAGE_VAULT_ROOT": str(tmp_path)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(process.communicate(), timeout=15)
        assert process.returncode == 0, (out, err)
        report = json.loads(out)
        assert report["config_action"] == action
        expected_schema_action = {
            "would store": "would migrate",
            "stored": "migrated",
            "already stored": "already migrated",
        }[action]
        assert report["schema_action"] == expected_schema_action
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert list(path.parent.iterdir()) == [path]


async def test_convert_vault_repeat_run_ignores_the_legacy_config(connection, config, tmp_path):
    await legacy_storage_schema(connection, VAULT)
    path = legacy_file(tmp_path, config)
    await convert(path, apply=True)
    before = await row(connection)
    path.write_text("changed: legacy")

    def refuse():
        pytest.fail("read the legacy file for a vault with a stored row")

    for action in ("changed", "missing"):
        if action == "missing":
            path.unlink()
        replay = await convert(path, legacy_reader=refuse, apply=True)
        assert replay.config_action == "already stored"
        assert replay.schema_action == "already migrated"
        assert replay.legacy_sha256 is None
        assert await row(connection) == before


async def test_convert_vault_never_opens_the_vault_trees(
    connection, config, pg_dsn, tmp_path, monkeypatch
):
    from builtins import open as builtin_open
    from os import scandir

    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage.postgres.pool import pool_from_conninfo
    from tests.sage.test_traverse_anchors import _id, _seed_docs

    await legacy_storage_schema(connection, VAULT)
    path = legacy_file(tmp_path, config)
    source, target = _id("conversion_source"), _id("conversion_target")
    async with pool_from_conninfo(pg_dsn, search_path=f"{VAULT},public") as pool:
        await _seed_docs(PostgresGraphStore(pool), source, target)
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO edges (id, source_id, target_id, edge_type, created_at) "
                "VALUES (%s, %s, %s, 'references', %s)",
                (str(uuid4()), source, target, "2026-12-14T00:00:00+00:00"),
            )
    forbidden = {Path(config["vault"][key]) for key in ("storage_root", "brain_root")}

    def guard(original):
        def checked(candidate, *args, **kwargs):
            if isinstance(candidate, (Path, str)):
                assert not any(Path(candidate).is_relative_to(root) for root in forbidden), (
                    candidate
                )
            return original(candidate, *args, **kwargs)

        return checked

    with monkeypatch.context() as patches:
        patches.setattr("builtins.open", guard(builtin_open))
        patches.setattr("os.scandir", guard(scandir))
        for method in ("open", "mkdir", "iterdir", "stat"):
            patches.setattr(Path, method, guard(getattr(Path, method)))
        result = await convert(path, apply=True)
    assert result.config_action == "stored"
    assert len(result.samples) == 2
    assert all(sample["status"] == "matched" for sample in result.samples)
    assert all(not path.exists() for path in forbidden)
    assert await (
        await connection.execute("SELECT to_regclass('b3_vault.edge_type_definitions')")
    ).fetchone() == ("b3_vault.edge_type_definitions",)


async def test_hosted_config_import_reads_the_config_item_and_leaves_it(
    connection,
    config,
    tmp_path,
    monkeypatch,
    capsys,
):
    from importlib.util import find_spec

    assert find_spec("sage.maintenance.convert_vault_cloud"), "the base has no hosted conversion"
    from sage.maintenance import convert_vault_cloud

    await legacy_storage_schema(connection, VAULT)
    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    legacy = legacy_file(tmp_path, config).read_bytes()

    class Graph:
        def __init__(self):
            self.reads = []
            self.items = {VAULT: (legacy, 1)}

        def read_config_bytes(self, vault_id):
            self.reads.append(vault_id)
            return self.items[vault_id][0]

    graph = Graph()
    env = {"SAGE_CONVERT_VAULT_ID": VAULT}

    async def run():
        return await convert_vault_cloud.run_with_bindings(
            env,
            provisioner=provisioner,
            client=graph,
        )

    assert await run() == 0
    assert "would store" in capsys.readouterr().out
    assert graph.reads == [VAULT]
    assert await row(connection) is None
    env["SAGE_CONVERT_APPLY"] = "true"
    assert await run() != 0
    assert VAULT in capsys.readouterr().out
    assert graph.reads == [VAULT]
    env["SAGE_CONVERT_CONFIRM"] = VAULT
    assert await run() == 0
    assert "stored" in capsys.readouterr().out
    assert graph.reads == [VAULT, VAULT]
    stored = await row(connection)
    assert stored[1] == 1
    assert await run() == 0
    assert json.loads(capsys.readouterr().out)["config_action"] == "already stored"
    assert await row(connection) == stored
    assert graph.reads == [VAULT, VAULT]
    assert graph.items == {VAULT: (legacy, 1)}


@pytest.mark.parametrize("module", ["convert_vault", "convert_vault_cloud"])
def test_conversion_command_is_gone(module):
    assert importlib.util.find_spec(f"sage.maintenance.{module}") is None


def test_no_sage_module_reads_a_vault_config_file():
    root = Path(__file__).resolve().parents[2] / "sage"
    violations = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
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
