"""All-vault conversion through real legacy schemas and both bindings."""

import json
from builtins import open as builtin_open
from copy import deepcopy
from os import scandir
from pathlib import Path

import httpx
import pytest
import yaml
from psycopg import sql

from sage import mcp_init
from sage.maintenance import convert_vault as conversion
from sage.maintenance import convert_vault_cloud as hosted
from sage.storage.postgres.schema import bootstrap_schema, vault_config_table_ddl
from sage.vault_source_document_store import SharePointGraphClient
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
        declaration["vault"].update(
            id=name,
            storage_root=str(tmp_path / name / "sources"),
            brain_root=str(tmp_path / name / "brain"),
        )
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
    summary = {}
    for line in rest.splitlines():
        name, end = json.JSONDecoder().raw_decode(line)
        assert name not in summary and line[end:].startswith(": "), line
        summary[name] = line[end + 2 :]
    return reports, summary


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
    assert summary == {
        VAULTS[0]: "dry run passed",
        VAULTS[1]: "dry run passed",
        VAULTS[2]: "refused",
        VAULTS[3]: "dry run passed",
    }
    assert await snapshot(connection, vaults) == before


async def test_convert_all_converts_the_first_named_vaults_first(vaults, capsys):
    assert await conversion._run_local_all(apply=True, first=(VAULTS[2], VAULTS[0])) == 0
    reports, summary = output(capsys)
    assert converted_in_order(reports) == [VAULTS[i] for i in (2, 0, 1, 3)]
    assert all(r["schema_action"] == "migrated" for r in reports if r["mode"] == "apply")
    assert summary == dict.fromkeys(VAULTS, "converted")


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
    assert summary == {
        VAULTS[0]: "converted",
        VAULTS[1]: "converted",
        third: (
            "apply failed"
            if fault == "transaction"
            else "converted with an unexpected traversal difference"
        ),
        VAULTS[3]: "not attempted",
    }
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
    assert summary == dict.fromkeys(VAULTS, "already converted")
    assert await snapshot(connection, vaults) == before


async def test_convert_all_without_apply_changes_nothing(connection, vaults, capsys):
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=False) == 0
    reports, summary = output(capsys)
    assert [r["vault"] for r in reports] == list(VAULTS)
    assert all(r["schema_action"] == "would migrate" for r in reports)
    assert summary == dict.fromkeys(VAULTS, "dry run passed")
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
    declarations = [yaml.safe_load(content)["vault"] for content in before.values()]
    forbidden = {
        Path(declaration[key])
        for declaration in declarations
        for key in ("storage_root", "brain_root")
    }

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
        for method in ("open", "mkdir", "iterdir", "stat", "glob"):
            patches.setattr(Path, method, guard(getattr(Path, method)))
        assert await conversion._run_local_all(apply=True) == 0
    assert all(not root.exists() for root in forbidden)
    assert {name: p.read_bytes() for name, p in vaults.items()} == before


class Graph:
    def __init__(self, items):
        self.items = items
        self.list_calls = 0
        self.reads = []

    def close(self):
        pass

    def list_vault_ids(self):
        self.list_calls += 1
        return list(reversed(self.items))

    def read_config_bytes(self, name):
        self.reads.append(name)
        return self.items[name]


def use_cloud_bindings(monkeypatch, graph):
    stack = mcp_init.get_stack_config()
    provisioner = mcp_init.resolve_stack_storage_provisioner(stack)

    def actual_config(_env):
        return stack

    def bind_storage(selected, *, managed_identity):
        assert selected is stack and managed_identity
        return provisioner

    def bind_graph(selected, *, managed_identity):
        assert selected is stack.document_store and managed_identity
        return graph

    monkeypatch.setattr(hosted, "config_from_env", actual_config)
    monkeypatch.setattr(hosted, "build_stack_storage_provisioner", bind_storage)
    monkeypatch.setattr(hosted, "build_sharepoint_graph_client", bind_graph)


async def test_hosted_convert_all_maps_the_request_family(vaults, capsys, monkeypatch):
    items = {name: p.read_bytes() for name, p in vaults.items()}
    graph = Graph(dict(items))
    env = {
        "SAGE_CONVERT_ALL": "true",
        "SAGE_CONVERT_FIRST": f"{VAULTS[2]},{VAULTS[0]}",
        "SAGE_CONVERT_APPLY": "true",
        "SAGE_CONVERT_CONFIRM": "all",
    }
    use_cloud_bindings(monkeypatch, graph)
    assert await hosted._run_cloud(env) == 0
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
async def test_hosted_convert_refuses_a_contradictory_request(
    key, value, error, capsys, monkeypatch
):
    def forbidden(_env):
        pytest.fail("contradictory request reached binding resolution")

    monkeypatch.setattr(hosted, "config_from_env", forbidden)
    env = {"SAGE_CONVERT_ALL": "true", "SAGE_CONVERT_APPLY": "true", "SAGE_CONVERT_CONFIRM": "all"}
    env[key] = value
    assert await hosted._run_cloud(env) != 0
    assert error in capsys.readouterr().out


@pytest.mark.parametrize(
    "placement",
    [
        "later-page",
        "first-page",
        "failed-page",
        "foreign-link",
        "repeated-link",
        "redirected-page",
        "missing-collection",
    ],
)
async def test_hosted_listing_follows_every_continuation_page(
    placement, connection, config, tmp_path, vaults, monkeypatch, capsys
):
    graph_only = "h1_graph_only"
    config["vault"]["id"] = graph_only
    declaration = b4.legacy_file(tmp_path, config, graph_only).read_bytes()
    items = {name: path.read_bytes() for name, path in vaults.items()} | {graph_only: declaration}
    before = await snapshot(connection, vaults)
    children = "https://graph.microsoft.com/v1.0/sites/site/drives/drive/root:/vaults:/children"
    second = f"{children}?$skiptoken=two%2Bopaque"
    third = f"{children}?$skiptoken=three"
    requests = []

    def folders(names):
        return [{"folder": {}, "name": name} for name in names]

    def mock_store(request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fixture"
        assert request.url.host == "graph.microsoft.com", "bearer crossed the Graph origin"
        url = str(request.url)
        requests.append(url)
        if url == children:
            if placement == "first-page":
                return httpx.Response(200, json={"value": folders(items)})
            next_link = {
                "foreign-link": "https://example.invalid/continuation",
                "repeated-link": children,
            }.get(placement, second)
            return httpx.Response(
                200, json={"value": folders(VAULTS), "@odata.nextLink": next_link}
            )
        if url == second:
            if placement == "failed-page":
                return httpx.Response(404)
            if placement == "redirected-page":
                return httpx.Response(302, headers={"Location": third})
            if placement == "missing-collection":
                return httpx.Response(200, json={"@odata.nextLink": third})
            return httpx.Response(200, json={"value": [], "@odata.nextLink": third})
        if url == third:
            return httpx.Response(200, json={"value": folders([graph_only, "no_config"])})
        for name, data in items.items():
            if url.endswith(f"/{name}/vault_config.yaml:/content"):
                return httpx.Response(200, content=data)
            if url.endswith(f"/{name}/vault_config.yaml"):
                return httpx.Response(200)
        if url.endswith("/no_config/vault_config.yaml"):
            return httpx.Response(404)
        pytest.fail(f"unexpected Graph request: {url}")

    graph = SharePointGraphClient(
        site_id="site",
        drive_id="drive",
        root_path="vaults",
        token_provider=lambda: "fixture",
        http_client=httpx.Client(transport=httpx.MockTransport(mock_store), follow_redirects=True),
    )
    use_cloud_bindings(monkeypatch, graph)
    env = {"SAGE_CONVERT_ALL": "true", "SAGE_CONVERT_APPLY": "true", "SAGE_CONVERT_CONFIRM": "all"}
    assert await hosted._run_cloud(env) == 2
    reports, summary = output(capsys)
    assert await snapshot(connection, vaults) == before
    if placement in {"later-page", "first-page"}:
        assert [r["vault"] for r in reports] == [*VAULTS, graph_only]
        assert all(r["mode"] == "dry-run" for r in reports)
        assert "no existing documents schema" in reports[-1]["error"]
        assert summary[graph_only] == "refused"
        assert any(url.endswith(f"/{graph_only}/vault_config.yaml") for url in requests)
        if placement == "later-page":
            assert requests[:3] == [children, second, third]
            assert any(url.endswith("/no_config/vault_config.yaml") for url in requests)
    else:
        assert len(reports) == 1 and reports[0]["vault"] == "all"
        assert "list children" in reports[0]["error"] and not summary
        if placement in {"failed-page", "redirected-page", "missing-collection"}:
            assert requests == [children, second]
        else:
            assert requests == [children]


def test_local_cli_threads_all_first_and_apply(monkeypatch):
    async def run(*, apply, first):
        assert apply and list(first) == ["h1_c", "h1_a"]
        return 7

    monkeypatch.setattr(conversion, "_run_local_all", run, raising=False)
    assert conversion.main(["--all", "--first", "h1_c", "h1_a", "--apply"]) == 7


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize(
    "section",
    [
        {"entries": [{"edge_type": "supersedes", "resolution_policy": "none"}]},
        {
            "entries": [
                {
                    "edge_type": "custom",
                    "description": "Custom link",
                    "resolution_policy": "none",
                    "writable": True,
                }
            ]
        },
        5,
    ],
)
async def test_convert_vault_ignores_a_legacy_edge_type_registry_section(
    local, section, connection, config, tmp_path
):
    from hashlib import sha256

    name = config["vault"]["id"]
    await b4.seed_legacy_schema(connection, name)
    store = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    path = b4.legacy_file(tmp_path, config, name)

    async def run(apply, read=path.read_bytes):
        return await conversion.convert_vault(
            store,
            name,
            read,
            source=str(path),
            local_path=path if local else None,
            apply=apply,
        )

    baseline = await run(False)
    path.write_text(yaml.safe_dump(config | {"edge_type_registry": section}))
    original = path.read_bytes()
    path.write_bytes(original + b"\n")
    if local:
        with pytest.raises(ValueError, match="changed during the read"):
            await run(False, lambda: original)
    else:
        assert (await run(False, lambda: original)).legacy_sha256 == sha256(original).hexdigest()
    path.write_bytes(original)
    for apply in (False, True):
        report = await run(apply)
        assert report.fingerprint_after == baseline.fingerprint_after
        assert report.legacy_sha256 == sha256(original).hexdigest()
        assert report.legacy_sections_ignored == ["edge_type_registry"]
        assert path.read_bytes() == original
    assert baseline.legacy_sections_ignored == []
    stored, _ = await store.read_vault_config(name)
    assert "edge_type_registry" not in stored
    validated = conversion._stored_config(stored)
    assert not validated.edge_type_registry.entries
    assert validated.fingerprint() == baseline.fingerprint_after


async def test_convert_all_is_not_refused_by_a_legacy_edge_type_registry_section(vaults, capsys):
    path = vaults[VAULTS[2]]
    path.write_text(path.read_text() + "\nedge_type_registry: 5\n")
    assert await conversion._run_local_all(apply=True) == 0
    reports, summary = output(capsys)
    assert converted_in_order(reports) == list(VAULTS)
    assert summary == dict.fromkeys(VAULTS, "converted")
    assert [r["legacy_sections_ignored"] for r in reports] == [
        [],
        [],
        ["edge_type_registry"],
        [],
    ] * 2


@pytest.fixture
async def leftovers(connection, vaults):
    for name in VAULTS[2:]:
        vaults[name].rename(vaults[name].with_suffix(".saved"))
        vaults[name] = vaults[name].with_suffix(".saved")
    return vaults


async def test_convert_all_skips_a_schema_without_configuration(
    connection, vaults, capsys, monkeypatch, pg_dsn, config
):
    name = VAULTS[2]
    await connection.execute("DROP SCHEMA h1_d CASCADE")
    vaults.pop(VAULTS[3]).unlink()
    saved = vaults[name].with_suffix(".saved")
    vaults[name].rename(saved)
    monkeypatch.setattr(b4, "LEGACY", name)
    await b4.materialize_edges(pg_dsn, config)
    before = await snapshot(connection, {name: saved})
    for apply in (False, True):
        assert await conversion._run_local_all(apply=apply) == 0
        reports, summary = output(capsys)
        (skip,) = [r for r in reports if r["vault"] == name]
        assert skip["mode"] == "dry-run"
        assert skip["schema_action"] == summary[name] == "skipped: no configuration"
        assert skip["error"] is skip["config_action"] is None
        assert skip["document_count"] == 4
        assert converted_in_order(reports) == (list(VAULTS[:2]) if apply else [])
        assert await snapshot(connection, {name: saved}) == before


async def test_convert_all_refuses_first_naming_a_skipped_schema(connection, leftovers, capsys):
    before = await snapshot(connection, leftovers)
    name = VAULTS[2]
    assert await conversion._run_local_all(apply=True, first=(name,)) == 2
    reports, summary = output(capsys)
    (report,) = [r for r in reports if r["vault"] == name]
    assert report["error"] == f"--first vault '{name}' is not in the inventory"
    assert summary[name] == "refused"
    assert all(r["mode"] == "dry-run" for r in reports)
    assert await snapshot(connection, leftovers) == before


async def test_convert_all_fails_when_no_legacy_declaration_is_listed(connection, vaults, capsys):
    before = await snapshot(connection, vaults)
    store = mcp_init.resolve_stack_storage_provisioner(mcp_init.get_stack_config())
    assert await conversion.convert_all(store, [], lambda _: None, source=str, apply=True) == 2
    reports, summary = output(capsys)
    assert summary == dict.fromkeys(VAULTS, "skipped: no configuration")
    assert [r["vault"] for r in reports] == list(VAULTS)
    assert all(
        r["schema_action"] == summary[r["vault"]] and r["document_count"] == 0 for r in reports
    )
    assert await snapshot(connection, vaults) == before


async def test_single_vault_without_configuration_is_refused(connection, leftovers, capsys):
    before = await snapshot(connection, leftovers)
    assert await conversion._run_local(VAULTS[2], apply=True) == 2
    (report,), _ = output(capsys)
    assert "vault_config.yaml" in report["error"]
    assert await snapshot(connection, leftovers) == before


@pytest.mark.parametrize("after_commit", [True, False])
async def test_convert_all_labels_a_failure_after_the_commit(
    connection, vaults, monkeypatch, capsys, after_commit
):
    third = VAULTS[2]
    before = await snapshot(connection, vaults)
    sample = conversion._sample_traversals
    install = conversion._install_enforcement

    async def fail_sample(store, name, *args, migrated):
        if name == third and migrated:
            raise ValueError("sample failed")
        return await sample(store, name, *args, migrated=migrated)

    async def fail_install(conn, report):
        await install(conn, report)
        if report.vault == third and report.mode == "apply":
            raise ValueError("install failed")

    if after_commit:
        monkeypatch.setattr(conversion, "_sample_traversals", fail_sample)
    else:
        monkeypatch.setattr(conversion, "_install_enforcement", fail_install)
    assert await conversion._run_local_all(apply=True) == 2
    reports, summary = output(capsys)
    assert converted_in_order(reports) == list(VAULTS[:3])
    assert summary[third] == (
        "converted, not compared: failed after the commit" if after_commit else "apply failed"
    )
    assert [r["committed"] for r in reports] == [False] * 4 + [True, True, after_commit]
    after = await snapshot(connection, vaults)
    assert all(after[name][1]["vault_config"] for name in VAULTS[:2])
    assert after[VAULTS[3]] == before[VAULTS[3]]
    if after_commit:
        assert after[third][1]["vault_config"]
    else:
        assert after[third] == before[third]


async def test_convert_all_refuses_unreadable_unmigrated_schema_by_name(connection, vaults, capsys):
    name = "h1_broken"
    await b4.seed_legacy_schema(connection, name)
    await connection.execute("CREATE TABLE h1_broken.vault_config AS SELECT '{}'::jsonb AS config")
    before = await snapshot(connection, vaults)
    assert await conversion._run_local_all(apply=True) == 2
    reports, summary = output(capsys)
    assert summary == dict.fromkeys(VAULTS, "dry run passed") | {name: "refused"}
    assert all(r["mode"] == "dry-run" for r in reports)
    (refused,) = [r for r in reports if r["vault"] == name]
    assert "generation" in refused["error"]
    assert await snapshot(connection, vaults) == before


async def test_convert_vault_preserves_binding_specific_legacy_encoding(
    vaults, capsys, monkeypatch
):
    path = vaults[VAULTS[1]]
    path.write_bytes(path.read_text().encode("utf-16"))
    assert await conversion._run_local_all(apply=False) == 2
    reports, summary = output(capsys)
    assert summary[VAULTS[1]] == "refused"
    assert "decode" in reports[1]["error"]
    graph = Graph({name: p.read_bytes() for name, p in vaults.items()})
    use_cloud_bindings(monkeypatch, graph)
    assert await hosted._run_cloud({"SAGE_CONVERT_ALL": "true"}) == 0
    reports, summary = output(capsys)
    assert summary == dict.fromkeys(VAULTS, "dry run passed")
    assert all(r["mode"] == "dry-run" for r in reports)
