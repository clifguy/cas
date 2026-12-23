"""Deleting a vault keeps a tree another stored vault also holds."""

import json

import pytest

from sage.maintenance._internal import resolve_vault_config
from sage.maintenance.delete_vault import delete_vault
from sage.mcp_init import get_stack_config, initialize_services, resolve_stack_storage_provisioner
from sage.models.enums import SourceType
from sage.models.schemas import CreateVaultRequest, IngestRequest, UpdateVaultConfigRequest
from sage.services.vault_registry import VaultRegistryService
from sage.vault_source_binding import FilesystemVaultSourceStore
from tests.helpers.pipeline_wait import await_pipeline_idle

pytestmark = pytest.mark.asyncio

KEEPER, GOING = "keeper_v", "going_v"


@pytest.fixture
async def shared(tmp_path, monkeypatch):
    root = tmp_path / "vaults"
    root.mkdir()
    monkeypatch.setenv("SAGE_VAULT_ROOT", str(root))
    monkeypatch.setenv("SAGE_TEST_STUB_PROVIDERS", "1")
    vaults: dict = {}
    service = VaultRegistryService(vaults, initialize_services)
    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    opened = []
    try:
        for vault_id in (KEEPER, GOING):
            await service.create_vault(
                CreateVaultRequest(config=service.get_default_config(vault_id, vault_id, "o"))
            )
            opened.append(vaults[vault_id])
        (root / KEEPER / "sources" / "a.md").write_text("# A\n\ncanonical")
        keeper = vaults[KEEPER]
        document = (
            await keeper.ingestion_service.ingest(
                IngestRequest(source="a.md", source_type=SourceType.MARKDOWN)
            )
        ).document
        await await_pipeline_idle(keeper.graph_store, document.id, service=keeper.ingestion_service)
        yield root, vaults, service, provisioner, root / KEEPER / "sources" / document.source_path
    finally:
        for services in {id(s): s for s in [*opened, *vaults.values()]}.values():
            await services.ingestion_service.stop_worker()
            services.close_timing()
            await services.close_storage()
        for vault_id in (KEEPER, GOING):
            await provisioner.drop_vault_schema(vault_id)


async def _repoint(vaults, vault_id: str, **roots) -> None:
    config = vaults[vault_id].vault_config_service
    section = config.get_config()["vault"] | {k: str(v) for k, v in roots.items()}
    await config.update_config(vault_id, UpdateVaultConfigRequest(vault=section), force=False)


async def _delete(shared, tmp_path, vault_id=GOING, *, apply=True) -> tuple[int, dict]:
    root, vaults, _, provisioner, _ = shared
    code = await delete_vault(
        vault_id=vault_id,
        source_store=FilesystemVaultSourceStore(root),
        provisioner=provisioner,
        vault_root=root,
        snapshot_dir=tmp_path / "deletions",
        reason="r",
        apply=apply,
        registry=vaults,
        input_fn=lambda _prompt: vault_id,
        dump_runner=lambda _argv: None,
    )
    receipts = sorted((tmp_path / "deletions").glob("*/receipt.json"))
    return code, json.loads(receipts[-1].read_text())["targets"] if receipts else {}


@pytest.mark.parametrize(
    "overlap", ["same", "inside", "contains", "brain", "elsewhere_in_its_directory"]
)
async def test_a_tree_another_vault_holds_is_kept(shared, tmp_path, overlap):
    """Rivals: matching only an equal path, or only the roots the other vault names."""
    root, vaults, _, provisioner, kept = shared
    keeper = root / KEEPER
    nested, other = keeper / "sources" / "nested", keeper / "other"
    for directory in (nested, other):
        directory.mkdir()
        (directory / "n.md").write_text("n")
    roots = {
        "same": {"storage_root": keeper / "sources"},
        "inside": {"storage_root": nested},
        "contains": {"storage_root": keeper},
        "brain": {"brain_root": keeper / "sources"},
        "elsewhere_in_its_directory": {"storage_root": other},
    }[overlap]
    await _repoint(vaults, GOING, **roots)

    code, targets = await _delete(shared, tmp_path)

    assert code == 0
    assert (nested / "n.md").exists() and (other / "n.md").exists()
    assert kept.read_text() == "# A\n\ncanonical"
    (name,) = roots
    assert targets[name]["status"].startswith("skipped")
    assert KEEPER in targets[name]["detail"]
    assert targets["vault_dir"]["status"] == "removed"
    (audit,) = (tmp_path / "deletions").glob("*/deletion_audit.jsonl")
    assert json.loads(audit.read_text())["targets"] == targets
    assert not await provisioner.schema_exists(GOING)


async def test_a_foreign_root_inside_the_vaults_own_directory_is_kept(shared, tmp_path):
    root, vaults, _, _, _ = shared
    foreign = root / GOING / "lent"
    foreign.mkdir()
    (foreign / "x.md").write_text("x")
    await _repoint(vaults, KEEPER, storage_root=foreign)
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert (foreign / "x.md").exists()
    assert targets["vault_dir"]["status"].startswith("skipped")
    assert targets["storage_root"]["status"] == "removed"


async def test_the_claim_is_read_from_the_stored_rows(shared, tmp_path):
    """Rival: consulting the registry, which the command line does not have."""
    _, vaults, _, _, kept = shared
    await _repoint(vaults, GOING, storage_root=kept.parent)
    keeper = vaults.pop(KEEPER)
    try:
        code, _ = await _delete(shared, tmp_path)
    finally:
        vaults[KEEPER] = keeper
    assert code == 0
    assert kept.exists()


async def test_a_stored_configuration_that_no_longer_validates_still_counts(shared, tmp_path):
    """Rival: loading the other vaults as configurations and passing over a failure."""
    root, vaults, _, provisioner, _ = shared
    lent = root / GOING / "lent"
    lent.mkdir()
    (lent / "x.md").write_text("x")
    await _repoint(vaults, KEEPER, storage_root=lent)
    async with provisioner._plain_connection() as conn:
        await conn.execute(
            f"UPDATE {KEEPER}.vault_config SET config = config - 'document_types'"  # noqa: S608
        )
    with pytest.raises(ValueError):
        await resolve_vault_config(provisioner, KEEPER)
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert (lent / "x.md").exists()
    assert KEEPER in targets["vault_dir"]["detail"]


async def test_a_schema_no_vault_can_be_named_after_is_passed_over(shared, tmp_path):
    """Control for reading the other rows: another application may share the database."""
    root, _, _, provisioner, _ = shared
    async with provisioner._plain_connection() as conn:
        await conn.execute('CREATE SCHEMA "Other-App" CREATE TABLE documents (id text)')
    try:
        code, _ = await _delete(shared, tmp_path)
    finally:
        async with provisioner._plain_connection() as conn:
            await conn.execute('DROP SCHEMA "Other-App" CASCADE')
    assert code == 0
    assert not (root / GOING).exists()


async def test_a_claim_made_while_the_prompt_waits_counts(shared, tmp_path, monkeypatch):
    """Rival: reading the claims only when the plan is printed."""
    root, vaults, _, provisioner, _ = shared
    claimed = root / GOING / "sources"
    (claimed / "late.md").write_text("late")
    exists = provisioner.schema_exists

    async def repoint_first(vault_id):
        await _repoint(vaults, KEEPER, storage_root=claimed)
        return await exists(vault_id)

    # The shared fixture still needs its database settings for teardown.
    with monkeypatch.context() as patch:
        patch.setattr(type(provisioner), "schema_exists", lambda _self, vid: repoint_first(vid))
        code, _ = await _delete(shared, tmp_path)
    assert code == 0
    assert (claimed / "late.md").exists()


async def test_the_plan_names_the_trees_it_will_keep(shared, tmp_path, capsys):
    root, vaults, _, _, kept = shared
    await _repoint(vaults, GOING, storage_root=kept.parent)
    await _repoint(vaults, KEEPER, brain_root=root / GOING / "lent")
    code, _ = await _delete(shared, tmp_path, apply=False)
    assert code == 0
    plan = capsys.readouterr().out
    assert f"storage_root {kept.parent} is also held by vault {KEEPER}" in plan
    assert f"vault_dir {root / GOING} is also held by vault {KEEPER}" in plan
    assert "brain_root" not in plan.partition("reason:")[2]


async def test_the_last_holder_removes_the_tree(shared, tmp_path):
    root, vaults, _, _, kept = shared
    await _repoint(vaults, GOING, storage_root=root / KEEPER / "sources")
    await _delete(shared, tmp_path, KEEPER)
    assert kept.exists()
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert not kept.exists()


async def test_unshared_roots_are_removed(shared, tmp_path):
    """Control."""
    root, *_, kept = shared
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert {t["status"] for t in targets.values()} == {"removed"}
    assert not (root / GOING).exists()
    assert kept.exists()


@pytest.mark.parametrize("spelling", ["link", "letter_case"])
async def test_another_spelling_of_the_same_tree_is_kept(shared, tmp_path, spelling):
    """Rival: comparing the paths as text."""
    root, vaults, _, _, kept = shared
    if spelling == "link":
        nested = kept.parent / "nested"
        nested.mkdir()
        alias = root / "link"
        alias.symlink_to(nested)
    else:
        alias = root / KEEPER.upper() / "sources"
        if not alias.exists():
            pytest.skip("the filesystem distinguishes letter case")
    await _repoint(vaults, GOING, storage_root=alias)
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert kept.exists()
    assert alias.exists()
    assert targets["storage_root"]["status"].startswith("skipped")


@pytest.mark.parametrize("spelling", ["home", "link_kept_there", "by_way_of_a_link"])
async def test_a_directory_the_other_vault_reaches_through_this_one_is_kept(
    shared, tmp_path, monkeypatch, spelling
):
    """Rivals: comparing the other vault's path unexpanded, or only as resolved."""
    root, vaults, _, _, _ = shared
    sources, away = root / GOING / "sources", root / "away"
    away.mkdir()
    (sources / "link").symlink_to(away)
    (root / "shortcut").symlink_to(sources)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = {
        "home": f"~/{root.name}/{GOING}/sources",
        "link_kept_there": sources / "link",
        "by_way_of_a_link": root / "shortcut" / "link",
    }[spelling]
    await _repoint(vaults, KEEPER, storage_root=path)
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert (sources / "link").exists()
    for name in ("storage_root", "vault_dir"):
        assert KEEPER in targets[name].get("detail", "")


async def test_a_shared_directory_outside_the_vault_root_names_its_other_holder(shared, tmp_path):
    """Rival: reporting only that it lies outside, which hides that it is in use."""
    _, _, _, provisioner, _ = shared
    outside = tmp_path / "outside"
    outside.mkdir()
    async with provisioner._plain_connection() as conn:
        for vault_id in (KEEPER, GOING):
            await conn.execute(
                f"UPDATE {vault_id}.vault_config SET config = "  # noqa: S608
                "jsonb_set(config, '{vault,storage_root}', to_jsonb(%s::text))",
                [str(outside)],
            )
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert outside.exists()
    assert KEEPER in targets["storage_root"]["detail"]


async def test_a_delete_that_removes_no_directory_reads_no_other_vault(
    shared, tmp_path, monkeypatch
):
    """Control: with its own row gone, only the schema is dropped."""
    root, _, _, provisioner, _ = shared
    async with provisioner._plain_connection() as conn:
        await conn.execute(f"DELETE FROM {GOING}.vault_config")  # noqa: S608
    read = type(provisioner).read_vault_config

    async def failing(self, vault_id, **kwargs):
        if vault_id == KEEPER:
            raise RuntimeError("row unreadable")
        return await read(self, vault_id, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(type(provisioner), "read_vault_config", failing)
        code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert targets == {}
    assert (root / GOING).exists()
    assert not await provisioner.schema_exists(GOING)


async def test_an_unreadable_claim_stops_the_delete(shared, tmp_path, monkeypatch):
    """Rival: treating a row that cannot be read as claiming nothing."""
    root, vaults, _, provisioner, kept = shared
    read = type(provisioner).read_vault_config

    async def failing(self, vault_id, **kwargs):
        if vault_id == KEEPER:
            raise RuntimeError("row unreadable")
        return await read(self, vault_id, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(type(provisioner), "read_vault_config", failing)
        with pytest.raises(RuntimeError, match="row unreadable"):
            await _delete(shared, tmp_path)
    assert (root / GOING / "sources").exists()
    assert kept.exists()
    assert await provisioner.schema_exists(GOING)


async def test_snapshot_retargets_link_but_the_guarded_brain_tree_is_shared(
    shared, tmp_path, monkeypatch
):
    root, vaults, _, provisioner, source = shared
    retained = source.read_bytes()
    alias = root / "brain-link"
    alias.symlink_to(source.parent, target_is_directory=True)
    await _repoint(vaults, GOING, brain_root=alias)
    exists = provisioner.schema_exists

    async def switch_link(vault_id):
        alias.unlink()
        alias.symlink_to(root / GOING, target_is_directory=True)
        return await exists(vault_id)

    monkeypatch.setattr(type(provisioner), "schema_exists", lambda _, vid: switch_link(vid))
    code, targets = await _delete(shared, tmp_path)
    assert code == 0
    assert source.read_bytes() == retained
    assert targets["brain_root"]["status"] == "skipped (held by another vault)"
