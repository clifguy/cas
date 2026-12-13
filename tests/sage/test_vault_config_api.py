"""API integration tests for vault configuration endpoints.

Tests the GET/PUT config and POST create-vault endpoints added to
the vaults router. Uses the same app/client fixture pattern as
test_api_integration.py.
"""

import asyncio
import copy

import pytest
from httpx import ASGITransport, AsyncClient

from sage.app import _initialize_services, create_app
from sage.config import VaultConfig
from sage.services.vault_registry import VaultRegistryService
from sage.vault_management import bound_vault_root
from tests.helpers.pipeline_wait import drain_vaults


@pytest.fixture
async def app(minimal_vault_config_dict, tmp_vault_dir):
    """Create a FastAPI app with test config."""
    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    await _initialize_services(app, config)
    yield app
    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


@pytest.fixture
async def client(app):
    """Async HTTP client for the SAGE API."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------------------
# GET /sage_vaults/{vault_id}/config
# ---------------------------------------------------------------------------


async def test_get_config_200(client):
    """GET returns full config with all required sections."""
    resp = await client.get("/sage_vaults/test_vault/config")
    assert resp.status_code == 200
    body = resp.json()
    for section in (
        "vault",
        "document_types",
        "lifecycle",
        "metadata_extraction",
        "edge_inference",
    ):
        assert section in body, f"Missing section: {section}"
    assert body["vault"]["id"] == "test_vault"


async def test_get_config_404_unknown_vault(client):
    """GET with unknown vault_id returns 404."""
    resp = await client.get("/sage_vaults/nonexistent/config")
    assert resp.status_code == 404
    assert resp.json()["code"] == "vault_not_found"


# ---------------------------------------------------------------------------
# PUT /sage_vaults/{vault_id}/config
# ---------------------------------------------------------------------------


async def test_update_config_identity_200(client, tmp_vault_dir):
    """Update vault name via identity section."""
    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Renamed Vault",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "updated"
    assert body["vault_id"] == "test_vault"

    # Verify config was updated in registry
    get_resp = await client.get("/sage_vaults/test_vault/config")
    assert get_resp.json()["vault"]["name"] == "Renamed Vault"


async def test_update_config_doc_types_200(client):
    """Add a new doc_type to the existing list."""
    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "document_types": {
                "doc_types": [
                    {"value": "note", "label": "Note"},
                    {"value": "memo", "label": "Memo"},
                    {"value": "report", "label": "Report"},
                ],
            }
        },
    )
    assert resp.status_code == 200

    get_resp = await client.get("/sage_vaults/test_vault/config")
    dt_values = [dt["value"] for dt in get_resp.json()["document_types"]["doc_types"]]
    assert "report" in dt_values


async def test_update_config_400_invalid(client):
    """Malformed config section returns 400 with validation errors."""
    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={"lifecycle": {"states": "not_a_list"}},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "vault_config_validation_error"
    assert len(resp.json()["detail"]["errors"]) > 0


async def test_update_config_400_id_change_rejected(client):
    """Changing vault.id returns 400."""
    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "different_id",
                "name": "Test",
                "owner": "testuser",
                "storage_root": "/tmp/x",
                "brain_root": "/tmp/x",
                "visibility": "personal",
            }
        },
    )
    assert resp.status_code == 400
    assert (
        "vault.id" in resp.json()["detail"]["errors"][0].lower()
        or "vault_config_validation_error" == resp.json()["code"]
    )


async def _ingest_note_doc(client, tmp_vault_dir):
    """Helper: ingest a document with doc_type 'note'."""
    sources = tmp_vault_dir / "sources"
    test_dir = sources / "test"
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "sample.md").write_text("# Test\n\nContent.")
    ingest_resp = await client.post(
        "/sage_vaults/test_vault/documents",
        json={
            "source": "test/sample.md",
            "source_type": "markdown",
            "metadata": {"doc_type": "note"},
        },
    )
    assert ingest_resp.status_code == 201


# TEST-SAGE-VM-REST-001
async def test_update_config_destructive_without_force_returns_409(client, tmp_vault_dir):
    """Removing an in-use doc_type without force returns 409 + error."""
    await _ingest_note_doc(client, tmp_vault_dir)

    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "document_types": {
                "doc_types": [
                    {"value": "memo", "label": "Memo"},
                ],
            }
        },
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "destructive_config_change"
    warnings = body.get("detail", {}).get("warnings", [])
    assert any("note" in w for w in warnings)

    # Config unchanged on disk / registry
    get_resp = await client.get("/sage_vaults/test_vault/config")
    dt_values = [dt["value"] for dt in get_resp.json()["document_types"]["doc_types"]]
    assert "note" in dt_values


# TEST-SAGE-VM-REST-002
async def test_update_config_destructive_with_force_returns_200(client, tmp_vault_dir):
    """force=true allows the destructive update; warnings returned."""
    await _ingest_note_doc(client, tmp_vault_dir)

    resp = await client.put(
        "/sage_vaults/test_vault/config?force=true",
        json={
            "document_types": {
                "doc_types": [
                    {"value": "memo", "label": "Memo"},
                ],
            }
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "updated"
    assert any("note" in w for w in body["warnings"])

    get_resp = await client.get("/sage_vaults/test_vault/config")
    dt_values = [dt["value"] for dt in get_resp.json()["document_types"]["doc_types"]]
    assert "note" not in dt_values
    assert "memo" in dt_values


# TEST-SAGE-VM-REST-003
async def test_update_config_non_destructive_ignores_force(client, tmp_vault_dir):
    """A benign update returns 200 with empty warnings whether or not force is set."""
    # Without force
    resp1 = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Renamed Once",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )
    assert resp1.status_code == 200
    assert resp1.json()["warnings"] == []

    # With force=true
    resp2 = await client.put(
        "/sage_vaults/test_vault/config?force=true",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Renamed Twice",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["warnings"] == []


async def test_update_config_preserves_other_sections(client):
    """Updating one section does not alter other sections."""
    # Get original config
    original = (await client.get("/sage_vaults/test_vault/config")).json()

    # Update only document_types
    await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "document_types": {
                "doc_types": [
                    {"value": "note", "label": "Note"},
                    {"value": "memo", "label": "Memo"},
                    {"value": "extra", "label": "Extra"},
                ],
            }
        },
    )

    updated = (await client.get("/sage_vaults/test_vault/config")).json()
    # Lifecycle should be unchanged
    assert updated["lifecycle"] == original["lifecycle"]
    # edge_inference should be unchanged
    assert updated["edge_inference"] == original["edge_inference"]


async def test_update_config_failed_reload_keeps_old_services_in_registry(
    app, client, tmp_vault_dir, monkeypatch
):
    """FastAPI atomicity: a failed PUT-config reload leaves
    ``app.state.vault_registry[vault_id]`` pointing at the still-functional
    old services.

    The PUT-config path writes the new YAML to disk, then calls
    ``VaultRegistryService.reload`` → ``reload_vault_in_registry`` →
    ``initialize_services``. With build-new-first ordering inside
    ``reload_vault_in_registry``, a failure in ``initialize_services``
    propagates with the registry untouched. The old graph store stays open;
    subsequent reads work; the caller can retry the PUT after fixing the
    underlying cause.

    Trap (anti-coincidental, parallel to N1 in tests/sage/test_mcp_server.py
    for the MCP path): a literal try/restore wrap around the OLD close-old-
    first ordering would re-install the (closed) old reference, passing the
    identity check but failing the still-functional check. Both must hold.
    """
    import sage.mcp_init as _mcp_init
    from sage.api.errors import SAGEError

    # Capture the live services bundle BEFORE the failed PUT
    old = app.state.vault_registry["test_vault"]

    async def failing_initialize_services(*args, **kwargs):
        raise SAGEError(
            code="schema_migration_required",
            message="simulated reload failure for T-0183 FastAPI atomicity test",
            status_code=409,
        )

    monkeypatch.setattr(_mcp_init, "initialize_services", failing_initialize_services)

    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Reload-Failure Sentinel",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )

    # (a) Error response, not 200
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "schema_migration_required"

    # (b) Registry slot still points at the SAME object (identity check)
    assert app.state.vault_registry["test_vault"] is old

    # (c) Old services are still FUNCTIONAL — the graph store was not closed.
    # Behavioural assertion per TEST-SAGE-BH-137: the CAS-ADR-036 close
    # barrier makes every post-close dispatch raise (see
    # tests/sage/test_mcp_server.py::test_reload_vault_closes_old_graph_store,
    # which asserts the raise for the success path's old store), so a
    # successful list_all_documents() is the contrapositive of close()
    # having run. A literal try/restore around a close-old-first ordering
    # would re-install the closed reference — passing the identity check —
    # and fail here.
    live_docs = await old.graph_store.list_all_documents()
    assert isinstance(live_docs, list)


# ---------------------------------------------------------------------------
# Outer-sequence atomicity: yaml-write + reload rolls back on reload failure
# so the full ``update_config`` call is transactional w.r.t. both the on-disk
# yaml and the in-memory registry slot.
# ---------------------------------------------------------------------------


@pytest.fixture
async def isolated_vault_client(monkeypatch, tmp_path, minimal_vault_config_dict, tmp_vault_dir):
    """Isolated FastAPI client whose vault_config.yaml lives under tmp_path.

    Redirects the module-level ``_VAULTS_ROOT`` in ``sage.vault_management``
    to a temp dir so atomicity assertions inspect the test's own yaml file
    rather than the user's real ``~/sage_vaults/test_vault/vault_config.yaml``.
    Yields ``(client, app, isolated_root)``.
    """
    # Each test replaces remote storage. Scope the matching pending requests
    # to that same lifetime, while REST and MCP still share one registry.
    from sage.mcp_server import _vault_registry_service
    from sage.vault_management import DeclarationWrites

    monkeypatch.setattr(_vault_registry_service, "declarations", DeclarationWrites())
    isolated_root = tmp_path / "sage_vaults"
    monkeypatch.setattr("sage.vault_management._VAULTS_ROOT", isolated_root)

    config = VaultConfig.model_validate(minimal_vault_config_dict)
    app = create_app(config=config)
    await _initialize_services(app, config)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, app, isolated_root

    try:
        await drain_vaults(app.state.vault_registry)
    finally:
        for services in app.state.vault_registry.values():
            services.close_timing()
            await services.close_storage()


async def _seed_initial_yaml(client, tmp_vault_dir, name: str = "Initial Name") -> None:
    """PUT a benign config update so ``vault_config.yaml`` exists on disk
    with a known shape before the atomicity test fires its failure-inducing PUT.
    """
    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": name,
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )
    assert resp.status_code == 200, resp.text


async def test_update_config_rolls_back_yaml_on_reload_failure(
    isolated_vault_client, tmp_vault_dir, monkeypatch
):
    """A1: when ``_registry_service.reload`` raises, the on-disk
    ``vault_config.yaml`` is restored to its pre-PUT state.

    Trap (anti-coincidental): a yaml-write-then-reload implementation
    persists the new bytes regardless of whether reload succeeds. The
    post-call dict-equality assertion is the trap — it must fail against
    a write-first implementation and pass only when the reload call is
    wrapped in a rollback handler that restores the pre-call bytes.
    """
    import yaml as _yaml

    import sage.mcp_init as _mcp_init
    from sage.api.errors import SAGEError

    client, app, isolated_root = isolated_vault_client

    await _seed_initial_yaml(client, tmp_vault_dir, name="Initial Name")

    config_path = isolated_root / "test_vault" / "vault_config.yaml"
    pre_call_dict = _yaml.safe_load(config_path.read_text())
    assert pre_call_dict["vault"]["name"] == "Initial Name"

    async def failing_initialize_services(*args, **kwargs):
        raise SAGEError(
            code="schema_migration_required",
            message="simulated reload failure for outer-sequence atomicity test",
            status_code=409,
        )

    monkeypatch.setattr(_mcp_init, "initialize_services", failing_initialize_services)

    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Should Not Persist",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "schema_migration_required"

    post_call_dict = _yaml.safe_load(config_path.read_text())
    assert post_call_dict == pre_call_dict, (
        "yaml-rollback failed: on-disk yaml does not match the pre-PUT state. "
        f"Expected name={pre_call_dict['vault']['name']!r}, "
        f"got name={post_call_dict['vault']['name']!r}."
    )


async def test_update_config_rolls_back_yaml_when_inner_initialize_raises_late(
    isolated_vault_client, tmp_vault_dir, monkeypatch
):
    """A2: yaml rollback fires even when the inner allocator (i.e.
    ``VaultConfigService``'s construction, which runs late inside
    ``initialize_services``) raises.

    Distinguishes "rollback wired only to outer reload surface" from
    "rollback wired to anything that can raise post-yaml-write."

    Trap (anti-coincidental): a rollback that catches only the surface
    ``reload`` call (and not the underlying allocator) would let the
    late-stage failure leak through with the new yaml on disk.
    """
    import yaml as _yaml

    from sage.api.errors import SAGEError

    client, app, isolated_root = isolated_vault_client

    await _seed_initial_yaml(client, tmp_vault_dir, name="Pre Late Failure")

    config_path = isolated_root / "test_vault" / "vault_config.yaml"
    pre_call_dict = _yaml.safe_load(config_path.read_text())
    assert pre_call_dict["vault"]["name"] == "Pre Late Failure"

    def raising_late_constructor(*args, **kwargs):
        raise SAGEError(
            code="schema_migration_required",
            message="simulated late-stage failure inside initialize_services",
            status_code=409,
        )

    monkeypatch.setattr("sage.mcp_init.VaultConfigService", raising_late_constructor)

    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Late Failure Should Not Persist",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "schema_migration_required"

    post_call_dict = _yaml.safe_load(config_path.read_text())
    assert post_call_dict == pre_call_dict, (
        "yaml-rollback did not fire on late-stage allocator failure. "
        f"Expected name={pre_call_dict['vault']['name']!r}, "
        f"got name={post_call_dict['vault']['name']!r}."
    )


async def test_update_config_happy_path_writes_new_yaml_and_swaps_registry(
    isolated_vault_client, tmp_vault_dir
):
    """A3: when the reload succeeds, the new yaml IS persisted and the
    registry slot is a fresh services instance.

    Paired with A1/A2 to prove the rollback path fires on failure and only
    on failure. Without this guard a buggy "always rollback" implementation
    would pass A1/A2 but break the happy path.
    """
    import yaml as _yaml

    client, app, isolated_root = isolated_vault_client

    await _seed_initial_yaml(client, tmp_vault_dir, name="Before Success")

    config_path = isolated_root / "test_vault" / "vault_config.yaml"
    pre_call_services = app.state.vault_registry["test_vault"]

    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "After Success",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )
    assert resp.status_code == 200, resp.text

    post_call_dict = _yaml.safe_load(config_path.read_text())
    assert post_call_dict["vault"]["name"] == "After Success", (
        "happy-path yaml not persisted; a buggy always-rollback would surface here"
    )

    # Registry slot replaced with a freshly-initialized services bundle.
    assert app.state.vault_registry["test_vault"] is not pre_call_services


async def test_update_config_rollback_failure_does_not_mask_original_exception(
    isolated_vault_client, tmp_vault_dir, monkeypatch
):
    """A4: if the rollback write itself fails, the ORIGINAL reload
    exception is the one that propagates (mirrors the
    initialize_services "cleanup does not mask original exception"
    discipline).

    Trap (anti-coincidental): a naive ``raise rollback_exc from original``
    surfaces the rollback exception (OSError) instead of the original
    (SAGEError). The status-code/code assertion is the trap.
    """
    import sage.mcp_init as _mcp_init
    from sage.api.errors import SAGEError

    client, app, isolated_root = isolated_vault_client

    await _seed_initial_yaml(client, tmp_vault_dir, name="Pre Rollback Failure")

    # First, force the reload step to fail with the ORIGINAL code we want
    # surfaced.
    async def failing_initialize_services(*args, **kwargs):
        raise SAGEError(
            code="schema_migration_required",
            message="ORIGINAL: reload failed for outer-sequence atomicity test",
            status_code=409,
        )

    monkeypatch.setattr(_mcp_init, "initialize_services", failing_initialize_services)

    # Second, force the rollback's ``_atomic_write_bytes`` call to fail.
    # The rollback path writes the snapshotted old bytes via this helper;
    # making it raise simulates an I/O error during rollback (disk full,
    # permission revoked, etc.). The initial-write call uses
    # ``_write_config_yaml`` and is untouched by this monkeypatch.
    import sage.vault_management as vault_management

    rollback_calls = {"n": 0}

    def failing_atomic_write_bytes(path, data):
        rollback_calls["n"] += 1
        raise OSError("ROLLBACK FAILURE: simulated I/O error during yaml rollback")

    monkeypatch.setattr(vault_management, "_atomic_write_bytes", failing_atomic_write_bytes)

    resp = await client.put(
        "/sage_vaults/test_vault/config",
        json={
            "vault": {
                "id": "test_vault",
                "name": "Triggers Rollback Failure",
                "owner": "testuser",
                "storage_root": str(tmp_vault_dir / "sources"),
                "brain_root": str(tmp_vault_dir / "brain"),
                "visibility": "personal",
            }
        },
    )

    # The ORIGINAL SAGEError (reload failure) must be the one surfaced —
    # not the rollback's OSError. Status code 409 and the SAGEError code
    # field carry that signal.
    assert resp.status_code == 409, (
        f"expected original SAGEError to propagate as 409; got {resp.status_code}. "
        f"Response: {resp.text}"
    )
    assert resp.json()["code"] == "schema_migration_required", (
        "original SAGEError was masked by the rollback OSError; the "
        "rollback exception-handler must log and swallow, not re-raise"
    )

    # The rollback should have been attempted exactly once (so the
    # exception net actually hit it, not skipped past it).
    assert rollback_calls["n"] == 1, (
        f"expected exactly 1 _atomic_write_bytes rollback call; got {rollback_calls['n']}"
    )


# ---------------------------------------------------------------------------
# POST /sage_vaults (create)
# ---------------------------------------------------------------------------


async def test_create_vault_201(client, tmp_path):
    """Create a new vault with default config."""
    config = VaultRegistryService.get_default_config("new_vault", "New Vault", "testuser")
    # Roots under the (test-redirected) vault root, as create_vault requires.
    root = bound_vault_root()
    config["vault"]["storage_root"] = str(root / "new_vault" / "sources")
    config["vault"]["brain_root"] = str(root / "new_vault" / "brain")

    resp = await client.post("/sage_vaults", json={"config": config})
    assert resp.status_code == 201
    body = resp.json()
    assert body["id"] == "new_vault"
    assert body["name"] == "New Vault"

    # Verify it appears in the vault list
    list_resp = await client.get("/sage_vaults")
    vault_ids = [v["id"] for v in list_resp.json()["vaults"]]
    assert "new_vault" in vault_ids


async def test_create_vault_409_exists(client, tmp_path):
    """Duplicate vault_id returns 409."""
    config = VaultRegistryService.get_default_config("test_vault", "Dup", "testuser")
    config["vault"]["storage_root"] = str(bound_vault_root() / "dup" / "sources")
    config["vault"]["brain_root"] = str(bound_vault_root() / "dup" / "brain")

    resp = await client.post("/sage_vaults", json={"config": config})
    assert resp.status_code == 409
    assert resp.json()["code"] == "vault_already_exists"


async def test_write_surfaces_refuse_lifecycle_scope_naming_undeclared_doc_type(client, tmp_path):
    """A lifecycle `doc_types` entry naming no declared doc_type is refused on write.

    Both interactive write surfaces refuse it (CAS-ADR-047); the update
    leaves the vault serving its previous configuration. Each lifecycle is
    otherwise valid -- the paired unscoped update below succeeds -- so the
    stray doc_type is the only cause of the refusal.
    """
    current = (await client.get("/sage_vaults/test_vault/config")).json()["lifecycle"]
    stray = copy.deepcopy(current)
    stray["states"].append({"value": "blocked", "label": "Blocked", "doc_types": ["ghost"]})

    resp = await client.put("/sage_vaults/test_vault/config", json={"lifecycle": stray})
    assert resp.status_code == 400
    assert resp.json()["code"] == "vault_config_validation_error"
    assert "ghost" in " ".join(resp.json()["detail"]["errors"])
    served = (await client.get("/sage_vaults/test_vault/config")).json()["lifecycle"]
    assert "blocked" not in [s["value"] for s in served["states"]]

    config = VaultRegistryService.get_default_config("scoped_ghost", "Scoped", "testuser")
    config["vault"]["storage_root"] = str(tmp_path / "scoped_ghost" / "sources")
    config["vault"]["brain_root"] = str(tmp_path / "scoped_ghost" / "brain")
    config["lifecycle"]["states"].append(
        {"value": "blocked", "label": "Blocked", "doc_types": ["ghost"]}
    )
    resp = await client.post("/sage_vaults", json={"config": config})
    assert resp.status_code == 400
    assert resp.json()["code"] == "vault_config_validation_error"

    del stray["states"][-1]["doc_types"]
    resp = await client.put("/sage_vaults/test_vault/config", json={"lifecycle": stray})
    assert resp.status_code == 200, "control: the same lifecycle without the stray scope saves"


async def test_write_surfaces_refuse_an_adapter_default_its_adapter_cannot_use(
    client, tmp_path, monkeypatch
):
    """An ``adapter_defaults`` value the adapter refuses is refused on write.

    Both interactive write surfaces refuse it by path (CAS-ADR-047); the update
    leaves the vault serving its previous configuration and the create writes
    no declaration -- asserted on disk, since a create that wrote first and
    refused after would leave the registry just as empty. The paired valid
    value saves, so the refused value is the only cause of the refusal.
    """
    isolated_root = tmp_path / "sage_vaults"
    monkeypatch.setattr("sage.vault_management._VAULTS_ROOT", isolated_root)
    refused = {"pdf": {"max_pages": 0}}
    resp = await client.put("/sage_vaults/test_vault/config", json={"adapter_defaults": refused})
    assert resp.status_code == 400
    assert resp.json()["code"] == "vault_config_validation_error"
    assert "adapter_defaults.pdf.max_pages" in " ".join(resp.json()["detail"]["errors"])
    served = (await client.get("/sage_vaults/test_vault/config")).json()
    assert served.get("adapter_defaults", {}).get("pdf") is None

    config = VaultRegistryService.get_default_config("typed_default", "Typed", "testuser")
    config["vault"]["storage_root"] = str(tmp_path / "typed_default" / "sources")
    config["vault"]["brain_root"] = str(tmp_path / "typed_default" / "brain")
    config["adapter_defaults"] = refused
    resp = await client.post("/sage_vaults", json={"config": config})
    assert resp.status_code == 400
    assert resp.json()["code"] == "vault_config_validation_error"
    vault_ids = [v["id"] for v in (await client.get("/sage_vaults")).json()["vaults"]]
    assert "typed_default" not in vault_ids
    assert not (isolated_root / "typed_default").exists()

    resp = await client.put(
        "/sage_vaults/test_vault/config", json={"adapter_defaults": {"pdf": {"max_pages": 5}}}
    )
    assert resp.status_code == 200, "control: a value the adapter reads saves"


@pytest.mark.parametrize(
    ("initial", "scope", "stranded"),
    [(None, ["memo"], True), (None, ["note"], False), (["memo", "note"], ["memo"], True)],
    ids=["first-scope-strands", "first-scope-admits", "shortened-scope-strands"],
)
async def test_narrowing_a_state_scope_over_resident_documents_is_destructive(
    client, tmp_vault_dir, initial, scope, stranded
):
    """Scoping a state away from documents that hold it is a destructive change.

    A `note` rests in `filed`. Narrowing `filed` (and its entry transition)
    to `memo` would leave it in a state its doc_type cannot hold, so the
    update is refused without `force` and warned with it. Narrowing to
    `note` strands nothing and saves cleanly: the warning is the stranded
    document's doing, not any narrowing's. The `shortened-scope-strands` arm
    starts from `[memo, note]` rather than unscoped, so a check that caught
    only a state's first scope would pass the other two arms and fail this.
    """
    current = (await client.get("/sage_vaults/test_vault/config")).json()["lifecycle"]
    widened = copy.deepcopy(current)
    widened["states"].append({"value": "filed", "label": "Filed"})
    widened["transitions"].append({"from_state": "active", "action": "file", "to_state": "filed"})
    if initial is not None:
        widened["states"][-1]["doc_types"] = initial
        widened["transitions"][-1]["doc_types"] = initial
    assert (
        await client.put("/sage_vaults/test_vault/config", json={"lifecycle": widened})
    ).status_code == 200

    test_dir = tmp_vault_dir / "sources" / "test"
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "filed.md").write_text("# Filed\n\nContent.")
    ingested = await client.post(
        "/sage_vaults/test_vault/documents",
        json={
            "source": "test/filed.md",
            "source_type": "markdown",
            "metadata": {"doc_type": "note"},
        },
    )
    assert ingested.status_code == 201, ingested.text
    doc_id = ingested.json()["document"]["id"]
    moved = await client.post(
        "/sage_vaults/test_vault/lifecycles",
        json={"items": [{"document_id": doc_id, "action": "file"}]},
    )
    assert moved.json()["results"][0]["status"] == "success", moved.text

    narrowed = copy.deepcopy(widened)
    narrowed["states"][-1]["doc_types"] = scope
    narrowed["transitions"][-1]["doc_types"] = scope
    resp = await client.put("/sage_vaults/test_vault/config", json={"lifecycle": narrowed})

    if not stranded:
        assert resp.status_code == 200, resp.text
        assert resp.json()["warnings"] == []
        return
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "destructive_config_change"
    assert any("'filed'" in w and "1 document" in w for w in resp.json()["detail"]["warnings"])
    forced = await client.put(
        "/sage_vaults/test_vault/config?force=true", json={"lifecycle": narrowed}
    )
    assert forced.status_code == 200
    assert any("'filed'" in w for w in forced.json()["warnings"])


async def test_create_vault_400_invalid(client):
    """Invalid config dict returns 400."""
    resp = await client.post(
        "/sage_vaults",
        json={"config": {"vault": {"id": "bad"}}},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "vault_config_validation_error"


# ---------------------------------------------------------------------------
# Outer-sequence atomicity for create_vault: yaml-write + service allocation
# rolls back so a failed creation leaves no orphan yaml on disk and no half-
# registered vault in memory. Same shape of guarantee as update_config's
# rollback wrap, applied to the create path.
# ---------------------------------------------------------------------------


async def test_create_vault_rolls_back_yaml_on_initialize_failure(
    app, client, tmp_path, monkeypatch
):
    """D1: when ``_initialize_services`` raises after ``_write_config_yaml``
    has written the new vault's yaml, the on-disk yaml is unlinked and the
    vault is NOT registered.

    Trap (anti-coincidental): a write-first, then-allocate-then-register
    sequence leaves orphan yaml on disk when the allocator raises. The
    not-on-disk assertion is the trap.
    """
    from sage.api.errors import SAGEError

    # Isolate the vault-yaml path to tmp_path so the assertion does not
    # depend on the user's real ~/sage_vaults/ tree.
    isolated_root = tmp_path / "sage_vaults"
    monkeypatch.setattr("sage.vault_management._VAULTS_ROOT", isolated_root)

    new_vault_id = "atomicity_create_target"

    async def failing_initialize_services(*args, **kwargs):
        raise SAGEError(
            code="schema_migration_required",
            message="simulated allocator failure for create_vault atomicity",
            status_code=409,
        )

    monkeypatch.setattr(
        app.state.vault_registry_service,
        "_initialize_services",
        failing_initialize_services,
    )

    config = VaultRegistryService.get_default_config(
        new_vault_id, "Atomicity Create Target", "testuser"
    )
    config["vault"]["storage_root"] = str(isolated_root / new_vault_id / "sources")
    config["vault"]["brain_root"] = str(isolated_root / new_vault_id / "brain")

    resp = await client.post("/sage_vaults", json={"config": config})

    # (a) Error surfaces with the original allocator code.
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "schema_migration_required"

    # (b) No orphan yaml on disk at the would-be vault path.
    expected_yaml = isolated_root / new_vault_id / "vault_config.yaml"
    assert not expected_yaml.exists(), (
        f"create_vault left orphan yaml at {expected_yaml} after a failed "
        "allocator call; the outer-sequence rollback did not fire"
    )

    # (c) Vault not registered.
    assert new_vault_id not in app.state.vault_registry


# ---------------------------------------------------------------------------
# Default config validation
# ---------------------------------------------------------------------------


def test_default_config_validates():
    """The generated default config passes VaultConfig validation."""
    config_dict = VaultRegistryService.get_default_config(
        "test_default", "Test Default", "testuser"
    )
    config = VaultConfig.model_validate(config_dict)
    assert config.vault.id == "test_default"
    assert len(config.document_types.doc_types) == 2
    assert config.abstraction.enabled is False


# ---------------------------------------------------------------------------
# GET /sage_vaults/default-config
#
# The scaffold a new vault would get, served rather than restated by every
# caller that wants one. The web client posts what this returns; the
# expectations below compare against the live builder rather than a config
# transcribed into the test, so a scaffold change moves one copy, not three.
# ---------------------------------------------------------------------------


async def test_default_config_endpoint_serves_the_registry_scaffold(client):
    """The route returns exactly what the registry builder returns.

    Compared against the builder itself, not a literal: a literal here
    would be the third copy of the scaffold, which is the thing this
    endpoint exists to prevent.
    """
    resp = await client.get("/sage_vaults/default-config", params={"vault_id": "brand_new"})

    assert resp.status_code == 200, resp.text
    assert resp.json() == VaultRegistryService.get_default_config("brand_new")


async def test_default_config_endpoint_leaves_name_and_owner_to_the_caller(client):
    """Identity fields the server cannot know come back empty.

    The vault id shapes the storage roots, so the server derives those;
    the display name and owner are the caller's to supply.

    The root assertions pin that the supplied id reaches the derived paths.
    They do not pin the prefix ahead of it: that is the server's vault root,
    and a suffix match holds against a correct one and a stale one alike.
    Nothing here distinguishes the two, and this is not the test that would.
    """
    body = (
        await client.get("/sage_vaults/default-config", params={"vault_id": "brand_new"})
    ).json()

    assert body["vault"]["id"] == "brand_new"
    assert body["vault"]["name"] == ""
    assert body["vault"]["owner"] == ""
    assert body["vault"]["storage_root"].endswith("/brand_new/sources")
    assert body["vault"]["brain_root"].endswith("/brand_new/brain")


async def test_default_config_endpoint_does_not_require_the_vault_to_exist(app, client):
    """An unregistered vault id is served, not 404'd.

    The scaffold precedes creation by construction, so the route must not
    resolve its argument through the vault registry. Anchored on an id the
    registry demonstrably lacks, so a route wired to ``get_vault_id`` fails
    here rather than passing on an incidentally-registered id.
    """
    assert "brand_new" not in app.state.vault_registry

    resp = await client.get("/sage_vaults/default-config", params={"vault_id": "brand_new"})

    assert resp.status_code == 200, resp.text


async def test_default_config_endpoint_rejects_a_malformed_vault_id(client):
    """A vault id that violates the shape is rejected at request binding.

    Pins that ``VaultIdStr`` sits on the handler's own annotation. A
    ``Query(...)`` factory default would strip the validator and this
    would come back 200. Renaming the parameter away is excluded by the
    same assertion, not by the second one: the call then carries no
    ``vault_id`` at all, and an omitted argument answers 422
    ``invalid_parameter``, which ``status_code == 400`` already rejects.

    The second assertion excludes a different rival -- a defaulted
    parameter (``vault_id: VaultIdStr = ""``), whose default runs through
    the same ``AfterValidator`` and so answers an omitted argument with
    the very 400 ``invalid_vault_id`` this test reads as evidence of a
    rejected shape. Against that rival the two assertions disagree, which
    is the whole of what pins them apart.
    """
    resp = await client.get("/sage_vaults/default-config", params={"vault_id": "Not-A-Vault!"})

    assert resp.status_code == 400, resp.text
    assert resp.json()["code"] == "invalid_vault_id"

    omitted = await client.get("/sage_vaults/default-config")
    assert omitted.json().get("code") != "invalid_vault_id"


async def test_the_served_scaffold_creates_a_vault_verbatim(client):
    """The served document is directly postable to the create endpoint.

    The round trip the web client depends on: fetch, fill the two identity
    fields, post. Nothing else is substituted, so a scaffold the create
    endpoint would reject fails here rather than in the browser.
    """
    config = (
        await client.get("/sage_vaults/default-config", params={"vault_id": "round_trip"})
    ).json()
    config["vault"]["name"] = "Round Trip"
    config["vault"]["owner"] = "testuser"

    created = await client.post("/sage_vaults", json={"config": config})
    assert created.status_code == 201, created.text
    assert created.json()["name"] == "Round Trip"

    # The stored config round-trips through VaultConfig, which materializes
    # the optional transition fields the scaffold omits. Compare the keys the
    # scaffold actually carried, positionally, so a reordered or rewritten
    # table fails while an added default does not.
    stored = (await client.get("/sage_vaults/round_trip/config")).json()
    served_rows = config["lifecycle"]["transitions"]
    stored_rows = stored["lifecycle"]["transitions"]
    assert len(stored_rows) == len(served_rows)
    for served_row, stored_row in zip(served_rows, stored_rows, strict=True):
        assert {key: stored_row[key] for key in served_row} == served_row


async def test_edge_declaration_preview_and_discovery(client):
    from sage import mcp_server
    from tests.sage.test_vault_edge_types import declaration

    url = "/sage_vaults/test_vault"
    body = {"edge_type_registry": {"entries": [declaration()]}}
    preview = await client.put(url + "/config", json={**body, "dry_run": True})
    assert preview.status_code == 200, preview.text
    assert preview.json()["preview"]["changed_sections"] == ["edge_type_registry"]
    assert "bills_for" not in (await client.get(url + "/edge-types")).text
    applied = await client.put(url + "/config", json=body)
    assert applied.status_code == 200, applied.text
    response = await client.get(url + "/edge-types")
    assert response.status_code == 200
    assert dict(declaration(), writable=True, origin="auxiliary") in response.json()["entries"]
    assert await mcp_server.list_edge_types("test_vault") == response.json()


async def test_edge_write_during_removal(app, client, monkeypatch):
    from tests.sage.test_vault_edge_types import _id, _make_doc, declaration

    url = "/sage_vaults/test_vault"
    put = await client.put(
        url + "/config", json={"edge_type_registry": {"entries": [declaration()]}}
    )
    assert put.status_code == 200, put.text
    old = app.state.vault_registry["test_vault"]
    store = old.graph_store
    a, b = map(_id, "ab")
    for doc in (a, b):
        await store.insert_document(_make_doc(doc))
    original = store.list_staging_edges
    writes = []

    async def interleave():
        result = await client.post(
            url + "/edges", json={"items": [dict(source_id=a, target_id=b, edge_type="bills_for")]}
        )
        writes.append(result.json()["success_count"])
        return await original()

    monkeypatch.setattr(store, "list_staging_edges", interleave)
    remove = await client.put(
        url + "/config?force=true", json={"edge_type_registry": {"entries": []}}
    )
    assert writes == [0]
    assert remove.status_code == 200, remove.text
    assert "bills_for" not in (await client.get(url + "/edge-types")).text
    assert not await app.state.vault_registry["test_vault"].graph_store.get_edge_counts_by_type()

    from sage.models.schemas import BulkLinkRequest

    stale = await old.graph_ops_service.create_edges(
        BulkLinkRequest(items=[dict(source_id=a, target_id=b, edge_type="bills_for")])
    )
    assert stale.error_count == 1


async def test_removal_during_insert(app, client, monkeypatch):
    from tests.sage.test_vault_edge_types import _id, _make_doc, declaration

    url = "/sage_vaults/test_vault"
    put = await client.put(
        url + "/config", json={"edge_type_registry": {"entries": [declaration()]}}
    )
    assert put.status_code == 200, put.text
    store = app.state.vault_registry["test_vault"].graph_store
    a, b = map(_id, "ab")
    for doc in (a, b):
        await store.insert_document(_make_doc(doc))
    original = store._exec_insert_edge
    removals = []

    async def interleave(conn, edge):
        result = await client.put(url + "/config", json={"edge_type_registry": {"entries": []}})
        removals.append(result.json())
        await original(conn, edge)

    monkeypatch.setattr(store, "_exec_insert_edge", interleave)
    result = await client.post(
        url + "/edges", json={"items": [dict(source_id=a, target_id=b, edge_type="bills_for")]}
    )
    assert result.json()["success_count"] == 1
    assert removals[0]["code"] == "vault_config_validation_error"
    assert "in progress" in str(removals[0])
    assert "bills_for" in (await client.get(url + "/edge-types")).text


@pytest.mark.parametrize("inner", ["config", "reload"])
async def test_replacement_during_removal(app, client, monkeypatch, inner):
    from tests.sage.test_vault_edge_types import _id, _make_doc, declaration

    url = "/sage_vaults/test_vault"
    response = await client.put(
        url + "/config", json={"edge_type_registry": {"entries": [declaration()]}}
    )
    assert response.status_code == 200, response.text
    store = app.state.vault_registry["test_vault"].graph_store
    a, b = map(_id, "ab")
    for doc in (a, b):
        await store.insert_document(_make_doc(doc))
    original = store.list_staging_edges
    attempts = []

    async def interleave():
        staged = await original()
        if inner == "config":
            nested = await client.put(
                url + "/config", json={"edge_inference": {"tier_assignments": []}}
            )
        else:
            nested = await client.post(url + "/maintenance/reload")
        create = await client.post(
            url + "/edges", json={"items": [dict(source_id=a, target_id=b, edge_type="bills_for")]}
        )
        attempts.append(
            (nested.status_code, nested.json().get("code"), create.json()["success_count"])
        )
        return staged

    monkeypatch.setattr(store, "list_staging_edges", interleave)
    remove = await client.put(url + "/config", json={"edge_type_registry": {"entries": []}})
    assert attempts == [(400, "vault_config_validation_error", 0)]
    assert remove.status_code == 200, remove.text
    assert not await app.state.vault_registry["test_vault"].graph_store.get_edge_counts_by_type()
    assert "bills_for" not in (await client.get(url + "/edge-types")).text


@pytest.mark.parametrize(
    "initial,current", [("none", "transitive_source"), ("transitive_source", "none")]
)
async def test_policy_edit_retry(app, client, initial, current):
    from sage import mcp_server
    from tests.sage.test_vault_edge_types import _id, _make_doc, declaration

    url = "/sage_vaults/test_vault"
    a, b, c = map(_id, "abc")
    for policy in (initial, current):
        put = await client.put(
            url + "/config", json={"edge_type_registry": {"entries": [declaration(policy)]}}
        )
        assert put.status_code == 200, put.text
        if policy == initial:
            for doc in (a, b, c):
                await app.state.vault_registry["test_vault"].graph_store.insert_document(
                    _make_doc(doc)
                )
            item = dict(source_id=a, target_id=b, edge_type="bills_for")
            if initial == "transitive_source":
                item["source_valid_from_version"] = a
            original = (await client.post(url + "/edges", json={"items": [item]})).json()[
                "results"
            ][0]["edge"]
    for preview in (True, False):
        params = {"items": [item, dict(item, target_id=c)], "dry_run": preview}
        rest = (await client.post(url + "/edges", json=params)).json()
        mcp = await mcp_server.create_edges("test_vault", **params)
        for response in (rest, mcp):
            duplicate, new = response["results"]
            assert duplicate["status"] == "success" and not duplicate["created"]
            assert duplicate["edge"]["id"] == original["id"]
            assert duplicate["edge"]["resolution_policy"] == initial
            assert (
                new["status"] == "error" and new["error"]["error"] == "edge_anchor_policy_violation"
            )


async def test_confirm_while_replacing(app, client, monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4

    from sage import mcp_server
    from sage.models.schemas import StagingEdge
    from sage.services import vault_config
    from tests.sage.test_vault_edge_types import _id, _make_doc, declaration

    url = "/sage_vaults/test_vault"
    a, b = map(_id, "ab")
    store = app.state.vault_registry["test_vault"].graph_store
    for doc in (a, b):
        await store.insert_document(_make_doc(doc))
    staged = StagingEdge(
        id=str(uuid4()),
        edge_type="covers",
        source_id=a,
        target_id=b,
        inference_evidence="review",
        created_at=datetime.now(timezone.utc),
    )
    await store.insert_staging_edge(staged)
    route = url + f"/staging-edges/{staged.id}"
    original = vault_config._check_destructive_changes
    calls = []

    async def during(*args):
        for path, body in [(route, {"action": "confirm"}), (route + "/confirm", {})]:
            result = await client.post(path, json=body)
            assert result.status_code == 409, result.text
            calls.append(result.json()["code"])
        result = await mcp_server.update_staging_edge("test_vault", staged.id, "confirm")
        calls.append(result["error"])
        assert await store.get_staging_edge(staged.id)
        return await original(*args)

    monkeypatch.setattr(vault_config, "_check_destructive_changes", during)
    response = await client.put(
        url + "/config",
        json={
            "edge_type_registry": {"entries": [declaration("transitive_both", edge_type="covers")]}
        },
    )
    assert response.status_code == 200, response.text
    assert calls == ["edge_definition_busy"] * 3
    retry = await client.post(route, json={"action": "confirm"})
    assert retry.status_code == 200 and retry.json()["confirmed"]
    assert not await app.state.vault_registry["test_vault"].graph_store.get_staging_edge(staged.id)


async def test_removal_during_unrelated_replacement(app, client, monkeypatch):
    from sage.api.errors import VaultConfigValidationError
    from sage.models.schemas import UpdateVaultConfigRequest
    from sage.services import vault_config
    from tests.sage.test_vault_edge_types import declaration

    url = "/sage_vaults/test_vault"
    put = await client.put(
        url + "/config", json={"edge_type_registry": {"entries": [declaration()]}}
    )
    assert put.status_code == 200, put.text
    stale = app.state.vault_registry["test_vault"].vault_config_service
    original = vault_config._check_destructive_changes
    removals = []

    async def during(*args):
        monkeypatch.setattr(vault_config, "_check_destructive_changes", original)
        remove = await client.put(url + "/config", json={"edge_type_registry": {"entries": []}})
        removals.append(remove.json().get("code"))
        return await original(*args)

    monkeypatch.setattr(vault_config, "_check_destructive_changes", during)
    update = await client.put(url + "/config", json={"edge_inference": {"tier_assignments": []}})
    assert update.status_code == 200, update.text
    assert removals == ["vault_config_validation_error"]
    with pytest.raises(VaultConfigValidationError):
        await stale.update_config(
            "test_vault", UpdateVaultConfigRequest(edge_type_registry={"entries": []}), force=True
        )
    assert "bills_for" in (await client.get(url + "/edge-types")).text
    remove = await client.put(url + "/config", json={"edge_type_registry": {"entries": []}})
    assert remove.status_code == 200, remove.text


@pytest.mark.parametrize("reload", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_teardown_after_publication_keeps_new_config(
    isolated_vault_client, monkeypatch, cancel, caplog, reload
):
    import asyncio

    from sage.config import load_vault_config
    from sage.models.schemas import BulkLinkRequest
    from tests.sage.test_graph_ops import _id, _make_doc
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    url = "/sage_vaults/test_vault/config"
    path = root / "test_vault" / "vault_config.yaml"
    response = await client.put(url, json={"edge_type_registry": {"entries": [declaration()]}})
    assert response.status_code == 200
    assert load_vault_config(path).edge_type_registry.entries
    old = app.state.vault_registry["test_vault"]
    a, b = map(_id, "ab")
    for doc in (a, b):
        await old.graph_store.insert_document(_make_doc(doc))

    async def replace():
        change = {"edge_type_registry": {"entries": []}}
        if reload:
            import yaml

            old.from_declaration = True
            old.config_path = path
            path.write_text(yaml.safe_dump({**yaml.safe_load(path.read_text()), **change}))
            return await client.post("/sage_vaults/test_vault/maintenance/reload")
        return await client.put(url, json=change)

    async def fail_stop():
        if cancel:
            raise asyncio.CancelledError()
        raise RuntimeError("worker teardown failed")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(old.ingestion_service, "stop_worker", fail_stop)
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await replace()
            else:
                response = await replace()
                assert response.status_code == 200
                assert "worker teardown failed" in caplog.text
        new = app.state.vault_registry["test_vault"]
        assert new is not old
        assert new.config.edge_type_registry.entries == []
        assert load_vault_config(path).edge_type_registry.entries == []
        stale = await old.graph_ops_service.create_edges(
            BulkLinkRequest(items=[dict(source_id=a, target_id=b, edge_type="bills_for")])
        )
        assert stale.results[0].error["error"] == "invalid_parameter"
        assert "changing" in stale.results[0].error["message"]
        assert "bills_for" not in await new.graph_store.get_edge_counts_by_type()
    finally:
        await old.ingestion_service.stop_worker()
        old.close_timing()
        await old.close_storage()


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("cancel", [False, True])
async def test_document_store_rollback_before_publication(
    isolated_vault_client, monkeypatch, existing, cancel
):
    import asyncio

    import yaml

    from sage.storage.postgres.graph_store import PostgresGraphStore
    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_vault_edge_types import declaration

    client, app, _ = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "test_vault"
    old = app.state.vault_registry[name]
    if existing:
        fake.write_config_bytes(
            name,
            b"# preserve original bytes\n"
            + yaml.safe_dump(old.config.model_dump(mode="json")).encode(),
        )
    before = fake.read_config_bytes(name)
    observed = []

    async def fail_scan(self):
        observed.append(fake.read_config_bytes(name))
        if cancel:
            raise asyncio.CancelledError()
        raise RuntimeError("edge scan failed")

    with monkeypatch.context() as patch:
        patch.setattr(PostgresGraphStore, "referenced_edge_types", fail_scan)
        with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
            await client.put(
                "/sage_vaults/test_vault/config",
                json={"edge_type_registry": {"entries": [declaration()]}},
            )
    assert len(observed) == 1 and b"bills_for" in observed[0]
    assert fake.read_config_bytes(name) == before
    assert fake.list_vault_ids() == ([name] if existing else [])
    assert app.state.vault_registry[name] is old
    assert not old.graph_store.configuration_changing


@pytest.mark.parametrize("existing", [True, False])
async def test_document_store_creation_rollback(isolated_vault_client, monkeypatch, existing):
    import yaml

    from tests.helpers.vault_source_selection import select_vault_source_binding

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "create_target"
    config = VaultRegistryService.get_default_config(name, "Creation", "testuser")
    config["vault"]["storage_root"] = str(root / name / "sources")
    config["vault"]["brain_root"] = str(root / name / "brain")
    if existing:
        fake.write_config_bytes(name, b"# unregistered\n" + yaml.safe_dump(config).encode())
    before = fake.read_config_bytes(name)

    async def fail_build(*args, **kwargs):
        assert fake.read_config_bytes(name) not in (None, before)
        raise RuntimeError("new services refused")

    monkeypatch.setattr(app.state.vault_registry_service, "_initialize_services", fail_build)
    with pytest.raises(RuntimeError, match="new services refused"):
        await client.post("/sage_vaults", json={"config": config})
    assert name not in app.state.vault_registry
    assert fake.read_config_bytes(name) == before


@pytest.mark.parametrize("backend", ["filesystem", "document_store"])
async def test_recreate_cannot_lose_declaration_for_stored_edge(
    isolated_vault_client, monkeypatch, backend
):
    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_graph_ops import _id, _make_doc
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, backend)
    name = "test_vault"
    url = f"/sage_vaults/{name}"

    def snapshot():
        if fake is not None:
            return fake.read_config_bytes(name)
        return (root / name / "vault_config.yaml").read_bytes()

    change = {"edge_type_registry": {"entries": [declaration()]}}
    assert (await client.put(url + "/config", json=change)).status_code == 200
    old = app.state.vault_registry[name]
    a, b = map(_id, "ab")
    for doc in (a, b):
        await old.graph_store.insert_document(_make_doc(doc))
    response = await client.post(
        url + "/edges", json={"items": [dict(source_id=a, target_id=b, edge_type="bills_for")]}
    )
    assert response.json()["success_count"] == 1
    before = snapshot()
    assert b"bills_for" in before
    config = old.config.model_dump(mode="json")
    del config["edge_type_registry"]
    config["vault"].update(
        storage_root=str(root / name / "sources"), brain_root=str(root / name / "brain")
    )
    await app.state.vault_registry_service._evict(name)
    response = await client.post("/sage_vaults", json={"config": config})
    assert response.status_code == 400, response.text
    assert "restore missing edge definitions" in response.text
    assert name not in app.state.vault_registry
    assert snapshot() == before


@pytest.mark.parametrize("phase", ["snapshot", "teardown"])
async def test_document_store_update_interruption(isolated_vault_client, monkeypatch, phase):
    import asyncio

    import yaml

    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_vault_edge_types import declaration

    client, app, _ = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "test_vault"
    old = app.state.vault_registry[name]
    before = yaml.safe_dump(old.config.model_dump(mode="json")).encode()
    fake.write_config_bytes(name, before)

    def unreadable(_vault_id):
        raise OSError("failed snapshot")

    async def interrupted():
        raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        if phase == "snapshot":
            patch.setattr(fake, "read_config_bytes", unreadable)
        else:
            patch.setattr(old.ingestion_service, "stop_worker", interrupted)
        with pytest.raises(OSError if phase == "snapshot" else asyncio.CancelledError):
            await client.put(
                "/sage_vaults/test_vault/config",
                json={"edge_type_registry": {"entries": [declaration()]}},
            )
    current = app.state.vault_registry[name]
    if phase == "snapshot":
        assert current is old
        assert fake.uploads == 1 and fake.read_config_bytes(name) == before
    else:
        assert current is not old and old.graph_store.configuration_changing
        assert current.config.edge_type_registry.entries[0].edge_type == "bills_for"
        assert b"bills_for" in fake.read_config_bytes(name)


@pytest.mark.parametrize("preview", [True, False])
async def test_update_bound_to_loaded_vault(isolated_vault_client, preview):
    from sage.api.errors import VaultConfigValidationError
    from sage.models.schemas import UpdateVaultConfigRequest

    _, app, root = isolated_vault_client
    original = app.state.vault_registry["test_vault"]
    body = UpdateVaultConfigRequest(edge_type_registry={"entries": []}, dry_run=preview)
    with pytest.raises(VaultConfigValidationError) as exc:
        await original.vault_config_service.update_config("other_vault", body, force=True)
    assert "loaded vault" in str(exc.value.detail)
    assert app.state.vault_registry == {"test_vault": original}
    assert not (root / "other_vault" / "vault_config.yaml").exists()
    assert not (root / "test_vault" / "vault_config.yaml").exists()


def _new_vault(root, name):
    config = VaultRegistryService.get_default_config(name, name, "testuser")
    config["vault"].update(
        storage_root=str(root / name / "sources"), brain_root=str(root / name / "brain")
    )
    return config


@pytest.mark.parametrize("backend", ["filesystem", "document_store"])
@pytest.mark.parametrize("failure", [None, RuntimeError, asyncio.CancelledError])
async def test_concurrent_vault_creation_reserves_only_the_requested_id(
    isolated_vault_client, monkeypatch, backend, failure
):
    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, backend)
    registry = app.state.vault_registry_service
    initialize = registry._initialize_services
    name = "first_vault"
    config = _new_vault(root, name)
    competing = dict(config, edge_type_registry={"entries": [declaration()]})
    responses = []

    async def create(body):
        return await client.post("/sage_vaults", json={"config": body})

    async def interleave(*args, **kwargs):
        # Hold the first create just before publication. Let other calls run
        # through the real initializer without recursively invoking this hook.
        monkeypatch.setattr(registry, "_initialize_services", initialize)
        if failure is None:
            pending = await initialize(*args, **kwargs)
        responses.append(await create(competing))
        if responses[0].status_code == 201:
            # Release a competing service even if the exclusion regresses.
            await registry._evict(name)
        responses.append(await create(_new_vault(root, "second_vault")))
        if failure:
            raise failure("creation interrupted")
        return pending

    monkeypatch.setattr(registry, "_initialize_services", interleave)
    if failure:
        with pytest.raises(failure, match="creation interrupted"):
            await create(config)
        assert name not in app.state.vault_registry
    assert (await create(config)).status_code == 201
    assert [r.status_code for r in responses] == [409, 201]
    assert responses[0].json()["code"] == "vault_already_exists"
    assert not app.state.vault_registry[name].config.edge_type_registry.entries
    data = (
        fake.read_config_bytes(name) if fake else (root / name / "vault_config.yaml").read_bytes()
    )
    assert data and b"bills_for" not in data


@pytest.mark.parametrize("backend", ["filesystem", "document_store"])
async def test_reload_refuses_another_vault_identity(isolated_vault_client, monkeypatch, backend):
    import yaml

    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, backend)
    name = "original_vault"
    config = _new_vault(root, name)
    assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201
    original = app.state.vault_registry[name]
    url = f"/sage_vaults/{name}/maintenance/reload"

    def save(identity):
        config["vault"]["id"] = identity
        config["edge_type_registry"] = {"entries": [declaration()]}
        data = yaml.safe_dump(config).encode()
        if fake is None:
            (root / name / "vault_config.yaml").write_bytes(data)
        else:
            fake.write_config_bytes(name, data)

    save("test_vault")
    refusal = await client.post(url)
    assert refusal.status_code == 400, refusal.text
    assert refusal.json()["code"] == "vault_config_validation_error"
    assert "vault.id" in refusal.text
    assert app.state.vault_registry[name] is original
    assert not original.graph_store.configuration_changing
    save(name)
    assert (await client.post(url)).status_code == 200
    current = app.state.vault_registry[name]
    assert current.config.vault.id == name
    assert current.config.edge_type_registry.entries[0].edge_type == "bills_for"


async def test_reload_checks_installed_identity_before_recovery(isolated_vault_client, monkeypatch):
    client, app, root = isolated_vault_client
    name = "installed_vault"
    config = _new_vault(root, name)
    assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201
    registry = app.state.vault_registry_service

    def unexpected(*args):
        pytest.fail("mismatched registry key reached the storage check")

    with monkeypatch.context() as patch:
        patch.setitem(app.state.vault_registry, "alias", app.state.vault_registry[name])
        patch.setattr(registry.declarations, "check_reload", unexpected)
        result = await client.post("/sage_vaults/alias/maintenance/reload")
        assert result.status_code == 400 and "loaded vault" in result.text
    assert (await client.post(f"/sage_vaults/{name}/maintenance/reload")).status_code == 200


async def test_vault_eviction_keeps_stale_edge_writers_out(isolated_vault_client, monkeypatch):
    from sage.api.errors import VaultConfigValidationError
    from sage.models.schemas import BulkLinkRequest
    from tests.sage.test_graph_ops import _id, _make_doc
    from tests.sage.test_vault_edge_types import declaration

    client, app, _ = isolated_vault_client
    name = "test_vault"
    registry = app.state.vault_registry_service
    change = {"edge_type_registry": {"entries": [declaration()]}}
    assert (await client.put(f"/sage_vaults/{name}/config", json=change)).status_code == 200
    services = registry.installed_services(name)
    store = services.graph_store
    a, b = map(_id, "ab")
    for doc in (a, b):
        await store.insert_document(_make_doc(doc))
    with store._edge_write("bills_for"):
        with pytest.raises(VaultConfigValidationError):
            await registry._evict(name)
    assert registry.installed_services(name) is services

    stop = services.ingestion_service.stop_worker
    attempts = []

    async def stale_write():
        assert name not in app.state.vault_registry
        attempts.append(
            await services.graph_ops_service.create_edges(
                BulkLinkRequest(items=[dict(source_id=a, target_id=b, edge_type="bills_for")])
            )
        )
        await stop()

    monkeypatch.setattr(services.ingestion_service, "stop_worker", stale_write)
    await registry._evict(name)
    assert attempts[0].results[0].error["error"] == "invalid_parameter"
    assert store.configuration_changing


@pytest.mark.parametrize("operation", ["update", "create", "recreate"])
@pytest.mark.parametrize("when", ["before", "after"])
async def test_uncertain_declaration_write_restores_snapshot(
    isolated_vault_client, monkeypatch, operation, when
):
    import httpx
    import yaml

    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "new_vault"
    url = f"/sage_vaults/{name}/config"
    config = _new_vault(root, name)
    if operation == "update":
        config["edge_type_registry"] = {"entries": [declaration()]}
        assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201
    elif operation == "recreate":
        fake.write_config_bytes(name, b"# prior declaration\n" + yaml.safe_dump(config).encode())
    snapshot = fake.read_config_bytes(name)
    write = fake.write_config_bytes
    calls = []

    failure = httpx.ReadTimeout if when == "after" else httpx.ConnectTimeout

    def lose_response(vault_id, data):
        calls.append(data)
        if len(calls) == 1:
            if when == "after":
                write(vault_id, data)
            raise failure("no acknowledgement")
        write(vault_id, data)

    with monkeypatch.context() as patch:
        patch.setattr(fake, "write_config_bytes", lose_response)
        with pytest.raises(failure, match="no acknowledgement"):
            if operation == "update":
                await client.put(url, json={"edge_type_registry": {"entries": []}})
            else:
                await client.post("/sage_vaults", json={"config": config})
    assert calls[0] != snapshot
    assert fake.read_config_bytes(name) == snapshot
    if operation == "update":
        assert b"bills_for" in snapshot
        active = app.state.vault_registry[name]
        assert not active.graph_store.configuration_changing
        from tests.sage.test_graph_ops import _id, _make_doc

        a, b = map(_id, "ab")
        for doc in (a, b):
            await active.graph_store.insert_document(_make_doc(doc))
        item = dict(source_id=a, target_id=b, edge_type="bills_for")
        result = await client.post(f"/sage_vaults/{name}/edges", json={"items": [item]})
        assert result.json()["success_count"] == 1
        await app.state.vault_registry_service._evict(name)
        retry = await client.post("/sage_vaults", json={"config": yaml.safe_load(snapshot)})
        assert retry.status_code == 201, retry.text
        assert (await app.state.vault_registry[name].graph_store.get_edge_counts_by_type())[
            "bills_for"
        ] == 1
    else:
        assert name not in app.state.vault_registry
        assert not (root / name / "sources").exists()
        assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201


@pytest.mark.parametrize("failure", ["error", "ignored", "unreadable"])
async def test_unrestored_declaration_blocks_writes_until_reconciled(
    isolated_vault_client, monkeypatch, failure
):
    import httpx

    from sage.adapters.interfaces import EdgeDefinitionBusy
    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_graph_ops import _id, _make_doc
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "declared_vault"
    config = _new_vault(root, name)
    config["edge_type_registry"] = {"entries": [declaration()]}
    assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201
    url = f"/sage_vaults/{name}"
    original = app.state.vault_registry[name]
    a, b = map(_id, "ab")
    for doc in (a, b):
        await original.graph_store.insert_document(_make_doc(doc))
    write = fake.write_config_bytes

    def fail_both(vault_id, data):
        if b"bills_for" in data:
            if failure == "ignored":
                return
            raise httpx.ConnectError("restore unavailable")
        write(vault_id, data)
        if failure == "unreadable":
            patch.setattr(fake, "read_config_bytes", unreadable)
        raise httpx.ReadTimeout("response lost")

    def unreadable(vault_id):
        raise OSError("configuration unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(fake, "write_config_bytes", fail_both)
        with pytest.raises(httpx.ReadTimeout, match="response lost"):
            await client.put(url + "/config", json={"edge_type_registry": {"entries": []}})
    assert b"bills_for" not in fake.read_config_bytes(name)
    item = dict(source_id=a, target_id=b, edge_type="bills_for")
    result = await client.post(url + "/edges", json={"items": [item]})
    assert result.json()["success_count"] == 0
    assert "reconcile" in result.text
    with pytest.raises(EdgeDefinitionBusy), original.graph_store._edge_write("bills_for"):
        pytest.fail("unexpected write admission")
    assert not await original.graph_store.get_edge_counts_by_type()
    assert (await client.post(url + "/maintenance/reload")).status_code == 200
    assert not app.state.vault_registry[name].config.edge_type_registry.entries
    assert (
        await client.put(url + "/config", json={"edge_type_registry": config["edge_type_registry"]})
    ).status_code == 200
    assert (await client.post(url + "/edges", json={"items": [item]})).json()["success_count"] == 1


@pytest.mark.parametrize("outcome", ["unknown", "refused"])
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_rollback_preserves_independent_declaration(
    isolated_vault_client, monkeypatch, operation, outcome
):
    import httpx
    import yaml

    from sage.vault_source_document_store import SourceStoreRefusalError
    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "test_vault" if operation == "update" else "fresh_vault"
    config = _new_vault(root, name)
    separate = b"# independent edit\n" + yaml.safe_dump(config).encode()
    write = fake.write_config_bytes

    # A refusal leaves nothing pending, so only the byte comparison in the
    # rollback stands between it and the independent edit.
    failure = (
        httpx.ReadTimeout("no acknowledgement")
        if outcome == "unknown"
        else SourceStoreRefusalError(
            "no acknowledgement", operation="write config", target=name, status=409
        )
    )

    def independent_change(vault_id, data):
        write(vault_id, separate)
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(fake, "write_config_bytes", independent_change)
        with pytest.raises(type(failure), match="no acknowledgement"):
            if operation == "create":
                await client.post("/sage_vaults", json={"config": config})
            else:
                await client.put(
                    f"/sage_vaults/{name}/config",
                    json={"edge_type_registry": {"entries": [declaration()]}},
                )
    assert fake.read_config_bytes(name) == separate
    assert fake.uploads == 1 and fake.deletes == 0
    if operation == "update" and outcome == "refused":
        assert app.state.vault_registry[name].graph_store.configuration_uncertain
    elif operation == "update":
        assert (await client.post(f"/sage_vaults/{name}/maintenance/reload")).status_code == 400
        assert app.state.vault_registry[name].graph_store.configuration_uncertain
        response = await client.put(
            f"/sage_vaults/{name}/config", json={"edge_type_registry": {"entries": []}}
        )
        assert response.status_code == 400 and "pending" in response.text
        assert fake.read_config_bytes(name) == separate


@pytest.mark.parametrize("operation", ["create", "update", "restore", "delete"])
async def test_delayed_declaration_blocks_conflicts(isolated_vault_client, monkeypatch, operation):
    import httpx

    from tests.helpers.vault_source_selection import select_vault_source_binding
    from tests.sage.test_graph_ops import _id, _make_doc
    from tests.sage.test_vault_edge_types import declaration

    client, app, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    name = "delayed_vault"
    url = f"/sage_vaults/{name}"
    config = _new_vault(root, name)
    declared = {"entries": [declaration()]}
    update = operation in ("update", "restore")
    if update:
        config["edge_type_registry"] = declared
        assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201
        store = app.state.vault_registry[name].graph_store
        a, b = map(_id, "ab")
        for doc in (a, b):
            await store.insert_document(_make_doc(doc))
        item = dict(source_id=a, target_id=b, edge_type="bills_for")
    write = fake.write_config_bytes
    delete = fake.delete_config
    pending = []

    def delay(vault_id, data):
        if operation in ("restore", "delete") and b"bills_for" not in data:
            write(vault_id, data)
        else:
            pending.append(lambda: write(vault_id, data))
        raise httpx.ReadTimeout("delayed")

    def delay_delete(vault_id):
        pending.append(lambda: delete(vault_id))
        raise httpx.ReadTimeout("delayed delete")

    with monkeypatch.context() as patch:
        patch.setattr(fake, "write_config_bytes", delay)
        patch.setattr(fake, "delete_config", delay_delete)
        with pytest.raises(httpx.ReadTimeout, match="delayed"):
            if update:
                await client.put(url + "/config", json={"edge_type_registry": {"entries": []}})
            else:
                await client.post("/sage_vaults", json={"config": config})
    assert len(pending) == 1
    prior = fake.read_config_bytes(name)
    if update:
        assert (await client.post(url + "/edges", json={"items": [item]})).json()[
            "success_count"
        ] == 0
        assert (await client.post(url + "/maintenance/reload")).status_code == 400
        retry = await client.put(url + "/config", json={"edge_type_registry": declared})
    else:
        config["edge_type_registry"] = declared
        retry = await client.post("/sage_vaults", json={"config": config})
    assert retry.status_code == 400 and "pending" in retry.text
    assert fake.read_config_bytes(name) == prior
    pending[0]()
    assert fake.read_config_bytes(name) != prior
    if update:
        assert (await client.post(url + "/edges", json={"items": [item]})).json()[
            "success_count"
        ] == 0
        assert not await store.get_edge_counts_by_type()
        assert (await client.post(url + "/maintenance/reload")).status_code == 200
        assert bool(app.state.vault_registry[name].config.edge_type_registry.entries) == (
            operation == "restore"
        )
    else:
        assert (await client.post("/sage_vaults", json={"config": config})).status_code == 201


async def test_identical_pending_declaration_cannot_prove_completion(
    isolated_vault_client, monkeypatch
):
    import httpx

    from sage.vault_source_binding import encode_config
    from tests.helpers.vault_source_selection import select_vault_source_binding

    client, _, root = isolated_vault_client
    fake = select_vault_source_binding(monkeypatch, "document_store")
    config = _new_vault(root, "identical")
    fake.write_config_bytes("identical", encode_config(config))

    def pending(vault_id, data):
        assert data == fake.read_config_bytes(vault_id)
        raise httpx.ReadTimeout("delayed")

    with monkeypatch.context() as patch:
        patch.setattr(fake, "write_config_bytes", pending)
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/sage_vaults", json={"config": config})
    config["vault"]["name"] = "Replacement"
    retry = await client.post("/sage_vaults", json={"config": config})
    assert retry.status_code == 400 and "pending" in retry.text
    other = _new_vault(root, "other")
    assert (await client.post("/sage_vaults", json={"config": other})).status_code == 201


def _declaration_store(write, locator=None):
    class Store:
        def config_locator(self, vault_id):
            return locator

        def write_config(self, vault_id, config):
            write()

    return Store()


@pytest.mark.parametrize(
    ("status", "pending"),
    [
        (400, False),
        (409, False),
        (423, False),
        (429, False),
        (408, True),
        (500, True),
        (503, True),
        (504, True),
        (None, True),
    ],
)
def test_only_open_outcomes_leave_a_declaration_pending(status, pending):
    from sage.api.errors import VaultConfigValidationError
    from sage.vault_management import DeclarationWrites
    from sage.vault_source_document_store import SourceStoreRefusalError

    def refuse():
        raise SourceStoreRefusalError("no", operation="write config", target="v", status=status)

    writes = DeclarationWrites()
    with pytest.raises(SourceStoreRefusalError):
        writes.write(_declaration_store(refuse), "v", b"before", {"vault": {}})
    if pending:
        with pytest.raises(VaultConfigValidationError) as caught:
            writes.check("v", b"before")
        assert "pending" in str(caught.value.detail)
    else:
        writes.check("v", b"before")


def test_unsent_or_local_declaration_write_is_not_pending(tmp_path):
    import httpx

    from sage.vault_management import DeclarationWrites
    from sage.vault_source_document_store import RequestNotSentError, SharePointGraphClient

    sent = []

    def no_token():
        raise OSError("identity endpoint unavailable")

    def handle(request):
        sent.append(request)
        return httpx.Response(200)

    graph = SharePointGraphClient(
        site_id="site",
        drive_id="drive",
        root_path="vaults",
        token_provider=no_token,
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    writes = DeclarationWrites()
    remote = _declaration_store(lambda: graph.write_config_bytes("v", b"new"))
    with pytest.raises(RequestNotSentError) as caught:
        writes.write(remote, "v", b"before", {"vault": {}})
    assert isinstance(caught.value.__cause__, OSError)
    assert sent == []
    writes.check("v", b"before")

    # A filesystem write has finished, one way or the other, when it raises.
    local = _declaration_store(no_token, locator=tmp_path / "vault_config.yaml")
    with pytest.raises(OSError, match="identity endpoint"):
        writes.write(local, "v", b"before", {"vault": {}})
    writes.check("v", b"before")
