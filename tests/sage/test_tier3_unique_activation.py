"""A declared tier3 ``unique_keys`` constraint is enforced or visibly refused.

Coverage for CAS-ADR-031 activation:

* Declaring a ``unique_keys`` entry through ``update_vault_config`` or
  ``create_vault`` builds its index in the same operation, so a duplicate
  ingest is refused without a separate ``migrate_vault`` call.
* A declaration whose portfolio already collides is refused by the config
  write (``tier3_unique_activation_blocked``), on the dry run as on the real
  run, and nothing is persisted.
* Loading or reloading a vault activates its clean declarations, however the
  configuration arrived.
* A declaration whose index is absent refuses every write it governs with
  ``tier3_unique_constraint_inactive``; writes it does not govern proceed.
* Withdrawing a declaration drops its index.
* The ingest dry run reports the active subset beside the declared one.
* A tier3 update that collides reports ``tier3_unique_constraint_violation``.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.services.vault_registry import VaultRegistryService
from sage.storage_binding import PostgresVaultStorageProvisioner
from sage.vault_management import bound_vault_root
from tests.helpers.pipeline_wait import drain_vaults
from tests.sage.test_vault_config_postgres import paused_config_call

VAULT = "test_vault"

TICKET_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "ticket_id": {"type": "string", "pattern": r"^T-\d{4}$"},
        "ticket_priority": {"type": "string", "enum": ["high", "medium", "low"]},
    },
}


def _doc_types(*, unique: bool) -> dict:
    ticket: dict = {"value": "ticket", "label": "Ticket", "metadata_schema": TICKET_SCHEMA}
    if unique:
        ticket["unique_keys"] = ["ticket_id"]
    return {
        "doc_types": [
            {"value": "note", "label": "Note"},
            {"value": "memo", "label": "Memo"},
            # Shares the ticket schema without declaring it unique, so a
            # record can carry ticket_id before being retyped to ticket.
            {"value": "draft", "label": "Draft", "metadata_schema": TICKET_SCHEMA},
            ticket,
        ]
    }


@pytest.fixture
def base_config_dict(minimal_vault_config_dict) -> dict:
    cfg = copy.deepcopy(minimal_vault_config_dict)
    cfg["document_types"] = _doc_types(unique=False)
    return cfg


@pytest.fixture
async def app(base_config_dict, declare_vault):
    config = VaultConfig.model_validate(base_config_dict)
    app = create_app(config=config)
    generation = await declare_vault(base_config_dict)
    await _initialize_services(app, config, from_declaration=True)
    app.state.vault_registry[config.vault.id].config_generation = generation
    yield app
    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _seed(tmp_vault_dir: Path, name: str, body: str | None = None) -> str:
    full = tmp_vault_dir / "sources" / name
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(body or f"# {name}\n\nBody of {name}.")
    return name


async def _ingest(
    client,
    tmp_vault_dir: Path,
    name: str,
    ticket_id: str | None,
    *,
    predecessor_id: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    doc_type: str | None = None,
    vault: str = VAULT,
    seed_root: Path | None = None,
):
    _seed(seed_root or tmp_vault_dir, name)
    payload: dict = {
        "source": name,
        "source_type": "markdown",
        "metadata": {"doc_type": doc_type or ("ticket" if ticket_id is not None else "note")},
    }
    if force:
        payload["force"] = True
    if ticket_id is not None:
        payload["tier3_metadata"] = {"ticket_id": ticket_id, "ticket_priority": "medium"}
    if predecessor_id is not None:
        payload["predecessor_id"] = predecessor_id
    if dry_run:
        payload["dry_run"] = True
    return await client.post(f"/sage_vaults/{vault}/documents", json=payload)


async def _ingest_ok(client, tmp_vault_dir, name, ticket_id, **kwargs) -> str:
    resp = await _ingest(client, tmp_vault_dir, name, ticket_id, **kwargs)
    assert resp.status_code == 201, resp.text
    return resp.json()["document"]["id"]


async def _put_doc_types(client, doc_types: dict, *, dry_run: bool = False):
    body: dict = {"document_types": doc_types}
    if dry_run:
        body["dry_run"] = True
    return await client.put(f"/sage_vaults/{VAULT}/config", json=body)


async def _index_exists(app, field: str = "ticket_id", vault: str = VAULT) -> bool:
    services = app.state.vault_registry[vault]
    return await services.graph_store.tier3_unique_index_exists("ticket", field)


def _declared_unique_keys(config_body: dict) -> list | None:
    ticket = next(
        dt for dt in config_body["document_types"]["doc_types"] if dt["value"] == "ticket"
    )
    return ticket.get("unique_keys")


async def _reload_with(app, config_dict: dict) -> None:
    """Load a declaration that did not pass through the config write tools."""
    from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner

    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    _, generation = await provisioner.read_vault_config(VAULT)
    result = await provisioner.update_vault_config(
        VAULT,
        VaultConfig.model_validate(config_dict),
        generation,
    )
    assert result[:2] == (True, generation + 1)
    registry: VaultRegistryService = app.state.vault_registry_service
    await registry.reload_vault(VAULT)


# ---------------------------------------------------------------------------
# Activation on config writes
# ---------------------------------------------------------------------------


async def test_update_config_declaration_enforces_without_migrate(app, client, tmp_vault_dir):
    """Adding ``unique_keys`` through the config write makes the very next
    duplicate ingest fail, with no ``migrate_vault`` call between."""
    resp = await _put_doc_types(client, _doc_types(unique=True))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {"doc_type": "ticket", "field": "ticket_id"} in body["tier3_uniqueness_activations"]
    assert body["tier3_uniqueness_collisions"] == []
    assert await _index_exists(app)

    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    second = await _ingest(client, tmp_vault_dir, "b.md", "T-0001")
    assert second.status_code == 409, second.text
    assert second.json()["code"] == "tier3_unique_constraint_violation"


async def test_without_declaration_duplicates_land(app, client, tmp_vault_dir):
    """Control: with no declaration the same pair of ingests both land."""
    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")
    assert not await _index_exists(app)


async def test_create_vault_declaration_enforces_without_migrate(app, client):
    config = VaultRegistryService.get_default_config("uniq_vault", "Uniq Vault", "testuser")
    root = bound_vault_root()
    sources = root / "uniq_vault" / "sources"
    config["vault"]["storage_root"] = str(sources)
    config["vault"]["brain_root"] = str(root / "uniq_vault" / "brain")
    config["document_types"]["doc_types"].append(
        {
            "value": "ticket",
            "label": "Ticket",
            "metadata_schema": TICKET_SCHEMA,
            "unique_keys": ["ticket_id"],
        }
    )
    resp = await client.post("/sage_vaults", json={"config": config})
    assert resp.status_code == 201, resp.text
    assert await _index_exists(app, vault="uniq_vault")

    first = await _ingest(
        client, sources, "a.md", "T-0001", vault="uniq_vault", seed_root=sources.parent
    )
    assert first.status_code == 201, first.text
    second = await _ingest(
        client, sources, "b.md", "T-0001", vault="uniq_vault", seed_root=sources.parent
    )
    assert second.status_code == 409, second.text
    assert second.json()["code"] == "tier3_unique_constraint_violation"


async def test_update_config_refused_when_portfolio_collides(app, client, tmp_vault_dir):
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    b = await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")

    for dry_run in (True, False):
        resp = await _put_doc_types(client, _doc_types(unique=True), dry_run=dry_run)
        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["code"] == "tier3_unique_activation_blocked"
        (collision,) = body["detail"]["collisions"]
        assert collision["doc_type"] == "ticket"
        assert collision["field"] == "ticket_id"
        assert collision["value"] == "T-0001"
        assert collision["document_ids"] == sorted([a, b])

    current = (await client.get(f"/sage_vaults/{VAULT}/config")).json()
    assert _declared_unique_keys(current) is None
    assert not await _index_exists(app)


async def test_archived_chain_head_still_collides(app, client, tmp_vault_dir):
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    resp = await client.post(
        f"/sage_vaults/{VAULT}/lifecycles",
        json={"items": [{"document_id": a, "action": "archive"}]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["status"] == "success", resp.text
    await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")

    resp = await _put_doc_types(client, _doc_types(unique=True))
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "tier3_unique_activation_blocked"


async def test_superseded_predecessor_does_not_collide(app, client, tmp_vault_dir):
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    await _ingest_ok(client, tmp_vault_dir, "a2.md", "T-0001", predecessor_id=a)

    resp = await _put_doc_types(client, _doc_types(unique=True))
    assert resp.status_code == 200, resp.text
    assert await _index_exists(app)


async def test_withdrawn_declaration_drops_its_index(app, client, tmp_vault_dir):
    assert (await _put_doc_types(client, _doc_types(unique=True))).status_code == 200
    assert await _index_exists(app)

    resp = await _put_doc_types(client, _doc_types(unique=False))
    assert resp.status_code == 200, resp.text
    assert not await _index_exists(app)
    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")


# ---------------------------------------------------------------------------
# Activation at load
# ---------------------------------------------------------------------------


async def test_reload_activates_clean_declaration(app, client, base_config_dict, tmp_vault_dir):
    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    declared = copy.deepcopy(base_config_dict)
    declared["document_types"] = _doc_types(unique=True)

    await _reload_with(app, declared)

    assert await _index_exists(app)
    dup = await _ingest(client, tmp_vault_dir, "b.md", "T-0001")
    assert dup.status_code == 409, dup.text
    assert dup.json()["code"] == "tier3_unique_constraint_violation"


# ---------------------------------------------------------------------------
# Writes governed by an inactive declaration are refused
# ---------------------------------------------------------------------------


@pytest.fixture
async def inactive_vault(app, client, base_config_dict, tmp_vault_dir):
    """A vault whose ticket_id declaration arrived at load over a colliding
    portfolio, so its index could not be built."""
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    b = await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")
    declared = copy.deepcopy(base_config_dict)
    declared["document_types"] = _doc_types(unique=True)
    await _reload_with(app, declared)
    assert not await _index_exists(app)
    return {"a": a, "b": b, "config": declared}


def _assert_inactive(resp) -> None:
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "tier3_unique_constraint_inactive", body
    assert body["detail"] == {"doc_type": "ticket", "field": "ticket_id"}


async def test_inactive_declaration_refuses_ingest(inactive_vault, client, tmp_vault_dir):
    _assert_inactive(await _ingest(client, tmp_vault_dir, "c.md", "T-0002"))


async def test_inactive_declaration_refuses_supersession(inactive_vault, client, tmp_vault_dir):
    _assert_inactive(
        await _ingest(client, tmp_vault_dir, "a2.md", "T-0001", predecessor_id=inactive_vault["a"])
    )


async def test_inactive_declaration_refuses_ingest_dry_run(inactive_vault, client, tmp_vault_dir):
    _assert_inactive(await _ingest(client, tmp_vault_dir, "c.md", "T-0002", dry_run=True))


async def test_inactive_declaration_refuses_unique_field_update(inactive_vault, client):
    resp = await client.post(
        f"/sage_vaults/{VAULT}/metadata",
        json={
            "items": [
                {
                    "document_id": inactive_vault["a"],
                    "tier3_metadata": {"set": {"ticket_id": "T-0009"}},
                }
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    (result,) = resp.json()["results"]
    assert result["status"] == "error", result
    assert result["error"]["error"] == "tier3_unique_constraint_inactive"
    assert result["error"]["detail"] == {"doc_type": "ticket", "field": "ticket_id"}


async def test_inactive_declaration_leaves_ungoverned_writes_alone(
    inactive_vault, client, tmp_vault_dir
):
    """Control: a write that neither creates a row of the doc_type nor
    touches the declared field is not governed by it."""
    await _ingest_ok(client, tmp_vault_dir, "n.md", None)
    resp = await client.post(
        f"/sage_vaults/{VAULT}/metadata",
        json={
            "items": [
                {
                    "document_id": inactive_vault["a"],
                    "tier3_metadata": {"set": {"ticket_priority": "high"}},
                }
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["status"] == "success", resp.text


async def test_inactive_pair_does_not_block_unrelated_config_edit(inactive_vault, client):
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append({"value": "report", "label": "Report"})
    resp = await _put_doc_types(client, doc_types)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    (collision,) = body["tier3_uniqueness_collisions"]
    assert collision["field"] == "ticket_id"
    assert collision["document_ids"] == sorted([inactive_vault["a"], inactive_vault["b"]])


# ---------------------------------------------------------------------------
# Dry run reports the active subset
# ---------------------------------------------------------------------------


async def test_dry_run_reports_active_unique_fields(app, client, tmp_vault_dir):
    assert (await _put_doc_types(client, _doc_types(unique=True))).status_code == 200
    resp = await _ingest(client, tmp_vault_dir, "a.md", "T-0001", dry_run=True)
    assert resp.status_code == 200, resp.text
    requirements = resp.json()["requirements"]
    assert requirements["unique_tier3_fields"] == ["ticket_id"]
    assert requirements["active_unique_tier3_fields"] == ["ticket_id"]


async def test_dry_run_reports_inactive_field_as_not_active(inactive_vault, client, tmp_vault_dir):
    """A preview whose payload does not carry the declared field is not
    refused, and reports the declared field as inactive."""
    _seed(tmp_vault_dir, "p.md")
    resp = await client.post(
        f"/sage_vaults/{VAULT}/documents",
        json={
            "source": "p.md",
            "source_type": "markdown",
            "metadata": {"doc_type": "ticket"},
            "tier3_metadata": {"ticket_priority": "low"},
            "dry_run": True,
        },
    )
    assert resp.status_code == 200, resp.text
    requirements = resp.json()["requirements"]
    assert requirements["unique_tier3_fields"] == ["ticket_id"]
    assert requirements["active_unique_tier3_fields"] == []


# ---------------------------------------------------------------------------
# A colliding tier3 update reports the typed violation
# ---------------------------------------------------------------------------


async def test_colliding_update_reports_typed_violation(app, client, tmp_vault_dir):
    assert (await _put_doc_types(client, _doc_types(unique=True))).status_code == 200
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    b = await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0002")

    resp = await client.post(
        f"/sage_vaults/{VAULT}/metadata",
        json={"items": [{"document_id": b, "tier3_metadata": {"set": {"ticket_id": "T-0001"}}}]},
    )
    assert resp.status_code == 200, resp.text
    (result,) = resp.json()["results"]
    assert result["status"] == "error", result
    assert result["error"]["error"] == "tier3_unique_constraint_violation"
    detail = result["error"]["detail"]
    assert detail["field"] == "ticket_id"
    assert detail["colliding_value"] == "T-0001"
    assert detail["existing_document_id"] == a


async def test_create_vault_refused_over_colliding_surviving_storage(app, client):
    """An id re-created over storage that survived an eviction can already
    hold colliding rows; declaring the key over them is refused and the
    vault is not registered."""
    config = VaultRegistryService.get_default_config("again_vault", "Again", "testuser")
    root = bound_vault_root()
    sources = root / "again_vault" / "sources"
    config["vault"]["storage_root"] = str(sources)
    config["vault"]["brain_root"] = str(root / "again_vault" / "brain")
    config["document_types"]["doc_types"].append(
        {"value": "ticket", "label": "Ticket", "metadata_schema": TICKET_SCHEMA}
    )
    assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201
    for name in ("a.md", "b.md"):
        resp = await _ingest(
            client, sources, name, "T-0001", vault="again_vault", seed_root=sources.parent
        )
        assert resp.status_code == 201, resp.text
    await drain_vaults({"again_vault": app.state.vault_registry["again_vault"]})
    evicted = app.state.vault_registry.pop("again_vault")
    evicted.close_timing()
    await evicted.close_storage()

    from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner

    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    async with provisioner._plain_connection() as connection:
        await connection.execute("DELETE FROM again_vault.vault_config")

    config["document_types"]["doc_types"][-1]["unique_keys"] = ["ticket_id"]
    # A clean declaration beside the colliding one: its index is built during
    # the load and must not survive the refusal.
    config["document_types"]["doc_types"].append(
        {
            "value": "spec",
            "label": "Spec",
            "metadata_schema": TICKET_SCHEMA,
            "unique_keys": ["ticket_id"],
        }
    )
    resp = await client.post("/sage_vaults", json={"config": config})
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "tier3_unique_activation_blocked"
    (collision,) = body["detail"]["collisions"]
    assert collision["value"] == "T-0001"
    assert "again_vault" not in app.state.vault_registry
    survivor = await app.state.vault_registry[VAULT].graph_store._fetch_rows(
        "SELECT indexname FROM pg_indexes WHERE indexname = %s",
        ("idx_tier3_unique_spec_ticket_id",),
    )
    assert survivor == []


# ---------------------------------------------------------------------------
# The remaining governed write paths
# ---------------------------------------------------------------------------


async def test_inactive_declaration_refuses_force_reingest(inactive_vault, client, tmp_vault_dir):
    _assert_inactive(await _ingest(client, tmp_vault_dir, "a.md", "T-0001", force=True))


async def test_inactive_declaration_refuses_force_reingest_dry_run(
    inactive_vault, client, tmp_vault_dir
):
    _assert_inactive(
        await _ingest(client, tmp_vault_dir, "a.md", "T-0001", force=True, dry_run=True)
    )


async def test_inactive_declaration_refuses_upload_preview(inactive_vault, app):
    """The checks run before an upload's bytes arrive refuse it too."""
    from sage.api.errors import Tier3UniqueConstraintInactiveError
    from sage.models.enums import SourceType
    from sage.models.schemas import IngestRequest

    ingestion = app.state.vault_registry[VAULT].ingestion_service
    with pytest.raises(Tier3UniqueConstraintInactiveError) as excinfo:
        await ingestion.validate_without_bytes(
            IngestRequest(
                source="/nowhere/upload.md",
                source_type=SourceType.MARKDOWN,
                metadata={"doc_type": "ticket"},
                tier3_metadata={"ticket_id": "T-0003"},
                dry_run=True,
            )
        )
    assert excinfo.value.detail == {"doc_type": "ticket", "field": "ticket_id"}


async def test_inactive_declaration_refuses_retype_carrying_the_field(
    inactive_vault, client, tmp_vault_dir
):
    """Moving a record that already carries the field into the declaring
    doc_type is governed by the declaration, with no tier3 patch at all."""
    draft = await _ingest_ok(client, tmp_vault_dir, "d.md", "T-0007", doc_type="draft")
    resp = await client.post(
        f"/sage_vaults/{VAULT}/metadata",
        json={"items": [{"document_id": draft, "doc_type": "ticket"}]},
    )
    assert resp.status_code == 200, resp.text
    (result,) = resp.json()["results"]
    assert result["status"] == "error", result
    assert result["error"]["error"] == "tier3_unique_constraint_inactive"


async def test_colliding_force_reingest_reports_typed_violation(app, client, tmp_vault_dir):
    assert (await _put_doc_types(client, _doc_types(unique=True))).status_code == 200
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0002")

    resp = await _ingest(client, tmp_vault_dir, "b.md", "T-0001", force=True)
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "tier3_unique_constraint_violation"
    assert body["detail"]["existing_document_id"] == a


# ---------------------------------------------------------------------------
# Nothing is left behind when a config write fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("winner_declares_unique", [False, True])
async def test_stale_config_update_leaves_only_the_winners_unique_indexes(
    app, client, tmp_vault_dir, monkeypatch, winner_declares_unique
):
    registry = app.state.vault_registry_service
    build = registry.build_config_replacement
    started = asyncio.Event()
    resume = asyncio.Event()

    async def pause_first_build(vault_id, config, vocabulary):
        if not started.is_set():
            started.set()
            await resume.wait()
        return await build(vault_id, config, vocabulary)

    monkeypatch.setattr(registry, "build_config_replacement", pause_first_build)
    loser = asyncio.create_task(_put_doc_types(client, _doc_types(unique=True)))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not await _index_exists(app)
        payload = {"timing": {"enabled": False}}
        if winner_declares_unique:
            payload["document_types"] = _doc_types(unique=True)
        winner = await client.put(f"/sage_vaults/{VAULT}/config", json=payload)
        assert winner.status_code == 200, winner.text
        assert winner.json()["config_version"] == "2"
        assert await _index_exists(app) is winner_declares_unique
    finally:
        resume.set()
        refused = await asyncio.wait_for(loser, timeout=10)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "stale_vault_config"
    assert await _index_exists(app) is winner_declares_unique

    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    duplicate = await _ingest(client, tmp_vault_dir, "b.md", "T-0001")
    assert duplicate.status_code == (409 if winner_declares_unique else 201), duplicate.text


async def test_failed_config_persist_leaves_no_index(app, client, monkeypatch):
    from sage.storage_binding import PostgresVaultStorageProvisioner

    async def refuse(*_args, **_kwargs):
        raise OSError("storage failure")

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "update_vault_config", refuse)
    with pytest.raises(OSError):
        await _put_doc_types(client, _doc_types(unique=True))
    assert not await _index_exists(app)


async def test_failed_reload_leaves_no_index(app, client, monkeypatch):
    registry = app.state.vault_registry_service

    async def refuse(*_args, **_kwargs):
        raise RuntimeError("reload failed")

    monkeypatch.setattr(registry, "build_config_replacement", refuse)
    with pytest.raises(RuntimeError):
        await _put_doc_types(client, _doc_types(unique=True))
    assert not await _index_exists(app)
    current = (await client.get(f"/sage_vaults/{VAULT}/config")).json()
    assert _declared_unique_keys(current) is None


async def test_index_build_refuses_a_collision_the_scan_missed(
    app, client, tmp_vault_dir, monkeypatch
):
    """The build is the authority: a duplicate the pre-write scan did not
    see -- one written between the scan and the build -- still refuses the
    write and leaves no index."""
    scan = PostgresVaultStorageProvisioner.find_unique_key_collisions
    scans = 0

    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")

    async def blind_scan(*args, **kwargs):
        nonlocal scans
        scans += 1
        if scans == 1:
            return []
        return await scan(*args, **kwargs)

    monkeypatch.setattr(PostgresVaultStorageProvisioner, "find_unique_key_collisions", blind_scan)
    resp = await _put_doc_types(client, _doc_types(unique=True))
    assert scans == 2
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "tier3_unique_activation_blocked"
    assert not await _index_exists(app)
    current = (await client.get(f"/sage_vaults/{VAULT}/config")).json()
    assert _declared_unique_keys(current) is None


# ---------------------------------------------------------------------------
# Vault load survives an activation it cannot complete
# ---------------------------------------------------------------------------


async def test_load_survives_an_index_build_error(app, client, base_config_dict, monkeypatch):
    """A build failure that is not a collision -- a lock wait that timed
    out, a dropped connection -- leaves the pair unenforced and the vault
    serving, rather than dropping the vault from the registry."""
    from psycopg import errors as pg_errors

    from sage.storage.postgres import graph_store

    attempts = []

    async def fail(conn, schema, doc_type, field):
        attempts.append((schema, doc_type, field))
        raise pg_errors.LockNotAvailable("lock timeout")

    monkeypatch.setattr(graph_store, "build_tier3_unique_index_on", fail)
    declared = copy.deepcopy(base_config_dict)
    declared["document_types"] = _doc_types(unique=True)
    await _reload_with(app, declared)
    assert attempts == [(VAULT, "ticket", "ticket_id")]

    assert VAULT in app.state.vault_registry
    assert (await client.get(f"/sage_vaults/{VAULT}/config")).status_code == 200
    assert not await _index_exists(app)


async def test_reload_drops_an_index_no_longer_declared(
    app, client, base_config_dict, tmp_vault_dir
):
    """A declaration withdrawn outside the config write -- an edited file
    reloaded, say -- releases its index at load."""
    assert (await _put_doc_types(client, _doc_types(unique=True))).status_code == 200
    assert await _index_exists(app)

    await _reload_with(app, base_config_dict)

    assert not await _index_exists(app)
    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")


# ---------------------------------------------------------------------------
# Index names as the database stores them
# ---------------------------------------------------------------------------


def _doc_types_with_awkward_names() -> dict:
    """A mixed-case field, which Postgres folds, and a doc_type whose index
    name runs past the 63-byte identifier limit, which it truncates."""
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"] += [
        {
            "value": "case",
            "label": "Case",
            "metadata_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"CaseRef": {"type": "string"}},
            },
            "unique_keys": ["CaseRef"],
        },
        {
            "value": "a_doc_type_with_a_name_long_enough_to_be_truncated",
            "label": "Long",
            "metadata_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"reference_number": {"type": "string"}},
            },
            "unique_keys": ["reference_number"],
        },
    ]
    return doc_types


async def test_reload_keeps_indexes_whose_stored_names_are_folded(app, client, base_config_dict):
    """The store lowercases and truncates index names; a declaration whose
    stored name differs from the one derived from it -- one that predates
    the write-time length check, say -- keeps its index across loads."""
    declared = copy.deepcopy(base_config_dict)
    declared["document_types"] = _doc_types_with_awkward_names()
    await _reload_with(app, declared)
    store = app.state.vault_registry[VAULT].graph_store
    long_type = "a_doc_type_with_a_name_long_enough_to_be_truncated"
    assert await store.tier3_unique_index_exists("case", "CaseRef")
    assert await store.tier3_unique_index_exists(long_type, "reference_number")

    await _reload_with(app, declared)

    store = app.state.vault_registry[VAULT].graph_store
    assert await store.tier3_unique_index_exists("case", "CaseRef")
    assert await store.tier3_unique_index_exists(long_type, "reference_number")
    assert await store.tier3_unique_index_exists("ticket", "ticket_id")


async def test_config_write_refuses_an_index_name_the_store_cannot_hold(app, client):
    resp = await _put_doc_types(client, _doc_types_with_awkward_names())
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["code"] == "vault_config_validation_error"
    assert any("longer than 63 bytes" in e for e in body["detail"]["errors"]), body


async def test_config_write_refuses_entries_folding_to_one_index(app, client):
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append(
        {
            "value": "case",
            "label": "Case",
            "metadata_schema": {
                "type": "object",
                "properties": {"CaseRef": {"type": "string"}, "caseref": {"type": "string"}},
            },
            "unique_keys": ["CaseRef", "caseref"],
        }
    )
    resp = await _put_doc_types(client, doc_types)
    assert resp.status_code == 400, resp.text
    assert any("shares its index name" in e for e in resp.json()["detail"]["errors"])


async def test_config_write_accepts_a_mixed_case_field(app, client):
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append(_doc_types_with_awkward_names()["doc_types"][-2])
    resp = await _put_doc_types(client, doc_types)
    assert resp.status_code == 200, resp.text
    store = app.state.vault_registry[VAULT].graph_store
    assert await store.tier3_unique_index_exists("case", "CaseRef")


# ---------------------------------------------------------------------------
# Activation reported is activation observed
# ---------------------------------------------------------------------------


async def test_partial_activation_failure_leaves_no_index(app, client, monkeypatch):
    """When a later pair of a multi-pair declaration fails to build, the
    earlier pair's freshly built index does not outlive the refused write."""
    from psycopg import errors as pg_errors

    from sage.storage.postgres import graph_store

    real_build = graph_store.build_tier3_unique_index_on

    built = []

    async def fail_on_case(conn, schema, doc_type, field):
        if doc_type == "case":
            assert field == "CaseRef"
            assert built == [(VAULT, "ticket", "ticket_id")]
            raise pg_errors.LockNotAvailable("lock timeout")
        await real_build(conn, schema, doc_type, field)
        built.append((schema, doc_type, field))

    monkeypatch.setattr(graph_store, "build_tier3_unique_index_on", fail_on_case)
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append(_doc_types_with_awkward_names()["doc_types"][-2])
    with pytest.raises(pg_errors.LockNotAvailable):
        await _put_doc_types(client, doc_types)
    assert not await _index_exists(app)


async def test_reported_activations_are_observed(app, client, base_config_dict, monkeypatch):
    """A declaration whose build failed at the reload is not reported active."""
    from psycopg import errors as pg_errors

    from sage.storage.postgres import graph_store

    declared = copy.deepcopy(base_config_dict)
    declared["document_types"] = _doc_types(unique=True)

    attempts = []

    async def fail(conn, schema, doc_type, field):
        attempts.append((schema, doc_type, field))
        raise pg_errors.LockNotAvailable("lock timeout")

    monkeypatch.setattr(graph_store, "build_tier3_unique_index_on", fail)
    await _reload_with(app, declared)
    assert attempts == [(VAULT, "ticket", "ticket_id")]

    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append({"value": "report", "label": "Report"})
    # Both the update and its install try the missing index and fail.
    resp = await _put_doc_types(client, doc_types)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tier3_uniqueness_activations"] == []
    assert resp.json()["tier3_uniqueness_collisions"] == []
    assert not await _index_exists(app)
    assert attempts == [(VAULT, "ticket", "ticket_id")] * 3


def _new_vault_config(vault_id: str) -> tuple[dict, Path]:
    config = VaultRegistryService.get_default_config(vault_id, vault_id, "testuser")
    root = bound_vault_root()
    config["vault"]["storage_root"] = str(root / vault_id / "sources")
    config["vault"]["brain_root"] = str(root / vault_id / "brain")
    config["document_types"]["doc_types"].append(
        {
            "value": "ticket",
            "label": "Ticket",
            "metadata_schema": TICKET_SCHEMA,
            "unique_keys": ["ticket_id"],
        }
    )
    return config, root / vault_id


async def test_create_vault_refused_when_a_build_cannot_complete(app, client, monkeypatch):
    from psycopg import errors as pg_errors

    from sage.storage.postgres import graph_store

    attempts = []

    async def fail(conn, schema, doc_type, field):
        attempts.append((schema, doc_type, field))
        raise pg_errors.LockNotAvailable("lock timeout")

    monkeypatch.setattr(graph_store, "build_tier3_unique_index_on", fail)
    config, _ = _new_vault_config("stuck_vault")
    with pytest.raises(pg_errors.LockNotAvailable):
        await client.post("/sage_vaults", json={"config": config})
    assert "stuck_vault" not in app.state.vault_registry
    assert attempts == [("stuck_vault", "ticket", "ticket_id")]


async def test_reload_overlapping_a_key_adding_update_stores_no_duplicate_under_the_key(
    app, client, tmp_vault_dir, monkeypatch
):
    registry = app.state.vault_registry_service
    a = await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, registry, "build_config_replacement") as (paused, _),
    ):
        update = tasks.create_task(_put_doc_types(client, _doc_types(unique=True)))
        await paused.wait()
        old = app.state.vault_registry[VAULT]
        await registry.reload_vault(VAULT)
        assert app.state.vault_registry[VAULT] is not old
        b = await _ingest_ok(client, tmp_vault_dir, "b.md", "T-0001")
    response = update.result()
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "tier3_unique_activation_blocked"
    (collision,) = response.json()["detail"]["collisions"]
    assert collision["value"] == "T-0001"
    assert collision["document_ids"] == sorted([a, b])
    current = (await client.get(f"/sage_vaults/{VAULT}/config")).json()
    assert current["config_version"] == "1"
    assert _declared_unique_keys(current) is None
    assert not await _index_exists(app)
    await _ingest_ok(client, tmp_vault_dir, "c.md", "T-0002")


async def _assert_duplicate_refused(app, client, tmp_vault_dir):
    assert _declared_unique_keys((await client.get(f"/sage_vaults/{VAULT}/config")).json()) is None
    await _ingest_ok(client, tmp_vault_dir, "a.md", "T-0001")
    duplicate = await _ingest(client, tmp_vault_dir, "b.md", "T-0001")
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "tier3_unique_constraint_violation"
    assert await _index_exists(app)


async def test_duplicate_is_refused_between_the_commit_and_the_install(
    app, client, tmp_vault_dir, monkeypatch
):
    registry = app.state.vault_registry_service
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, registry, "build_config_replacement") as (built, resume),
        paused_config_call(monkeypatch, registry, "install_config_replacement", before=True) as (
            committed,
            _,
        ),
    ):
        update = tasks.create_task(_put_doc_types(client, _doc_types(unique=True)))
        await built.wait()
        old = app.state.vault_registry[VAULT]
        await registry.reload_vault(VAULT)
        assert app.state.vault_registry[VAULT] is not old
        resume.set()
        await committed.wait()
        assert (await registry._provisioner().read_vault_config(VAULT))[1] == 2
        await _assert_duplicate_refused(app, client, tmp_vault_dir)
    assert update.result().status_code == 200
    assert update.result().json()["tier3_uniqueness_activations"] == [
        {"doc_type": "ticket", "field": "ticket_id"}
    ]


async def test_reload_that_read_an_older_generation_leaves_the_newer_index(
    app, client, tmp_vault_dir, monkeypatch
):
    registry = app.state.vault_registry_service
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, PostgresVaultStorageProvisioner, "read_vault_config") as (
            snapshot,
            resume,
        ),
        paused_config_call(monkeypatch, registry, "install_config_replacement", before=True) as (
            committed,
            _,
        ),
    ):
        old = app.state.vault_registry[VAULT]
        reload_task = tasks.create_task(registry.reload_vault(VAULT))
        await snapshot.wait()
        update = tasks.create_task(_put_doc_types(client, _doc_types(unique=True)))
        await committed.wait()
        resume.set()
        await reload_task
        assert app.state.vault_registry[VAULT] is not old
        await _assert_duplicate_refused(app, client, tmp_vault_dir)
    assert update.result().status_code == 200


async def test_withdrawn_key_index_is_dropped_with_the_commit(
    app, client, tmp_vault_dir, monkeypatch
):
    registry = app.state.vault_registry_service
    assert (await _put_doc_types(client, _doc_types(unique=True))).status_code == 200
    assert await _index_exists(app)
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, registry, "install_config_replacement", before=True) as (
            committed,
            _,
        ),
    ):
        update = tasks.create_task(_put_doc_types(client, _doc_types(unique=False)))
        await committed.wait()
        stored, generation = await registry._provisioner().read_vault_config(VAULT)
        assert generation == 3 and not _declared_unique_keys(stored)
        assert app.state.vault_registry[VAULT].config_generation == 2
        assert not await _index_exists(app)
    assert update.result().status_code == 200
    for name in ("a.md", "b.md"):
        await _ingest_ok(client, tmp_vault_dir, name, "T-0001")


@pytest.mark.parametrize("stored_unique", [True, False])
async def test_load_without_a_generation_changes_no_index_of_a_stored_vault(
    app, client, base_config_dict, stored_unique
):
    from sage.mcp_init import close_vault_services, initialize_services

    assert (await _put_doc_types(client, _doc_types(unique=stored_unique))).status_code == 200
    assert await _index_exists(app) is stored_unique
    config = VaultConfig.model_validate(
        {**base_config_dict, "document_types": _doc_types(unique=not stored_unique)}
    )
    loaded = await initialize_services(config)
    try:
        keys = _declared_unique_keys(loaded.config.model_dump())
        assert keys == (None if stored_unique else ["ticket_id"])
    finally:
        await close_vault_services(loaded)
    assert await _index_exists(app) is stored_unique


@pytest.mark.parametrize(
    ("retained", "write_duplicates"), [(False, False), (False, True), (True, True)]
)
async def test_update_response_is_the_account_at_its_commit(
    app, client, tmp_vault_dir, monkeypatch, retained, write_duplicates
):
    registry = app.state.vault_registry_service
    provisioner = registry._provisioner()
    doc_types = _doc_types(unique=True)
    if retained:
        declaration = await _put_doc_types(client, doc_types)
        assert declaration.status_code == 200, declaration.text
        assert declaration.json()["config_version"] == "2"
        assert await _index_exists(app)
        doc_types["doc_types"].append({"value": "report", "label": "Report"})
    committed_generation = 3 if retained else 2
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, registry, "install_config_replacement", before=True) as (
            committed,
            _,
        ),
    ):
        update = tasks.create_task(_put_doc_types(client, doc_types))
        await committed.wait()
        added, generation = await provisioner.read_vault_config(VAULT)
        assert generation == committed_generation and _declared_unique_keys(added) == ["ticket_id"]
        assert await _index_exists(app)

        without_key = _doc_types(unique=False)
        if retained:
            without_key["doc_types"].append({"value": "report", "label": "Report"})
        assert app.state.vault_registry[VAULT].config_generation == generation - 1
        withdrawal = await _put_doc_types(client, without_key)
        assert withdrawal.status_code == 200, withdrawal.text
        assert withdrawal.json()["config_version"] == str(committed_generation + 1)
        withdrawn = await provisioner.read_vault_config(VAULT)
        assert withdrawn[1] == committed_generation + 1 and not _declared_unique_keys(withdrawn[0])
        assert not await _index_exists(app)
        if write_duplicates:
            for name in ("a.md", "b.md"):
                await _ingest_ok(client, tmp_vault_dir, name, "T-0001")
        store = app.state.vault_registry[VAULT].graph_store
        holders = await store.find_chain_heads_with_tier3_value("ticket", "ticket_id")
        if write_duplicates:
            ((value, ids),) = holders
            assert value == "T-0001" and len(set(ids)) == 2
        else:
            assert holders == []

    assert update.result().status_code == 200, update.result().text
    result = update.result().json()
    assert result["config_version"] == str(committed_generation)
    assert result["tier3_uniqueness_collisions"] == []
    assert result["tier3_uniqueness_activations"] == [{"doc_type": "ticket", "field": "ticket_id"}]
    assert await provisioner.read_vault_config(VAULT) == withdrawn
    served = (await client.get(f"/sage_vaults/{VAULT}/config")).json()
    assert served["config_version"] == str(committed_generation + 1)
    assert not _declared_unique_keys(served)
    assert not await _index_exists(app)


async def test_superseded_install_preserves_the_committed_collision(
    inactive_vault, app, client, monkeypatch
):
    registry = app.state.vault_registry_service
    provisioner = registry._provisioner()
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append({"value": "report", "label": "Report"})
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, registry, "install_config_replacement", before=True) as (
            committed,
            _,
        ),
    ):
        update = tasks.create_task(_put_doc_types(client, doc_types))
        await committed.wait()
        stored, generation = await provisioner.read_vault_config(VAULT)
        assert generation == 3 and _declared_unique_keys(stored) == ["ticket_id"]
        assert stored["document_types"]["doc_types"][-1]["value"] == "report"
        assert not await _index_exists(app)

        without_key = _doc_types(unique=False)
        without_key["doc_types"].append({"value": "report", "label": "Report"})
        assert app.state.vault_registry[VAULT].config_generation == generation - 1
        withdrawal = await _put_doc_types(client, without_key)
        assert withdrawal.status_code == 200, withdrawal.text
        assert withdrawal.json()["config_version"] == "4"
        served = (await client.get(f"/sage_vaults/{VAULT}/config")).json()
        assert served["config_version"] == "4" and not _declared_unique_keys(served)

    assert update.result().status_code == 200, update.result().text
    result = update.result().json()
    assert result["config_version"] == "3"
    assert result["tier3_uniqueness_activations"] == []
    assert result["tier3_uniqueness_collisions"] == [
        {
            "doc_type": "ticket",
            "field": "ticket_id",
            "value": "T-0001",
            "document_ids": sorted([inactive_vault["a"], inactive_vault["b"]]),
        }
    ]
    assert (await client.get(f"/sage_vaults/{VAULT}/config")).json() == served
    assert not await _index_exists(app)


async def test_update_stored_during_a_migration_reports_its_commit(app, client, monkeypatch):
    from datetime import UTC, datetime

    from sage.api.errors import VaultMigrationInFlightError

    async def refuse(vault_id, replacement, generation):
        raise VaultMigrationInFlightError(vault_id, datetime.now(UTC))

    monkeypatch.setattr(app.state.vault_registry_service, "install_config_replacement", refuse)
    response = await _put_doc_types(client, _doc_types(unique=True))
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["config_version"] == "2"
    assert "stored; call reload_vault when migrate_vault completes" in result["warnings"]
    assert result["tier3_uniqueness_activations"] == [{"doc_type": "ticket", "field": "ticket_id"}]
    assert result["tier3_uniqueness_collisions"] == []
    assert await _index_exists(app)


async def test_unrelated_update_builds_a_clean_earlier_declaration(
    inactive_vault, app, client, monkeypatch
):
    item = {"document_id": inactive_vault["a"], "tier3_metadata": {"unset": ["ticket_id"]}}
    response = await client.post(f"/sage_vaults/{VAULT}/metadata", json={"items": [item]})
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["status"] == "success", response.text
    assert not await _index_exists(app)
    doc_types = _doc_types(unique=True)
    doc_types["doc_types"].append({"value": "report", "label": "Report"})
    registry = app.state.vault_registry_service
    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as tasks,
        paused_config_call(monkeypatch, registry, "install_config_replacement", before=True) as (
            committed,
            _,
        ),
    ):
        update = tasks.create_task(_put_doc_types(client, doc_types))
        await committed.wait()
        assert app.state.vault_registry[VAULT].config_generation == 2
        assert await _index_exists(app)
    assert update.result().status_code == 200, update.result().text
    result = update.result().json()
    assert result["config_version"] == "3"
    assert result["tier3_uniqueness_activations"] == [{"doc_type": "ticket", "field": "ticket_id"}]
    assert result["tier3_uniqueness_collisions"] == []
