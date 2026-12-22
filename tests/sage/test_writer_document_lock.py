"""Metadata and lifecycle writers that wait for each other.

For two writers of one document, the first is held inside the per-document
lock and the second is seen waiting for it, so the second validates what the
first committed. Two documents that take one unique value wait in Postgres
instead, on the unique index.
"""

import asyncio
import copy
from types import SimpleNamespace

import pytest

from sage.config import VaultConfig
from sage.models.schemas import SetLifecycleRequest, Tier3Patch, UpdateMetadataRequest
from sage.services.lifecycle import LifecycleService
from sage.services.metadata import MetadataService
from tests.helpers.writer_schedules import Seam, assert_refused, blocked_on, outcome, queued_on
from tests.sage.test_lifecycle_doc_type_scoping import WORK_ITEM, _doc, _scoped


@pytest.fixture
async def vault(graph_store, lock_manager, stub_content_store, minimal_vault_config_dict):
    raw = _scoped(copy.deepcopy(minimal_vault_config_dict))
    raw["document_types"]["doc_types"] += [
        {
            "value": value,
            "label": value,
            "metadata_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {key: {"type": "string"} for key in keys},
            },
            "unique_keys": ["ref"],
        }
        for value, keys in (("record", ("ref", "note")), ("report", ("ref",)))
    ]
    config = VaultConfig.model_validate(raw)
    await graph_store.ensure_tier3_unique_index("record", "ref")
    await graph_store.ensure_tier3_unique_index("report", "ref")

    async def add(name, doc_type, **fields):
        doc = _doc(name, doc_type).model_copy(update=fields)
        await graph_store.insert_document(doc)
        return doc.id

    return SimpleNamespace(
        store=graph_store,
        locks=lock_manager,
        add=add,
        lifecycle=LifecycleService(graph_store, lock_manager, config, stub_content_store),
        metadata=MetadataService(graph_store, lock_manager, config, stub_content_store),
    )


async def _in_order(vault, monkeypatch, doc_id, first, second):
    """Run ``first`` to its write under the lock while ``second`` waits for it."""
    seam = Seam(monkeypatch, vault.store, "update_document")
    async with seam.holding(first) as leading:
        following = asyncio.create_task(second)
        await queued_on(vault.locks.lock(doc_id), following)
    return await outcome(leading), await outcome(following)


@pytest.mark.parametrize("retype_first", [False, True])
async def test_retype_and_scoped_transition(vault, monkeypatch, retype_first):
    doc_id = await vault.add("item", WORK_ITEM)
    retype = vault.metadata._update_metadata(doc_id, UpdateMetadataRequest(doc_type="note"))
    block = vault.lifecycle._set_lifecycle(doc_id, SetLifecycleRequest(action="block"))
    pair = (retype, block) if retype_first else (block, retype)
    first, second = await _in_order(vault, monkeypatch, doc_id, *pair)
    assert not isinstance(first, Exception)
    stored = await vault.store.get_document(doc_id)
    if retype_first:
        assert_refused(second, "invalid_action", 400, attempted_action="block")
        assert (stored.doc_type, stored.lifecycle_status) == ("note", "active")
    else:
        assert_refused(
            second,
            "lifecycle_state_not_applicable",
            409,
            current_state="blocked",
            doc_type="note",
        )
        assert (stored.doc_type, stored.lifecycle_status) == (WORK_ITEM, "blocked")


@pytest.mark.parametrize("retype_first", [False, True])
async def test_retype_and_typed_metadata(vault, monkeypatch, retype_first):
    """Retained and supplied typed fields are checked against the effective type."""
    doc_id = await vault.add("item", "record", tier3_metadata={"ref": "R-1"})
    retype = vault.metadata._update_metadata(doc_id, UpdateMetadataRequest(doc_type="report"))
    patch = vault.metadata._update_metadata(
        doc_id, UpdateMetadataRequest(tier3_metadata=Tier3Patch(set={"note": "kept"}))
    )
    pair = (retype, patch) if retype_first else (patch, retype)
    first, second = await _in_order(vault, monkeypatch, doc_id, *pair)
    assert not isinstance(first, Exception)
    stored = await vault.store.get_document(doc_id)
    if retype_first:
        assert_refused(second, "tier3_schema_violation", 400, doc_type="report")
        assert (stored.doc_type, stored.tier3_metadata) == ("report", {"ref": "R-1"})
    else:
        assert_refused(
            second,
            "tier3_doc_type_change_stale_keys",
            400,
            previous_doc_type="record",
            new_doc_type="report",
            stale_keys=["note"],
        )
        assert stored.tier3_metadata == {"ref": "R-1", "note": "kept"}
        assert stored.doc_type == "record"


@pytest.mark.parametrize("first_writer", ["metadata", "lifecycle"])
async def test_version_check_sees_the_write_it_waited_for(vault, monkeypatch, first_writer):
    doc_id = await vault.add("item", "note")
    token = (await vault.store.get_document(doc_id)).version_token
    first = (
        vault.metadata._update_metadata(doc_id, UpdateMetadataRequest(title="First"))
        if first_writer == "metadata"
        else vault.lifecycle._set_lifecycle(doc_id, SetLifecycleRequest(action="complete"))
    )
    second = vault.metadata._update_metadata(
        doc_id, UpdateMetadataRequest(title="Second", expected_version=token)
    )
    leading, following = await _in_order(vault, monkeypatch, doc_id, first, second)
    assert not isinstance(leading, Exception)
    stored = await vault.store.get_document(doc_id)
    assert_refused(
        following,
        "stale_read",
        409,
        document_id=doc_id,
        expected_version=token,
        current_version=stored.version_token,
    )
    assert stored.title != "Second"


@pytest.mark.parametrize("route", ["patch", "retype"])
async def test_competing_unique_values_admit_one(vault, monkeypatch, route):
    """Two documents take one unique value; the later commit is refused by name."""
    if route == "patch":
        ids = [await vault.add(name, "record") for name in ("one", "two")]
        update = UpdateMetadataRequest(tier3_metadata=Tier3Patch(set={"ref": "R-1"}))
    else:
        ids = [
            await vault.add("one", "record"),
            await vault.add("two", "report", tier3_metadata={"ref": "R-1"}),
        ]
        update = UpdateMetadataRequest(tier3_metadata=Tier3Patch(set={"ref": "R-1"}))
    follow = update if route == "patch" else UpdateMetadataRequest(doc_type="record")
    before = await vault.store.get_document(ids[1])
    seam = Seam(monkeypatch, vault.store, "_exec_update_document", after=True)
    async with seam.holding(vault.metadata._update_metadata(ids[0], update)) as leading:
        following = asyncio.create_task(vault.metadata._update_metadata(ids[1], follow))
        await blocked_on(vault.store, seam.backend_pid, following)
    assert not isinstance(await outcome(leading), Exception)
    assert_refused(
        await outcome(following),
        "tier3_unique_constraint_violation",
        409,
        doc_type="record",
        field="ref",
        colliding_value="R-1",
        existing_document_id=ids[0],
    )
    assert (await vault.store.get_document(ids[0])).tier3_metadata == {"ref": "R-1"}
    assert await vault.store.get_document(ids[1]) == before
