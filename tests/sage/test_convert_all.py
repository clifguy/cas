"""All-vault conversion through real legacy schemas and both bindings."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from psycopg import sql

from sage import mcp_init
from sage.maintenance import convert_vault as conversion
from sage.maintenance import convert_vault_cloud as hosted
from sage.storage.postgres.schema import bootstrap_schema, vault_config_table_ddl
from tests.sage import test_edge_type_conversion as b4

config = b4.config
connection = b4.connection
VAULTS = ("h1_a", "h1_b", "h1_c", "h1_d")


@pytest.fixture
async def vaults(connection, config, tmp_path, monkeypatch):
    monkeypatch.setattr("sage.vault_management.bound_vault_root", lambda: tmp_path)
    paths = {}
    for name in VAULTS:
        await b4.seed_legacy_schema(connection, name)
        declaration = deepcopy(config)
        declaration["vault"]["id"] = name
        paths[name] = b4.legacy_file(tmp_path, declaration, name)
    return paths


async def snapshot(connection, paths):
    states = {}
    for name, path in paths.items():
        tables = await b4.sql_rows(
            connection,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %s ORDER BY table_name",
            (name,),
        )
        rows = {}
        columns = {}
        for (table,) in tables:
            columns[table] = await b4.columns(connection, name, table)
            rows[table] = await b4.sql_rows(
                connection,
                sql.SQL("SELECT to_jsonb(t) FROM {} t ORDER BY to_jsonb(t)::text").format(
                    sql.Identifier(name, table)
                ),
            )
        states[name] = (await b4.shape(connection, name), rows, columns, path.read_bytes())
    return states


def output(capsys):
    rest = capsys.readouterr().out.lstrip()
    reports = []
    while rest.startswith("{"):
        report, end = json.JSONDecoder().raw_decode(rest)
        reports.append(report)
        rest = rest[end:].lstrip()
    return reports, rest.splitlines()


def converted_in_order(reports):
    return [r["vault"] for r in reports if r["mode"] == "apply"]


async def test_convert_all_changes_nothing_when_any_vault_is_refused(
    connection, config, tmp_path, vaults, capsys
):
    invalid = deepcopy(config)
    invalid["vault"]["id"] = VAULTS[2]
    invalid["lifecycle"]["transitions"][0]["creates_edge"] = "undefined"
    b4.legacy_file(tmp_path, invalid, VAULTS[2])
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=True) != 0
    reports, summary = output(capsys)
    assert [r["vault"] for r in reports] == list(VAULTS)
    assert "R5" in reports[2]["refusals"]
    assert all(r["mode"] == "dry-run" for r in reports)
    assert len(summary) == len(VAULTS)
    assert await snapshot(connection, vaults) == before


async def test_convert_all_converts_the_first_named_vaults_first(vaults, capsys):
    assert await conversion._run_local_all(apply=True, first=(VAULTS[2], VAULTS[0])) == 0
    reports, summary = output(capsys)
    assert converted_in_order(reports) == [VAULTS[i] for i in (2, 0, 1, 3)]
    assert all(r["schema_action"] == "migrated" for r in reports if r["mode"] == "apply")
    assert len(summary) == len(VAULTS)


@pytest.mark.parametrize("fault", ["transaction", "traversal"])
async def test_convert_all_stops_at_the_first_failure(
    fault, connection, config, pg_dsn, vaults, monkeypatch, capsys
):
    third = VAULTS[2]
    monkeypatch.setattr(b4, "LEGACY", third)
    await b4.materialize_edges(pg_dsn, config, include_optional=False)
    before = await snapshot(connection, vaults)
    if fault == "transaction":
        install = conversion._install_enforcement

        async def fail_on_third_apply(conn, report):
            await install(conn, report)
            if report.vault == third and report.mode == "apply":
                raise ValueError("injected error inside transaction M")

        monkeypatch.setattr(conversion, "_install_enforcement", fail_on_third_apply)
    else:
        sample = conversion._sample_traversals

        async def remove_visible_edge(provisioner, vault_id, config, requests, *, migrated):
            samples = await sample(provisioner, vault_id, config, requests, migrated=migrated)
            if vault_id == third and migrated:
                next(s for s in samples if s.visible).visible.clear()
            return samples

        monkeypatch.setattr(conversion, "_sample_traversals", remove_visible_edge)

    assert await conversion._run_local_all(apply=True) != 0
    reports, summary = output(capsys)
    assert converted_in_order(reports) == list(VAULTS[:3])
    assert len(summary) == len(VAULTS)
    after = await snapshot(connection, vaults)
    assert all("vault_config" in after[name][1] for name in VAULTS[:2])
    assert after[VAULTS[3]] == before[VAULTS[3]]
    if fault == "transaction":
        assert "injected error" in reports[-1]["error"]
        assert after[third] == before[third]
    else:
        assert "unexpected differences" in reports[-1]["error"]
        assert any(s.get("missing") for s in reports[-1]["samples"] if s["status"] == "unexpected")
        assert "vault_config" in after[third][1]
        assert await conversion._run_local_all(apply=True) == 0
        replay, _ = output(capsys)
        assert [r["schema_action"] for r in replay if r["vault"] == third] == ["already migrated"]


async def test_convert_all_reports_and_skips_a_converted_vault(connection, vaults, capsys):
    assert await conversion._run_local_all(apply=True) == 0
    output(capsys)
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=True) == 0
    reports, summary = output(capsys)
    assert [r["vault"] for r in reports] == list(VAULTS)
    assert all(r["schema_action"] == "already migrated" for r in reports)
    assert len(summary) == len(VAULTS)
    assert await snapshot(connection, vaults) == before


async def test_convert_all_without_apply_changes_nothing(connection, vaults, capsys):
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=False) == 0
    reports, _ = output(capsys)
    assert [r["vault"] for r in reports] == list(VAULTS)
    assert all(r["schema_action"] == "would migrate" for r in reports)
    assert await snapshot(connection, vaults) == before


async def test_convert_all_covers_legacy_configs_and_classified_schemas(
    connection, config, vaults, capsys
):
    stored = deepcopy(config)
    stored["vault"]["id"] = "h1_stored"
    await b4.seed_legacy_schema(connection, "h1_stored", config=stored)
    await b4.seed_legacy_schema(connection, "h1_empty")
    await connection.execute(vault_config_table_ddl("h1_empty"))
    await bootstrap_schema(connection, schema="h1_empty_with_keys")
    await connection.execute("SET search_path TO public")
    assert await conversion._run_local_all(apply=True) == 0
    reports, _ = output(capsys)
    assert converted_in_order(reports) == [*VAULTS, "h1_stored"]
    assert {r["vault"] for r in reports} == {*VAULTS, "h1_stored"}


def test_convert_all_refuses_define(monkeypatch, capsys):
    def forbidden():
        pytest.fail("argument validation must precede binding resolution")

    monkeypatch.setattr(mcp_init, "load_stack_config_or_default", forbidden)
    with pytest.raises(SystemExit) as exc:
        conversion.main(["--all", "--define", "covers", "--apply"])
    assert exc.value.code == 2
    assert "--define requires --vault" in capsys.readouterr().err


async def test_convert_all_refuses_unknown_first(connection, vaults, capsys):
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=True, first=("h1_unknown",)) != 0
    raw = capsys.readouterr().out
    assert "h1_unknown" in raw and all(f'"vault": "{name}"' in raw for name in VAULTS)
    assert '"mode": "apply"' not in raw
    assert await snapshot(connection, vaults) == before


async def test_convert_all_refuses_config_with_no_schema(
    connection, config, tmp_path, vaults, capsys
):
    config["vault"]["id"] = "h1_missing"
    vaults["h1_missing"] = b4.legacy_file(tmp_path, config, "h1_missing")
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=True) != 0
    reports, _ = output(capsys)
    assert [r["vault"] for r in reports] == [*VAULTS, "h1_missing"]
    assert "no existing documents schema" in reports[-1]["error"]
    assert await snapshot(connection, vaults) == before


async def test_convert_all_leaves_every_legacy_config_in_place(vaults, monkeypatch):
    before = {name: p.read_bytes() for name, p in vaults.items()}
    original = Path.open

    def guard(path, *args, **kwargs):
        assert not {"sources", "brain"} & set(path.parts), path
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    assert await conversion._run_local_all(apply=True) == 0
    assert {name: p.read_bytes() for name, p in vaults.items()} == before


class Graph:
    def __init__(self, items):
        self.items = items
        self.list_calls = 0
        self.reads = []

    def list_vault_ids(self):
        self.list_calls += 1
        return list(reversed(self.items))

    def read_config_bytes(self, name):
        self.reads.append(name)
        return self.items[name]


async def test_hosted_convert_all_maps_the_request_family(vaults, capsys):
    provisioner = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    items = {name: p.read_bytes() for name, p in vaults.items()}
    graph = Graph(dict(items))
    env = {
        "SAGE_CONVERT_ALL": "true",
        "SAGE_CONVERT_FIRST": f"{VAULTS[2]},{VAULTS[0]}",
        "SAGE_CONVERT_APPLY": "true",
        "SAGE_CONVERT_CONFIRM": "all",
    }
    assert await hosted.run_with_bindings(env, provisioner=provisioner, client=graph) == 0
    reports, _ = output(capsys)
    assert converted_in_order(reports) == [VAULTS[i] for i in (2, 0, 1, 3)]
    assert graph.list_calls == 1
    assert set(graph.reads) == set(VAULTS)
    assert graph.items == items


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("SAGE_CONVERT_VAULT_ID", "h1_a", "SAGE_CONVERT_VAULT_ID"),
        ("SAGE_CONVERT_DEFINE", "covers", "SAGE_CONVERT_DEFINE"),
        ("SAGE_CONVERT_CONFIRM", "", "SAGE_CONVERT_CONFIRM"),
    ],
)
async def test_hosted_convert_refuses_a_contradictory_request(key, value, error, capsys):
    class NoBindings:
        def __getattr__(self, name):
            pytest.fail(f"contradictory request touched binding: {name}")

    env = {"SAGE_CONVERT_ALL": "true", "SAGE_CONVERT_APPLY": "true", "SAGE_CONVERT_CONFIRM": "all"}
    env[key] = value
    assert await hosted.run_with_bindings(env, provisioner=NoBindings(), client=NoBindings()) != 0
    assert error in capsys.readouterr().out


def test_local_cli_threads_all_first_and_apply(monkeypatch):
    async def run(*, apply, first):
        assert apply and list(first) == ["h1_c", "h1_a"]
        return 7

    monkeypatch.setattr(conversion, "_run_local_all", run, raising=False)
    assert conversion.main(["--all", "--first", "h1_c", "h1_a", "--apply"]) == 7
