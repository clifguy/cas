"""Configuration owns auxiliary definitions and their transaction (CAS-ADR-063)."""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from sage import mcp_init
from sage.adapters.interfaces import EdgeTypeNotWritable
from sage.mcp_server import _vaults, get_vault_registry_service, mcp
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from sage.storage_binding import PostgresVaultStorageProvisioner
from tests.sage.test_edge_type_discovery import _read_vocabulary
from tests.sage.test_edge_type_enforcement import definitions, edge, staging
from tests.sage.test_traverse_anchors import _id, _seed_docs
from tests.sage.test_vault_config_postgres import VAULT, create, read, row, serving
from tests.sage.test_vault_config_postgres import config as config_fixture
from tests.sage.test_vault_config_postgres import connection as postgres_connection

config = config_fixture
connection = postgres_connection

BASE = f"/sage_vaults/{VAULT}"


def declaration(
    name="custom", policy="none", *, description="Connects related documents.", writable=True
):
    return dict(
        edge_type=name, description=description, resolution_policy=policy, writable=writable
    )


def package(*entries):
    return {"edge_type_registry": {"entries": list(entries)}}


async def declare(client, *entries, vault_id=VAULT, force=False, **sections):
    return await client.put(
        f"/sage_vaults/{vault_id}/config",
        params={"force": force},
        json={**package(*entries), **sections},
    )


async def set_entries(client, *entries, **kwargs):
    response = await declare(client, *entries, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


async def insert_external(connection, name="custom", policy="none"):
    await connection.execute(
        sql.SQL(
            "INSERT INTO {} (name, resolution_policy, origin, writable, description) "
            "VALUES (%s, %s, 'auxiliary', true, %s)"
        ).format(sql.Identifier(VAULT, "edge_type_definitions")),
        (name, policy, declaration()["description"]),
    )


async def state(connection):
    return await row(connection), await definitions(connection, VAULT)


def refuse(response, code, status=409):
    assert response.status_code == status, response.text
    result = response.json()
    assert result["code"] == code, result
    return result["detail"]


async def write_edge(client, name="custom", *, policy="none", vault_id=VAULT):
    source, target = _id("source"), _id("target")
    item = dict(edge_type=name, source_id=source, target_id=target)
    if policy in ("transitive_source", "transitive_both"):
        item["source_valid_from_version"] = source
    if policy in ("transitive_target", "transitive_both"):
        item["target_valid_from_version"] = target
    response = await client.post(f"/sage_vaults/{vault_id}/edges", json={"items": [item]})
    assert response.status_code == 200, response.text
    (result,) = response.json()["results"]
    return result


async def seed(vault_id=VAULT):
    store = _vaults[vault_id].graph_store
    await _seed_docs(store, _id("source"), _id("target"))
    return store


@pytest.fixture
def provision_client(config, tmp_path):
    @asynccontextmanager
    async def provision():
        async with serving(tmp_path) as transport:
            await create(transport, config)
            yield transport

    return provision


async def test_update_without_the_section_leaves_definitions_untouched(
    provision_client, connection
):
    async with provision_client() as client:
        await insert_external(connection)
        before = await definitions(connection, VAULT)
        response = await client.put(f"{BASE}/config", json={"timing": {"enabled": False}})
        assert response.status_code == 200, response.text
        assert response.json()["config_version"] == "2"
        assert await definitions(connection, VAULT) == before


async def test_destructive_change_still_needs_force(provision_client, config):
    async with provision_client() as client:
        from pathlib import Path

        Path(config["vault"]["storage_root"], "note.md").write_text("# Note\n\nExisting note.")
        ingested = await client.post(
            f"{BASE}/documents",
            json={"source": "note.md", "source_type": "markdown", "metadata": {"doc_type": "note"}},
        )
        assert ingested.status_code == 201, ingested.text
        change = {"document_types": {"doc_types": [{"value": "memo", "label": "Memo"}]}}
        preview = await client.put(f"{BASE}/config", json={**change, "dry_run": True})
        assert preview.status_code == 200, preview.text
        assert preview.json()["status"] == "previewed"
        (warning,) = preview.json()["warnings"]
        assert "note" in warning
        refuse(await client.put(f"{BASE}/config", json=change), "destructive_config_change")
        response = await client.put(f"{BASE}/config?force=true", json=change)
        assert response.status_code == 200, response.text
        assert response.json()["warnings"] == [warning]


async def test_declared_type_is_stored_listed_and_writable(provision_client, connection):
    async with provision_client() as client:
        entry = declaration(policy="transitive_both")
        await set_entries(client, entry)
        assert ("custom", "transitive_both", "auxiliary", True, entry["description"]) in (
            await definitions(connection, VAULT)
        )
        vocabulary = await _read_vocabulary(client, VAULT)
        assert {**entry, "origin": "auxiliary"} in vocabulary["entries"]
        await seed()
        made = await write_edge(client, policy="transitive_both")
        assert made["created"] is True
        assert made["edge"]["resolution_policy"] == "transitive_both"


async def test_create_vault_accepts_auxiliary_definitions(
    config, connection, tmp_path, monkeypatch
):
    from sage.storage.postgres import graph_store as postgres_graph

    entry = declaration()
    second = declaration("alpha")
    inserted = []
    insert_definition = postgres_graph.insert_edge_type_definition

    async def observe_insert(conn, vault_id, definition):
        await insert_definition(conn, vault_id, definition)
        inserted.append(definition.edge_type)

    monkeypatch.setattr(postgres_graph, "insert_edge_type_definition", observe_insert)
    async with serving(tmp_path) as transport:
        await create(transport, {**config, **package(entry, second)})
        document, generation = await row(connection)
        assert generation == 1
        assert "edge_type_registry" not in document
        rows = await definitions(connection, VAULT)
        for item in (entry, second):
            assert (item["edge_type"], "none", "auxiliary", True, item["description"]) in rows
        assert inserted == ["alpha", "custom"]
        assert (await read(transport))["edge_type_registry"] == {"entries": [second, entry]}


async def test_get_vault_config_renders_the_section_from_the_table(provision_client, connection):
    async with provision_client() as client:
        before = (await _read_vocabulary(client, VAULT))["read_meta"]["vault_config_fingerprint"]
        await insert_external(connection)
        assert "edge_type_registry" not in (await row(connection))[0]
        discovered = await _read_vocabulary(client, VAULT)
        assert {**declaration(), "origin": "auxiliary"} in discovered["entries"]
        current = discovered["read_meta"]["vault_config_fingerprint"]
        assert current != before
        await get_vault_registry_service().reload_vault(VAULT)
        assert (await read(client))["edge_type_registry"] == {"entries": [declaration()]}
        assert (await _read_vocabulary(client, VAULT))["read_meta"][
            "vault_config_fingerprint"
        ] == current


async def test_malformed_or_shadowing_declaration_is_refused(provision_client, connection, config):
    async with provision_client() as client:
        before = await state(connection)
        for entries in (
            [declaration("bad-name")],
            [declaration(), declaration()],
            [declaration(description=" \t")],
            [declaration(policy="TBD")],
            [declaration("references")],
            [declaration("authoritative_for")],
        ):
            refuse(await declare(client, *entries), "vault_config_validation_error", 400)
            other = {
                **config,
                "vault": {**config["vault"], "id": "b7_validation"},
                **package(*entries),
            }
            refuse(
                await client.post("/sage_vaults", json={"config": other}),
                "vault_config_validation_error",
                400,
            )
            assert await row(connection, "b7_validation") is None
            assert await state(connection) == before


async def test_reference_to_an_undefined_name_is_refused_and_to_a_retired_name_accepted(
    provision_client, config
):
    async with provision_client() as client:
        lifecycle = deepcopy(config["lifecycle"])
        lifecycle["transitions"][2]["creates_edge"] = "custom"
        inference = {"tier_assignments": [{"edge_type": "custom", "tier": 2}]}
        for sections in ({"lifecycle": lifecycle}, {"edge_inference": inference}):
            refuse(await declare(client, **sections), "vault_config_validation_error", 400)
        await set_entries(
            client, declaration(writable=False), lifecycle=lifecycle, edge_inference=inference
        )
        current = await read(client)
        assert current["lifecycle"]["transitions"][2]["creates_edge"] == "custom"
        assert current["edge_inference"] == inference


async def test_dry_run_reports_in_use_removal_without_raising(provision_client, connection):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        assert (await write_edge(client))["created"]
        before = await state(connection)
        preview = await set_entries(client, dry_run=True, force=True)
        assert preview["status"] == "previewed"
        assert preview["preview"]["changed_sections"] == ["edge_type_registry"]
        (warning,) = preview["warnings"]
        assert "custom" in warning and warning.endswith("force does not override this")
        assert await state(connection) == before


async def test_force_does_not_override_in_use_refusal(provision_client, connection):
    async with provision_client() as client:
        await set_entries(
            client, declaration("production"), declaration("candidate"), declaration("used")
        )
        store = await seed()
        assert (await write_edge(client, "production"))["created"]
        await store.insert_staging_edge(staging("candidate"))
        inference = {"tier_assignments": [{"edge_type": "used", "tier": 2}]}
        await set_entries(
            client,
            declaration("production"),
            declaration("candidate"),
            declaration("used"),
            edge_inference=inference,
        )
        before = await state(connection)
        for name, edges, staged in (("production", 1, 0), ("candidate", 0, 1), ("used", 0, 0)):
            keep = [
                declaration(other) for other in ("production", "candidate", "used") if other != name
            ]
            detail = refuse(await declare(client, *keep, force=True), "edge_type_in_use")
            assert (detail["edge_type"], detail["edge_count"], detail["staged_count"]) == (
                name,
                edges,
                staged,
            )
            assert bool(detail["config_references"]) is (name == "used")
            assert await state(connection) == before
        await set_entries(
            client,
            declaration("production"),
            declaration("candidate"),
            edge_inference={"tier_assignments": []},
        )


async def test_policy_change_of_a_type_in_use_is_refused(provision_client, connection):
    async with provision_client() as client:
        await set_entries(client, declaration(), declaration("unused"))
        await seed()
        assert (await write_edge(client))["created"]
        before = await state(connection)
        result = await declare(client, declaration(policy="transitive_both"), declaration("unused"))
        detail = refuse(result, "edge_type_policy_change_refused")
        assert (detail["current_policy"], detail["requested_policy"]) == ("none", "transitive_both")
        assert detail["edge_count"] == 1
        assert await state(connection) == before
        await set_entries(client, declaration(), declaration("unused", "transitive_source"))
        assert ("unused", "transitive_source", "auxiliary", True, declaration()["description"]) in (
            await definitions(connection, VAULT)
        )


async def test_first_offending_name_is_reported_and_dry_run_lists_all(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("zulu"), declaration("alpha"))
        await seed()
        assert (await write_edge(client, "zulu"))["created"]
        assert (await write_edge(client, "alpha"))["created"]
        detail = refuse(
            await declare(client, declaration("zulu", "transitive_both")), "edge_type_in_use"
        )
        assert detail["edge_type"] == "alpha"
        preview = await set_entries(client, declaration("zulu", "transitive_both"), dry_run=True)
        alpha, zulu = preview["warnings"]
        assert "alpha" in alpha and "zulu" in zulu
        assert all(warning.endswith("force does not override this") for warning in (alpha, zulu))


async def test_retired_type_stays_readable_and_refuses_new_writes(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        existing = (await write_edge(client))["edge"]
        edited = declaration(writable=False, description="Describes an existing relationship.")
        await set_entries(client, edited)
        assert {**edited, "origin": "auxiliary"} in (await _read_vocabulary(client, VAULT))[
            "entries"
        ]
        result = await client.post(
            f"{BASE}/traverse", json={"start_id": _id("source"), "edge_type": "custom"}
        )
        assert result.status_code == 200, result.text
        (target,) = result.json()["nodes"]
        assert target["edge"]["id"] == existing["id"]
        store = _vaults[VAULT].graph_store
        (kept,) = await store.get_edges_by_source(_id("source"), "custom")
        assert kept.id == existing["id"]
        assert (await client.delete(f"{BASE}/edges/{kept.id}")).status_code == 200
        assert (await write_edge(client))["error"]["error"] == "retired_edge_type"
        with pytest.raises(Exception, match="custom") as refused:
            await store.insert_staging_edge(staging("custom"))
        assert type(refused.value).__name__ == "EdgeTypeNotWritable"


async def test_create_edges_replay_on_retired_type_returns_existing_edge(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        original = await write_edge(client)
        await set_entries(client, declaration(writable=False))
        replay = await write_edge(client)
        assert replay["created"] is False
        assert replay["edge"] == original["edge"]


async def test_definitions_and_config_row_commit_together_or_not_at_all(
    provision_client, connection
):
    async with provision_client() as client:
        await set_entries(client, declaration("to_remove"), declaration("to_retire"))
        before = await state(connection)
        await connection.execute(
            "ALTER TABLE b3_vault.vault_config "
            "ADD CONSTRAINT reject_updates CHECK (generation <= 2)"
        )
        with pytest.raises(psycopg.errors.CheckViolation) as refused:
            await declare(client, declaration("to_add"), declaration("to_retire", writable=False))
        assert refused.value.diag.constraint_name == "reject_updates"
        assert await state(connection) == before


async def test_stale_generation_refuses_a_definition_change(
    provision_client, connection, monkeypatch
):
    async with provision_client() as client:
        await set_entries(client, declaration())
        receipt = (await read(client))["config_version"]
        first_started = asyncio.Event()
        second_stored = asyncio.Event()
        initialize = mcp_init.initialize_services

        async def pause_first(*args, **kwargs):
            if not first_started.is_set():
                first_started.set()
                await second_stored.wait()
            return await initialize(*args, **kwargs)

        monkeypatch.setattr(mcp_init, "initialize_services", pause_first)
        async with asyncio.timeout(10):
            late = asyncio.create_task(declare(client, declaration("stale")))
            try:
                await first_started.wait()
                won = await set_entries(client, declaration("winning"))
                second_stored.set()
                detail = refuse(await late, "stale_vault_config")
            finally:
                if not late.done():
                    late.cancel()
                    await asyncio.gather(late, return_exceptions=True)
        assert (detail["expected_config_version"], detail["current_config_version"]) == (
            receipt,
            won["config_version"],
        )
        before = await state(connection)
        detail = refuse(
            await declare(client, declaration("outdated"), expected_config_version=receipt),
            "stale_vault_config",
        )
        assert detail["current_config_version"] == won["config_version"]
        assert await state(connection) == before


async def test_retire_racing_insert_yields_committed_edge_or_retired_error(
    provision_client, connection, monkeypatch, pg_dsn
):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        built = asyncio.Event()
        resume = asyncio.Event()
        initialize = mcp_init.initialize_services

        async def pause(*args, **kwargs):
            replacement = await initialize(*args, **kwargs)
            built.set()
            await resume.wait()
            return replacement

        monkeypatch.setattr(mcp_init, "initialize_services", pause)
        async with pool_from_conninfo(pg_dsn, search_path=f"{VAULT},public") as insert_pool:
            insert_store = PostgresGraphStore(insert_pool)
            async with asyncio.timeout(10):
                retire = asyncio.create_task(set_entries(client, declaration(writable=False)))
                try:
                    await built.wait()
                    pending = asyncio.create_task(
                        insert_store.insert_edge(edge("custom", policy="none"))
                    )
                    resume.set()
                    await retire
                    try:
                        _, created = await pending
                    except EdgeTypeNotWritable as error:
                        assert error.edge_type == "custom"
                        created = False
                    late = edge("custom", policy="none").model_copy(
                        update={
                            "source_id": _id("target"),
                            "target_id": _id("source"),
                        }
                    )
                    with pytest.raises(EdgeTypeNotWritable, match="custom"):
                        await insert_store.insert_edge(late)
                finally:
                    if not retire.done():
                        retire.cancel()
                        await asyncio.gather(retire, return_exceptions=True)
        stored = await definitions(connection, VAULT)
        assert ("custom", "none", "auxiliary", False, declaration()["description"]) in stored
        count = (
            await (
                await connection.execute(
                    "SELECT count(*) FROM b3_vault.edges WHERE edge_type = 'custom'"
                )
            ).fetchone()
        )[0]
        assert count == int(created)


async def test_removal_racing_insert_is_decided_by_the_database(
    provision_client, connection, monkeypatch
):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        original = PostgresVaultStorageProvisioner.count_edge_type_uses

        async def count_then_insert(store, vault_id, name):
            counts = await original(store, vault_id, name)
            assert counts == (0, 0)
            assert (await write_edge(client))["created"]
            return counts

        monkeypatch.setattr(
            PostgresVaultStorageProvisioner, "count_edge_type_uses", count_then_insert
        )
        before = await state(connection)
        detail = refuse(await declare(client), "edge_type_in_use")
        assert (detail["edge_type"], detail["edge_count"], detail["staged_count"]) == (
            "custom",
            1,
            0,
        )
        assert await state(connection) == before


@pytest.mark.parametrize("replace", [False, True])
async def test_stale_registry_cannot_write_what_the_database_refuses(
    provision_client, connection, replace
):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        async with connection.transaction():
            await connection.execute(
                "DELETE FROM b3_vault.edge_type_definitions WHERE name = 'custom'"
            )
            if replace:
                await insert_external(connection, policy="transitive_both")
        assert _vaults[VAULT].graph_ops_service._edge_type_registry.policy_for("custom") == "none"
        outcome = await write_edge(client)
        assert outcome["error"]["error"] == "undeclared_edge_type"
        assert await _vaults[VAULT].graph_store.get_total_edge_count() == 0


async def test_definition_change_from_another_process_is_served_after_reload(
    provision_client, connection
):
    async with provision_client() as client:
        await set_entries(client, declaration())
        await seed()
        await connection.execute(
            "UPDATE b3_vault.edge_type_definitions SET writable = false WHERE name = 'custom'"
        )
        assert (await read(client))["edge_type_registry"] == {"entries": [declaration()]}
        await get_vault_registry_service().reload_vault(VAULT)
        assert (await read(client))["edge_type_registry"] == {
            "entries": [declaration(writable=False)]
        }
        assert (await write_edge(client))["error"]["error"] == "retired_edge_type"


async def test_one_name_carries_different_policies_in_two_vaults(
    provision_client, config, tmp_path
):
    async with provision_client() as client:
        second = deepcopy(config)
        second["vault"].update(
            id="b7_second",
            storage_root=str(tmp_path / "b7_second" / "sources"),
            brain_root=str(tmp_path / "b7_second" / "brain"),
        )
        await create(client, second)
        await set_entries(client, declaration())
        await set_entries(client, declaration(policy="transitive_both"), vault_id="b7_second")
        await seed()
        await seed("b7_second")
        assert (await write_edge(client))["edge"]["resolution_policy"] == "none"
        assert (await write_edge(client, policy="transitive_both", vault_id="b7_second"))["edge"][
            "resolution_policy"
        ] == "transitive_both"


async def test_change_by_replacement_end_to_end(provision_client):
    async with provision_client() as client:
        await set_entries(client, declaration("old"))
        store = await seed()
        old = (await write_edge(client, "old"))["edge"]
        candidate = staging("old")
        await store.insert_staging_edge(candidate)
        new = declaration("new", "transitive_both")
        await set_entries(client, declaration("old"), new)
        await set_entries(client, declaration("old", writable=False), new)
        refuse(await declare(client, new), "edge_type_in_use")
        assert (await write_edge(client, "new", policy="transitive_both"))["created"]
        deleted = await client.delete(f"{BASE}/edges/{old['id']}")
        assert deleted.status_code == 200, deleted.text
        detail = refuse(await declare(client, new), "edge_type_in_use")
        assert (detail["edge_count"], detail["staged_count"]) == (0, 1)
        dismissal = await client.post(
            f"{BASE}/staging-edges/{candidate.id}", json={"action": "dismiss"}
        )
        assert dismissal.status_code == 200, dismissal.text
        await set_entries(client, new)
        vocabulary = (await _read_vocabulary(client, VAULT))["entries"]
        assert "old" not in {item["edge_type"] for item in vocabulary}
        assert {**new, "origin": "auxiliary"} in vocabulary


@pytest.mark.parametrize("pause_at", ["snapshot", "second_count"])
async def test_update_preflight_survives_disposal_of_old_services(
    provision_client, connection, monkeypatch, pause_at
):
    async with provision_client() as client:
        original_entries = [declaration("alpha"), declaration("zulu")]
        previous = (await set_entries(client, *original_entries))["config_version"]
        paused = asyncio.Event()
        release = asyncio.Event()
        old = _vaults[VAULT]
        counters = 0

        if pause_at == "snapshot":
            original_read = PostgresVaultStorageProvisioner.read_vault_config

            async def pause_read(store, vault_id, *, include_definitions=False):
                snapshot = await original_read(
                    store, vault_id, include_definitions=include_definitions
                )
                if include_definitions and not paused.is_set():
                    paused.set()
                    await release.wait()
                return snapshot

            monkeypatch.setattr(PostgresVaultStorageProvisioner, "read_vault_config", pause_read)
        else:
            original_count = PostgresVaultStorageProvisioner.count_edge_type_uses

            async def pause_count(store, vault_id, name):
                nonlocal counters
                counters += 1
                if counters == 2:
                    paused.set()
                    await release.wait()
                return await original_count(store, vault_id, name)

            monkeypatch.setattr(
                PostgresVaultStorageProvisioner, "count_edge_type_uses", pause_count
            )

        async with asyncio.timeout(15):
            loser = asyncio.create_task(declare(client))
            try:
                await paused.wait()
                winner = await client.put(f"{BASE}/config", json={"timing": {"enabled": False}})
                assert winner.status_code == 200, winner.text
                assert _vaults[VAULT] is not old
                won = winner.json()["config_version"]
                state_after_winner = await state(connection)
                release.set()
                detail = refuse(await loser, "stale_vault_config")
            finally:
                release.set()
                await asyncio.gather(loser, return_exceptions=True)
        assert detail["expected_config_version"] == previous
        assert detail["current_config_version"] == won
        assert await state(connection) == state_after_winner
        assert (await read(client))["edge_type_registry"] == {"entries": original_entries}


def inference_reference(name):
    return {"tier_assignments": [{"edge_type": name, "tier": 2}]}


async def replace_from_another_process(connection):
    async with connection.transaction():
        await connection.execute("DELETE FROM b3_vault.edge_type_definitions WHERE name = 'old'")
        await insert_external(connection, name="new")
        await connection.execute(
            "UPDATE b3_vault.vault_config SET "
            "config = jsonb_set(config, '{edge_inference}', %s), generation = generation + 1",
            (Jsonb(inference_reference("new")),),
        )


def commit_after_next_snapshot(monkeypatch, connection):
    original_read = PostgresVaultStorageProvisioner.read_vault_config
    changed = False

    async def racing_read(store, vault_id, *, include_definitions=False):
        nonlocal changed
        snapshot = await original_read(store, vault_id, include_definitions=include_definitions)
        if snapshot is not None and include_definitions and not changed:
            changed = True
            await replace_from_another_process(connection)
        return snapshot

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "read_vault_config", racing_read)


def check_coherent_vocabulary(body, version, name):
    assert body["config_version"] == version
    assert body["edge_inference"] == inference_reference(name)
    assert [item["edge_type"] for item in body["edge_type_registry"]["entries"]] == [name]


@pytest.mark.parametrize("entry_point", ["reload", "startup"])
async def test_serving_version_and_definitions_share_one_snapshot(
    config, connection, tmp_path, monkeypatch, entry_point
):
    async with serving(tmp_path) as transport:
        await create(transport, config)
        updated = await set_entries(
            transport, declaration("old"), edge_inference=inference_reference("old")
        )
        version = updated["config_version"]
        if entry_point == "reload":
            commit_after_next_snapshot(monkeypatch, connection)
            await get_vault_registry_service().reload_vault(VAULT)
            assert (await row(connection))[1] == int(version) + 1
            check_coherent_vocabulary(await read(transport), version, "old")
            await get_vault_registry_service().reload_vault(VAULT)
            check_coherent_vocabulary(await read(transport), str(int(version) + 1), "new")
            return

    commit_after_next_snapshot(monkeypatch, connection)
    async with serving(tmp_path) as transport:
        assert (await row(connection))[1] == int(version) + 1
        check_coherent_vocabulary(await read(transport), version, "old")
        await get_vault_registry_service().reload_vault(VAULT)
        check_coherent_vocabulary(await read(transport), str(int(version) + 1), "new")


async def test_reload_snapshot_survives_commit_between_database_statements(
    provision_client, connection, monkeypatch
):
    async with provision_client() as client:
        updated = await set_entries(
            client, declaration("old"), edge_inference=inference_reference("old")
        )
        version = updated["config_version"]
        open_connection = PostgresVaultStorageProvisioner._plain_connection
        committed = False

        @asynccontextmanager
        async def commit_between_statements(provisioner):
            async with open_connection(provisioner) as reader:
                assert reader.info.backend_pid != connection.info.backend_pid
                execute = reader.execute

                async def race(statement, *args, **kwargs):
                    nonlocal committed
                    cursor = await execute(statement, *args, **kwargs)
                    if not committed:
                        await replace_from_another_process(connection)
                        committed = True
                    return cursor

                with monkeypatch.context() as patch:
                    patch.setattr(reader, "execute", race)
                    yield reader

        registry = get_vault_registry_service()
        with monkeypatch.context() as patch:
            patch.setattr(
                PostgresVaultStorageProvisioner, "_plain_connection", commit_between_statements
            )
            await registry.reload_vault(VAULT)

        assert committed
        assert (await row(connection))[1] == int(version) + 1
        check_coherent_vocabulary(await read(client), version, "old")
        await registry.reload_vault(VAULT)
        check_coherent_vocabulary(await read(client), str(int(version) + 1), "new")


async def test_update_preview_uses_one_config_and_vocabulary_snapshot(
    provision_client, connection, monkeypatch
):
    async with provision_client() as client:
        version = (
            await set_entries(client, declaration("old"), edge_inference=inference_reference("old"))
        )["config_version"]
        commit_after_next_snapshot(monkeypatch, connection)
        preview = await client.put(
            f"{BASE}/config", json={"dry_run": True, "timing": {"enabled": False}}
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["config_version"] == version
        assert preview.json()["warnings"] == []
        assert (await row(connection))[1] == int(version) + 1


async def call_tool(name, **arguments):
    (message,) = await mcp.call_tool(name, arguments)
    return json.loads(message.text)


async def test_filtered_edge_search_stamps_the_live_definitions_before_install(
    provision_client, monkeypatch
):
    async with provision_client() as client:
        registry = get_vault_registry_service()
        install = registry.install_config_replacement
        committed = asyncio.Event()
        release = asyncio.Event()

        async def pause_install(*args):
            committed.set()
            await release.wait()
            return await install(*args)

        def fingerprint(body):
            return body["read_meta"]["vault_config_fingerprint"]

        async def assert_search_stamp(expected):
            params = {"mode": "catalog", "target": "edges", "filters": {"edge_type": "new"}}
            response = await client.post(f"{BASE}/discover", json=params)
            assert response.status_code == 200, response.text
            assert fingerprint(response.json()) == expected
            assert fingerprint(await call_tool("search", vault_id=VAULT, **params)) == expected

        old_hash = fingerprint(await _read_vocabulary(client, VAULT))
        monkeypatch.setattr(registry, "install_config_replacement", pause_install)
        async with asyncio.timeout(15):
            writer = asyncio.create_task(set_entries(client, declaration("new")))
            try:
                await committed.wait()
                live_hash = fingerprint(await _read_vocabulary(client, VAULT))
                assert live_hash != old_hash
                assert (await read(client))["edge_type_registry"] == {"entries": []}
                await assert_search_stamp(live_hash)
            finally:
                release.set()
                await writer
        await get_vault_registry_service().reload_vault(VAULT)
        assert fingerprint(await _read_vocabulary(client, VAULT)) == live_hash
        await assert_search_stamp(live_hash)


async def test_nonstorable_description_is_refused_on_both_transports(
    provision_client, connection, config
):
    async with provision_client() as client:
        new_vault = deepcopy(config)
        new_vault["vault"] = {
            **config["vault"],
            "id": "b7_aux_bad_create",
        }
        new_vault.update(package(declaration(description="has\x00a NUL")))
        before = await state(connection)
        refuse(
            await client.post("/sage_vaults", json={"config": new_vault}),
            "vault_config_validation_error",
            400,
        )
        assert (await call_tool("create_vault", config=new_vault))["error"] == (
            "vault_config_validation_error"
        )
        assert await row(connection, "b7_aux_bad_create") is None
        for dry_run in (True, False):
            values = {**package(declaration(description="has\x00a NUL")), "dry_run": dry_run}
            refuse(
                await client.put(f"{BASE}/config", json=values),
                "vault_config_validation_error",
                400,
            )
            assert (await call_tool("update_vault_config", vault_id=VAULT, **values))["error"] == (
                "vault_config_validation_error"
            )
        assert await state(connection) == before


async def test_failed_create_rolls_back_definition_and_config_inserts(
    config, connection, tmp_path, monkeypatch
):
    from sage.storage.postgres import graph_store as postgres_graph

    insert_definition = postgres_graph.insert_edge_type_definition
    seen = []

    async def fail_after_two_inserts(conn, vault_id, definition):
        await insert_definition(conn, vault_id, definition)
        seen.append(definition.edge_type)
        if len(seen) == 2:
            raise RuntimeError("fault after second definition insert")

    monkeypatch.setattr(postgres_graph, "insert_edge_type_definition", fail_after_two_inserts)
    async with serving(tmp_path) as transport:
        with pytest.raises(RuntimeError, match="fault after second"):
            await transport.post(
                "/sage_vaults",
                json={"config": {**config, **package(declaration(), declaration("alpha"))}},
            )
        assert seen == ["alpha", "custom"]
        assert await row(connection) is None
        assert all(item[2] != "auxiliary" for item in await definitions(connection, VAULT))
        assert VAULT not in _vaults


async def test_config_row_lock_precedes_definition_mutations(
    provision_client, connection, monkeypatch
):
    from sage.storage.postgres import graph_store as postgres_graph

    async with provision_client() as client:
        reached_write = asyncio.Future()
        inserted = asyncio.Event()
        original_connect = PostgresVaultStorageProvisioner._plain_connection
        insert_definition = postgres_graph.insert_edge_type_definition
        original_update = PostgresVaultStorageProvisioner.update_vault_config
        writer_task = None

        async def track_writer(*args, **kwargs):
            nonlocal writer_task
            writer_task = asyncio.current_task()
            return await original_update(*args, **kwargs)

        @asynccontextmanager
        async def track_connection(store):
            async with original_connect(store) as conn:
                if asyncio.current_task() is writer_task and not reached_write.done():
                    reached_write.set_result(conn.info.backend_pid)
                yield conn

        async def track_insert(*args):
            inserted.set()
            return await insert_definition(*args)

        monkeypatch.setattr(PostgresVaultStorageProvisioner, "_plain_connection", track_connection)
        monkeypatch.setattr(PostgresVaultStorageProvisioner, "update_vault_config", track_writer)
        monkeypatch.setattr(postgres_graph, "insert_edge_type_definition", track_insert)
        async with asyncio.timeout(12):
            async with connection.transaction():
                await connection.execute("SELECT generation FROM b3_vault.vault_config FOR UPDATE")
                pending = asyncio.create_task(declare(client, declaration("new")))
                try:
                    backend = await reached_write
                    while True:
                        blocked = await connection.execute(
                            "SELECT pg_blocking_pids(%s)", (backend,)
                        )
                        if connection.info.backend_pid in (await blocked.fetchone())[0]:
                            break
                        if pending.done():
                            pytest.fail("writer finished without waiting on the config row")
                        await asyncio.sleep(0.01)
                    assert not inserted.is_set()
                    await connection.execute(
                        "UPDATE b3_vault.vault_config SET generation = generation + 1"
                    )
                except BaseException:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    raise
            detail = refuse(await pending, "stale_vault_config")
            assert (detail["expected_config_version"], detail["current_config_version"]) == (
                "1",
                "2",
            )
        assert not inserted.is_set()
        assert all(item[0] != "new" for item in await definitions(connection, VAULT))


@pytest.mark.parametrize("change", ["type", "state", "scope", "key"])
@pytest.mark.parametrize("competitor", ["update", "reload"])
async def test_update_prechecks_survive_a_competing_install(
    config, connection, tmp_path, monkeypatch, change, competitor
):
    from tests.sage.test_tier3_unique_activation import _doc_types
    from tests.sage.test_vault_config_postgres import paused_config_call

    config["document_types"] = _doc_types(unique=False)
    config["lifecycle"]["states"].append({"value": "pending", "label": "Pending"})
    async with serving(tmp_path) as client:
        await create(client, config)
        store = _vaults[VAULT].graph_store
        await _seed_docs(store, _id("source"))
        await connection.execute("""UPDATE b3_vault.documents SET doc_type='ticket',
            lifecycle_status='pending', tier3_metadata='{"ticket_id":"T-0001"}'""")
        lifecycle = deepcopy(config["lifecycle"])
        types = _doc_types(unique=change == "key")
        if change == "type":
            types["doc_types"].pop()
        elif change == "state":
            lifecycle["states"].pop()
        elif change == "scope":
            lifecycle["states"][-1]["doc_types"] = ["note"]
        body = {"lifecycle": lifecycle, "document_types": types}
        async with (
            asyncio.timeout(20),
            paused_config_call(
                monkeypatch, PostgresVaultStorageProvisioner, "read_vault_config"
            ) as (paused, resume),
        ):
            request_task = asyncio.create_task(
                client.put(f"{BASE}/config", params={"force": True}, json=body)
            )
            try:
                await paused.wait()
                if competitor == "update":
                    winner = await client.put(f"{BASE}/config", json={"timing": {"enabled": False}})
                    assert winner.status_code == 200, winner.text
                else:
                    await get_vault_registry_service().reload_vault(VAULT)
                assert _vaults[VAULT].graph_store is not store
                after = await row(connection)
                resume.set()
                response = await request_task
            finally:
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)
        stored, generation = await row(connection)
        assert generation == 2
        if competitor == "update":
            detail = refuse(response, "stale_vault_config")
            assert detail["expected_config_version"] == "1"
            assert detail["current_config_version"] == "2"
            assert (stored, generation) == after
        else:
            assert response.status_code == 200, response.text
            assert response.json()["config_version"] == "2"
            if change != "key":
                assert any("1 document" in warning for warning in response.json()["warnings"])
            if change in ("type", "key"):
                assert [entry["value"] for entry in stored["document_types"]["doc_types"]] == [
                    entry["value"] for entry in types["doc_types"]
                ]
                if change == "key":
                    assert stored["document_types"]["doc_types"][-1]["unique_keys"] == ["ticket_id"]
            else:
                states = {s["value"]: s for s in stored["lifecycle"]["states"]}
                if change == "state":
                    assert "pending" not in states
                else:
                    assert states["pending"]["doc_types"] == ["note"]
        assert await _vaults[VAULT].graph_store.tier3_unique_index_exists(
            "ticket", "ticket_id"
        ) is (change == "key" and competitor == "reload")


def test_edge_type_use_counts_have_one_port() -> None:
    from sage.adapters.interfaces import GraphStore
    from sage.adapters.stubs import StubGraphStore
    from sage.storage.postgres.graph_store import PostgresGraphStore
    from sage.storage_binding import PostgresVaultStorageProvisioner

    for store in (GraphStore, PostgresGraphStore, StubGraphStore):
        assert not hasattr(store, "count_edge_type_uses")
    assert hasattr(PostgresVaultStorageProvisioner, "count_edge_type_uses")
